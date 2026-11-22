"""P0 runtime configuration: strict JSON config for the real model runtime.

The config file is trusted local administrator input.  It never contains API
keys; a provider key is loaded only from the environment variable named by
``api_key_env``.
"""

from __future__ import annotations

import json
import math
import os
import re
import warnings
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping

from ..control.durable_json import (
    CONFIG_READ_V1,
    INSTRUCTION_MAX_UTF8_BYTES,
    CanonicalTextError,
    DurableJsonError,
    canonicalize_text,
    strict_json_loads_text,
    validate_runtime_ingress,
)
from ..recovery.redaction import _ASSIGNMENT, _BEARER, _OPENAI_KEY, _SENSITIVE_KEY
from ..model.openai_client import ReasoningEffort, reasoning_family
from ..authorization.policy import Decision, PolicyError, origin_from_url
from ..workspace.task_grant_rules import (
    DATA_CATEGORY_PATTERN,
    REMOTE_PART_PATTERN,
    TASK_ID_PATTERN,
    TOOL_NAME_PATTERN,
)
from .memory import MemoryConfig, MemoryConfigError

_CONFIG_ERROR = re.compile(r"[a-z][a-z0-9_]{0,127}")
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
_PROFILE_ID = re.compile(r"[a-z][a-z0-9_.-]{0,63}")
_MCP_SERVER_ID = re.compile(r"[a-z][a-z0-9_]{0,63}")
# workspace_write 声明块的词法边界：四类授权正则的唯一来源是
# workspace.task_grant_rules（此处只导入，不复制字面量）；本层只做配置形态
# 校验，不读取文件系统或网络。测试环境变量名没有共享对应，保留本层定义。
_WORKSPACE_WRITE_ENV = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
# §8.3: loader / code-injection environment variables are hard-denied for
# every MCP server config (compared casefolded on every platform).
_MCP_INJECTION_ENV_CASEFOLD = frozenset({
    name.casefold()
    for name in (
        "LD_PRELOAD", "LD_LIBRARY_PATH", "DYLD_INSERT_LIBRARIES",
        "DYLD_LIBRARY_PATH", "PYTHONSTARTUP", "PYTHONINSPECT",
        "PYTHONPLUGLIBDIR", "BASH_ENV", "ENV", "PERL5LIB", "RUBYOPT",
        "NODE_OPTIONS",
    )
})

# D25 W1: sandboxed configs accept only a locally resolvable immutable image
# identity; tags and other reference forms never authorize execution.
_IMMUTABLE_IMAGE_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")

# D25 W1 zero-secret baseline: credential-bearing names and credential-shaped
# values are rejected at the config boundary for sandboxed servers.
_MCP_SECRET_NAME_TOKENS = (
    "secret", "token", "password", "passwd", "credential", "api_key", "apikey",
)
_SECRET_VALUE_SHAPES = re.compile(
    r"(sk-[A-Za-z0-9]{8,}|Bearer\s+[A-Za-z0-9._\-]{8,}|-----BEGIN[ A-Z]+PRIVATE KEY-----)",
    re.ASCII,
)


def _validate_container_working_directory(value: str) -> None:
    """Container-absolute POSIX directory; host meaning can never leak in."""
    if not value.startswith("/") or "\\" in value or "\x00" in value:
        raise RuntimeConfigError("invalid_mcp_container_working_directory")
    if len(value.encode("utf-8")) > 4096:
        raise RuntimeConfigError("invalid_mcp_container_working_directory")
    parts = value.split("/")
    if value != "/" and any(part in ("", ".", "..") for part in parts[1:]):
        raise RuntimeConfigError("invalid_mcp_container_working_directory")

# §6.5: the config file is bounded before parsing (bytes, not characters).
CONFIG_MAX_BYTES = 1_048_576

# I4 顶层 schema：显式值必须为 2；缺失视为 legacy v1（经过单一兼容 translator +
# deprecation）。I6 把 schema 升为 3：v3 的每个 MCP server 必须显式声明
# execution_profile（§8.3），v1/v2 保持 legacy 兼容（profile 缺省 =
# execution_profile None，不自动变成 host_trusted）。
CONFIG_SCHEMA_VERSION = 3

# provider_options 的正向 allowlist（§6.5）：运行时拥有的 key 一律禁止。
_PROVIDER_OPTION_ALLOWLIST = frozenset(
    {
        "temperature",
        "top_p",
        "frequency_penalty",
        "presence_penalty",
        "seed",
        "parallel_tool_calls",
        "service_tier",
        "stop",
        "response_format",
    }
)


class RuntimeConfigError(RuntimeError):
    """Stable, content-free configuration failure safe to print to an operator."""

    def __init__(self, code: str) -> None:
        if not isinstance(code, str) or not _CONFIG_ERROR.fullmatch(code):
            raise ValueError("invalid runtime config error code")
        self.code = code
        super().__init__(code)


class SandboxRunner(StrEnum):
    DOCKER = "docker"
    HOST = "host"


class McpExecutionProfile(StrEnum):
    SANDBOXED = "sandboxed"
    HOST_TRUSTED = "host_trusted"


# §8.4 code-bearing argv roles. Only these explicit roles may carry code into
# the child; the runtime must never guess which argv entries are code.
MCP_CODE_ARTIFACT_ROLES = frozenset({
    "executable", "interpreter_script", "jar", "bundle"
})


@dataclass(frozen=True, slots=True, repr=False)
class McpCodeArtifact:
    """One declared code-bearing argv entry (role + position)."""

    role: str
    argv_index: int

    def __post_init__(self) -> None:
        if not isinstance(self.role, str) or self.role not in MCP_CODE_ARTIFACT_ROLES:
            raise RuntimeConfigError("invalid_mcp_code_artifact")
        if (
            not isinstance(self.argv_index, int)
            or isinstance(self.argv_index, bool)
            or self.argv_index < 0
        ):
            raise RuntimeConfigError("invalid_mcp_code_artifact")

    def __repr__(self) -> str:
        return f"McpCodeArtifact(role={self.role!r}, argv_index={self.argv_index})"


@dataclass(frozen=True, slots=True, repr=False)
class McpResourceLimits:
    """I6 §8.3 declarative resource envelope for one MCP process tree.

    These are a declaration, never a substitute for enforcement: the launcher
    must actually enforce every field through a Job Object / cgroup / wrapper
    or fail with ``mcp_host_limits_unsupported`` before spawning (doc §8.4).
    """

    cpus: float = 1.0
    memory_bytes: int = 512 * 1024 * 1024
    pids: int = 256
    tmpfs_bytes: int = 64 * 1024 * 1024
    process_count: int = 1

    def __post_init__(self) -> None:
        if (
            not isinstance(self.cpus, (int, float))
            or isinstance(self.cpus, bool)
            or not math.isfinite(float(self.cpus))
            or not 0.01 <= float(self.cpus) <= 1024.0
        ):
            raise RuntimeConfigError("invalid_mcp_resource_limits")
        for name, minimum, maximum in (
            ("memory_bytes", 1_048_576, 1_099_511_627_776),
            ("pids", 1, 1_048_576),
            ("tmpfs_bytes", 0, 1_099_511_627_776),
            ("process_count", 1, 65_536),
        ):
            value = getattr(self, name)
            if (
                not isinstance(value, int)
                or isinstance(value, bool)
                or not (minimum <= value <= maximum)
            ):
                raise RuntimeConfigError("invalid_mcp_resource_limits")

    def to_document(self) -> dict[str, object]:
        return {
            "cpus": float(self.cpus),
            "memory_bytes": self.memory_bytes,
            "pids": self.pids,
            "tmpfs_bytes": self.tmpfs_bytes,
            "process_count": self.process_count,
        }

    def __repr__(self) -> str:
        return (
            f"McpResourceLimits(cpus={self.cpus!r}, "
            f"memory_bytes={self.memory_bytes}, pids={self.pids})"
        )


class RepositoryTrustMode(StrEnum):
    UNTRUSTED = "untrusted"
    BUILTIN_FIXTURE = "builtin_fixture"
    USER_CONFIRMED = "user_confirmed"


class WorkspaceMode(StrEnum):
    """工作区权限档位：四值、无别名。

    本模块只定义配置面；档位语义由后续装配层解释。``None`` 表示“未配置”，
    不是第五种模式。
    """

    READ_ONLY = "read_only"
    SANDBOX_WRITE = "sandbox_write"
    WORKSPACE_WRITE = "workspace_write"
    USER_TRUST = "user_trust"


@dataclass(frozen=True, slots=True, repr=False)
class ProviderConfig:
    base_url: str
    api_key_env: str
    model: str
    provider: str = "siliconflow"
    timeout_seconds: float = 120.0
    max_stream_seconds: float = 600.0
    max_output_tokens: int = 4096
    max_request_bytes: int = 2 * 1024 * 1024
    max_response_bytes: int = 16 * 1024 * 1024
    max_sse_event_bytes: int = 2 * 1024 * 1024
    # Provider-specific request body overrides (e.g. {"thinking":
    # {"type": "disabled"}} for SiliconFlow Qwen3.5). Stored as sorted
    # (key, value) pairs; values must be JSON-safe.
    provider_options: tuple[tuple[str, object], ...] = ()
    # User-facing reasoning intensity knob (off|low|medium|high). The client
    # translates it per provider/model family; unknown families fail closed
    # and direct the operator to provider_options. None = leave provider default.
    reasoning_effort: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "base_url", _non_empty_text(self.base_url, "base_url"))
        if not self.base_url.startswith(("http://", "https://")):
            raise RuntimeConfigError("invalid_provider_base_url")
        if not _ENV_NAME.fullmatch(self.api_key_env):
            raise RuntimeConfigError("invalid_api_key_env")
        object.__setattr__(self, "model", _non_empty_text(self.model, "model"))
        object.__setattr__(
            self, "provider", _provider_name(self.provider, "provider")
        )
        # §6.5 fixed ranges: provider deadline 0.1..600s, max stream 1..3600s.
        for name, minimum, maximum in (
            ("timeout_seconds", 0.1, 600.0),
            ("max_stream_seconds", 1.0, 3_600.0),
        ):
            value = getattr(self, name)
            if (
                not isinstance(value, (int, float))
                or isinstance(value, bool)
                or not math.isfinite(float(value))
                or float(value) < minimum
                or float(value) > maximum
            ):
                raise RuntimeConfigError(f"invalid_{name}")
            object.__setattr__(self, name, float(value))
        # §6.5 fixed ranges: request/response/SSE byte budgets and output tokens.
        for name, minimum, maximum in (
            ("max_output_tokens", 1, 1_048_576),
            ("max_request_bytes", 1_024, 4 * 1024 * 1024),
            ("max_response_bytes", 1_024, 32 * 1024 * 1024),
            ("max_sse_event_bytes", 1_024, 4 * 1024 * 1024),
        ):
            value = getattr(self, name)
            if (
                not isinstance(value, int)
                or isinstance(value, bool)
                or not minimum <= value <= maximum
            ):
                raise RuntimeConfigError(f"invalid_{name}")
        if not isinstance(self.provider_options, tuple) or any(
            not isinstance(pair, tuple) or len(pair) != 2 for pair in self.provider_options
        ):
            raise RuntimeConfigError("invalid_provider_options")
        normalized: list[tuple[str, object]] = []
        seen_keys: set[str] = set()
        for key, value in self.provider_options:
            if not isinstance(key, str) or not _ENV_NAME.fullmatch(key):
                raise RuntimeConfigError("invalid_provider_options")
            if key in seen_keys:
                raise RuntimeConfigError("duplicate_provider_option")
            if not _json_safe(value):
                raise RuntimeConfigError("invalid_provider_options")
            seen_keys.add(key)
            normalized.append((key, value))
        object.__setattr__(
            self, "provider_options", tuple(sorted(normalized, key=lambda pair: pair[0]))
        )
        if self.reasoning_effort is not None:
            try:
                ReasoningEffort(self.reasoning_effort)
            except ValueError:
                raise RuntimeConfigError("invalid_reasoning_effort") from None
            if reasoning_family(self.provider, self.model) is None:
                raise RuntimeConfigError("reasoning_effort_unsupported")

    def __repr__(self) -> str:
        return (
            f"ProviderConfig(base_url={self.base_url!r}, "
            f"api_key_env={self.api_key_env!r}, model={self.model!r}, "
            f"provider={self.provider!r})"
        )


@dataclass(frozen=True, slots=True, repr=False)
class TestProfileConfig:
    profile_id: str
    argv: tuple[str, ...]
    timeout_seconds: float = 120.0
    max_stdout_bytes: int = 256_000
    max_stderr_bytes: int = 256_000
    environment: tuple[tuple[str, str], ...] = ()
    # R3/contracts §2: per-profile release contract (deployment input).
    release_fields: tuple[str, ...] | None = None
    sensitive: bool = False
    profile_version: str = ""
    audience_policy_ref: str | None = None
    input_policy_ref: str | None = None
    candidate_admission_ref: str | None = None
    environment_ref: str | None = None
    release_mode: str | None = None
    producer_rules: tuple[str, ...] = ()
    scratch_policy_ref: str | None = None
    budget_policy_ref: str | None = None
    # WP-C v1: fixed input manifest - non-empty runs in an isolated
    # ephemeral workspace (read-only candidate copies + private scratch).
    workspace_manifest: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not _PROFILE_ID.fullmatch(self.profile_id):
            raise RuntimeConfigError("invalid_test_profile")
        from ..verification.output_policy import ReleaseRule

        try:
            ReleaseRule(fields=self.release_fields, sensitive=self.sensitive)
        except (ValueError, TypeError):
            raise RuntimeConfigError("invalid_release_contract") from None
        if self.sensitive and not self.candidate_admission_ref:
            # §2: without an admission reference, sensitive validation stays
            # closed (capability refusal, not a hard config error at parse).
            pass
        import os as _os
        from pathlib import Path as _Path

        for item in self.workspace_manifest:
            if (
                not isinstance(item, str)
                or not item
                or _os.sep in item
                or item.startswith("/")
                or ".." in _Path(item.replace("/", _os.sep)).parts
            ):
                raise RuntimeConfigError("invalid_workspace_manifest")
        if not isinstance(self.argv, tuple) or not 1 <= len(self.argv) <= 128:
            raise RuntimeConfigError("invalid_test_profile")
        total_argv_bytes = 0
        for value in self.argv:
            if not isinstance(value, str) or not value or "\x00" in value:
                raise RuntimeConfigError("invalid_test_profile")
            entry_bytes = len(value.encode("utf-8"))
            if entry_bytes > 4_096:
                raise RuntimeConfigError("invalid_test_profile")
            total_argv_bytes += entry_bytes
        if total_argv_bytes > 65_536:
            raise RuntimeConfigError("invalid_test_profile")
        if (
            not isinstance(self.timeout_seconds, (int, float))
            or isinstance(self.timeout_seconds, bool)
            or float(self.timeout_seconds) <= 0
            or float(self.timeout_seconds) > 3_600
        ):
            raise RuntimeConfigError("invalid_test_profile")
        for value in (self.max_stdout_bytes, self.max_stderr_bytes):
            if (
                not isinstance(value, int)
                or isinstance(value, bool)
                or value <= 0
                or value > 16 * 1024 * 1024
            ):
                raise RuntimeConfigError("invalid_test_profile")
        if not isinstance(self.environment, tuple) or len(self.environment) > 128:
            raise RuntimeConfigError("invalid_test_profile")
        seen: set[str] = set()
        normalized: list[tuple[str, str]] = []
        total_env_bytes = 0
        for item in self.environment:
            if not isinstance(item, tuple) or len(item) != 2:
                raise RuntimeConfigError("invalid_test_profile")
            name, value = item
            if (
                not isinstance(name, str)
                or name in seen
                or not isinstance(value, str)
                or "\x00" in value
                or len(name.encode("utf-8")) > 128
                or len(value.encode("utf-8")) > 4_096
            ):
                raise RuntimeConfigError("invalid_test_profile")
            total_env_bytes += len(name.encode("utf-8")) + len(value.encode("utf-8"))
            seen.add(name)
            normalized.append((name, value))
        if total_env_bytes > 65_536:
            raise RuntimeConfigError("invalid_test_profile")
        object.__setattr__(self, "environment", tuple(normalized))

    def __repr__(self) -> str:
        return (
            f"TestProfileConfig(profile_id={self.profile_id!r}, "
            f"argv_count={len(self.argv)})"
        )


@dataclass(frozen=True, slots=True, repr=False)
class McpServerConfig:
    server_id: str
    command: tuple[str, ...]
    cwd: Path | None = None
    environment: tuple[tuple[str, str], ...] = ()
    request_timeout_seconds: float = 15.0
    # I1 staged deadlines: startup handshake must NOT inherit the short
    # tool-call deadline (Windows cold spawn measured 0.57-0.76s vs old 0.5s).
    process_start_timeout_seconds: float = 30.0
    initialize_timeout_seconds: float = 30.0
    tools_list_timeout_seconds: float = 30.0
    tool_call_timeout_seconds: float = 15.0
    io_poll_timeout_seconds: float = 0.25
    shutdown_timeout_seconds: float = 5.0
    max_pending_requests: int = 64
    max_inbound_messages: int = 1024
    max_list_pages: int = 32
    max_tools: int = 512
    max_notifications_per_window: int = 64
    max_cursor_bytes: int = 4096
    max_frame_bytes: int = 1_048_576
    max_stderr_bytes: int = 262_144
    max_result_bytes: int = 1_048_576
    request_timeout_deprecation: bool = False
    decision: Decision = Decision.ASK
    side_effect_class: str = "read_only"
    recovery_mode: str = "retry"
    # I6 §8.3 activation fields.  None = legacy config (fixture stdio
    # semantics); v3 JSON must always set an explicit profile.
    execution_profile: McpExecutionProfile | None = None
    image_id: str | None = None
    resource_limits: McpResourceLimits | None = None
    read_only_mounts: tuple[tuple[str, str], ...] = ()
    code_artifacts: tuple[McpCodeArtifact, ...] = ()
    # D25 W1: sandboxed containers get their own absolute POSIX working
    # directory; ``cwd`` keeps exclusive host-path semantics and both are
    # never allowed on the same config.
    container_working_directory: str | None = None
    # D25: admin-declared subset of server tool names to bind; None binds all
    # (and any schema outside the modeled subset fails the whole catalog).
    tool_allowlist: tuple[str, ...] | None = None
    # user_trust 档位可复用的 MCP 授权；其它档位忽略。None = 未声明。
    user_trust_authorizations: McpUserTrustAuthorization | None = None
    # D25 W1: legacy (None-profile) configs are fixture-only.  The flag can
    # never arrive through a file document - the loader does not accept it -
    # so a direct constructor must mark legacy configs explicitly for the
    # normal assembly to keep the old allow decision.
    legacy_fixture: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.server_id, str) or not _MCP_SERVER_ID.fullmatch(
            self.server_id
        ):
            raise RuntimeConfigError("invalid_mcp_server")
        object.__setattr__(self, "server_id", self.server_id)
        if not isinstance(self.command, tuple) or not 1 <= len(self.command) <= 128:
            raise RuntimeConfigError("invalid_mcp_server")
        total_command_bytes = 0
        for value in self.command:
            if not isinstance(value, str) or not value or "\x00" in value:
                raise RuntimeConfigError("invalid_mcp_server")
            entry_bytes = len(value.encode("utf-8"))
            if entry_bytes > 4_096:
                raise RuntimeConfigError("invalid_mcp_server")
            total_command_bytes += entry_bytes
        if total_command_bytes > 65_536:
            raise RuntimeConfigError("invalid_mcp_server")
        if self.cwd is not None and not isinstance(self.cwd, Path):
            raise RuntimeConfigError("invalid_mcp_server")
        if not isinstance(self.environment, tuple) or len(self.environment) > 128:
            raise RuntimeConfigError("invalid_mcp_server")
        normalized_environment: list[tuple[str, str]] = []
        total_env_bytes = 0
        seen_env: set[str] = set()
        for item in self.environment:
            if not isinstance(item, tuple) or len(item) != 2:
                raise RuntimeConfigError("invalid_mcp_server")
            name, value = item
            if (
                not isinstance(name, str)
                or not name
                or not isinstance(value, str)
                or "\x00" in value
                or len(name.encode("utf-8")) > 128
                or len(value.encode("utf-8")) > 4_096
            ):
                raise RuntimeConfigError("invalid_mcp_server")
            # §8.3: duplicate env keys are rejected (case-insensitive on
            # Windows); loader / code-injection variables are hard denied.
            env_key = name.casefold() if os.name == "nt" else name
            if env_key in seen_env:
                raise RuntimeConfigError("duplicate_mcp_environment")
            if env_key.casefold() in _MCP_INJECTION_ENV_CASEFOLD:
                raise RuntimeConfigError("mcp_injection_environment_forbidden")
            seen_env.add(env_key)
            total_env_bytes += len(name.encode("utf-8")) + len(value.encode("utf-8"))
            normalized_environment.append((name, value))
        if total_env_bytes > 65_536:
            raise RuntimeConfigError("invalid_mcp_server")
        object.__setattr__(self, "environment", tuple(normalized_environment))
        if (
            not isinstance(self.request_timeout_seconds, (int, float))
            or isinstance(self.request_timeout_seconds, bool)
            or float(self.request_timeout_seconds) <= 0
            or float(self.request_timeout_seconds) > 600
        ):
            raise RuntimeConfigError("invalid_mcp_server")
        for name, minimum, maximum in (
            ("process_start_timeout_seconds", 0.1, 600.0),
            ("initialize_timeout_seconds", 0.1, 600.0),
            ("tools_list_timeout_seconds", 0.1, 600.0),
            ("tool_call_timeout_seconds", 0.1, 600.0),
            ("io_poll_timeout_seconds", 0.01, 5.0),
            ("shutdown_timeout_seconds", 0.1, 60.0),
        ):
            value = getattr(self, name)
            if (
                not isinstance(value, (int, float))
                or isinstance(value, bool)
                or not math.isfinite(float(value))
                or float(value) < minimum
                or float(value) > maximum
            ):
                raise RuntimeConfigError("invalid_mcp_server")
        for name, maximum in (
            ("max_pending_requests", 4096),
            ("max_inbound_messages", 65536),
            ("max_list_pages", 1024),
            ("max_tools", 16384),
            ("max_notifications_per_window", 65536),
            ("max_cursor_bytes", 1_048_576),
            ("max_frame_bytes", 16 * 1024 * 1024),
            ("max_stderr_bytes", 16 * 1024 * 1024),
            ("max_result_bytes", 16 * 1024 * 1024),
        ):
            value = getattr(self, name)
            if not isinstance(value, int) or isinstance(value, bool) or not (1 <= value <= maximum):
                raise RuntimeConfigError("invalid_mcp_server")
        if not isinstance(self.request_timeout_deprecation, bool):
            raise RuntimeConfigError("invalid_mcp_server")
        if not isinstance(self.decision, Decision):
            raise RuntimeConfigError("invalid_mcp_server")
        if self.side_effect_class not in {
            "read_only",
            "idempotent_write",
            "non_idempotent_write",
        }:
            raise RuntimeConfigError("invalid_mcp_server")
        if self.recovery_mode not in {"retry", "authoritative_query", "manual"}:
            raise RuntimeConfigError("invalid_mcp_server")
        if (
            self.side_effect_class == "non_idempotent_write"
            and self.recovery_mode == "retry"
        ):
            raise RuntimeConfigError("invalid_mcp_server")
        if self.execution_profile is not None and not isinstance(
            self.execution_profile, McpExecutionProfile
        ):
            raise RuntimeConfigError("invalid_mcp_server")
        if self.image_id is not None and (
            not isinstance(self.image_id, str)
            or not self.image_id.strip()
            or len(self.image_id.encode("utf-8")) > 512
        ):
            raise RuntimeConfigError("invalid_mcp_server")
        if not isinstance(self.legacy_fixture, bool):
            raise RuntimeConfigError("invalid_mcp_server")
        if self.user_trust_authorizations is not None and not isinstance(
            self.user_trust_authorizations, McpUserTrustAuthorization
        ):
            raise RuntimeConfigError("invalid_mcp_server")
        if self.container_working_directory is not None:
            if not isinstance(self.container_working_directory, str):
                raise RuntimeConfigError("invalid_mcp_server")
            _validate_container_working_directory(
                self.container_working_directory
            )
        if self.legacy_fixture and self.execution_profile is not None:
            raise RuntimeConfigError("invalid_mcp_server")
        if self.execution_profile is McpExecutionProfile.SANDBOXED:
            if not self.image_id:
                raise RuntimeConfigError("mcp_sandbox_requires_image")
            # D25 W1 invariants (§4): immutable image identity, container
            # argv/cwd semantics, zero mounts, zero code staging, bounded
            # resources, zero-secret environment - every failure is a stable
            # content-free code.
            if not _IMMUTABLE_IMAGE_DIGEST.fullmatch(self.image_id):
                raise RuntimeConfigError("mcp_sandbox_image_digest_required")
            if not self.command[0].startswith("/") or "\\" in self.command[0]:
                raise RuntimeConfigError("mcp_sandbox_container_command_required")
            if self.cwd is not None:
                raise RuntimeConfigError("mcp_sandbox_host_cwd_forbidden")
            if self.container_working_directory is None:
                raise RuntimeConfigError("mcp_sandbox_container_cwd_required")
            if not isinstance(self.resource_limits, McpResourceLimits):
                raise RuntimeConfigError("mcp_sandbox_limits_required")
            if self.read_only_mounts:
                raise RuntimeConfigError("mcp_sandbox_zero_mounts_required")
            if self.code_artifacts:
                raise RuntimeConfigError("mcp_sandbox_code_artifacts_forbidden")
            for name, value in self.environment:
                casefolded = name.casefold()
                if any(token in casefolded for token in _MCP_SECRET_NAME_TOKENS):
                    raise RuntimeConfigError("mcp_sandbox_environment_secret_forbidden")
                if _SECRET_VALUE_SHAPES.search(value):
                    raise RuntimeConfigError("mcp_sandbox_environment_secret_forbidden")
        elif self.execution_profile is McpExecutionProfile.HOST_TRUSTED:
            if self.image_id is not None:
                raise RuntimeConfigError("mcp_host_trusted_no_image")
            if self.container_working_directory is not None:
                raise RuntimeConfigError("mcp_host_trusted_no_container_cwd")
            if not isinstance(self.resource_limits, McpResourceLimits):
                raise RuntimeConfigError("invalid_mcp_resource_limits")
        else:
            # Legacy (None-profile): container-only fields must not creep in
            # outside an explicitly marked test fixture, and a file-borne
            # image_id means an unmigrated document.
            if self.container_working_directory is not None:
                raise RuntimeConfigError("mcp_container_cwd_requires_sandbox")
        if self.resource_limits is not None and not isinstance(
            self.resource_limits, McpResourceLimits
        ):
            raise RuntimeConfigError("invalid_mcp_resource_limits")
        if not isinstance(self.read_only_mounts, tuple) or len(self.read_only_mounts) > 32:
            raise RuntimeConfigError("invalid_mcp_server")
        for mount in self.read_only_mounts:
            if not isinstance(mount, tuple) or len(mount) != 2:
                raise RuntimeConfigError("invalid_mcp_server")
            source, container_path = mount
            if (
                not isinstance(source, str)
                or not source
                or not isinstance(container_path, str)
                or not container_path.startswith("/")
                or "\x00" in source
                or "\x00" in container_path
                or len(source.encode("utf-8")) > 4096
                or len(container_path.encode("utf-8")) > 4096
            ):
                raise RuntimeConfigError("invalid_mcp_server")
        if not isinstance(self.code_artifacts, tuple) or len(self.code_artifacts) > 16:
            raise RuntimeConfigError("invalid_mcp_server")
        seen_artifacts: set[int] = set()
        for artifact in self.code_artifacts:
            if not isinstance(artifact, McpCodeArtifact):
                raise RuntimeConfigError("invalid_mcp_server")
            index = artifact.argv_index
            if index in seen_artifacts or index >= len(self.command):
                raise RuntimeConfigError("invalid_mcp_server")
            if artifact.role == "executable" and index != 0:
                raise RuntimeConfigError("invalid_mcp_server")
            seen_artifacts.add(index)

    def __repr__(self) -> str:
        return (
            f"McpServerConfig(server_id={self.server_id!r}, "
            f"command_count={len(self.command)}, decision={self.decision.value!r}, "
            f"profile={None if self.execution_profile is None else self.execution_profile.value!r})"
        )


@dataclass(frozen=True, slots=True, repr=False)
class McpUserTrustAuthorization:
    """``user_trust`` 档位可复用的单个 MCP 服务授权声明。

    只保存目的地、远端操作与数据类别的字面清单；不解析网络、不读取凭据。
    其它档位完全忽略本结构，装配层只在该档位把它转成 ``McpGrant``。
    """

    destinations: tuple[str, ...] = ()
    operations: tuple[str, ...] = ()
    data_kinds: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "destinations",
            _workspace_write_texts(
                self.destinations, "invalid_mcp_server", limit=4096
            ),
        )
        object.__setattr__(
            self,
            "operations",
            _workspace_write_texts(
                self.operations, "invalid_mcp_server", limit=4096
            ),
        )
        object.__setattr__(
            self,
            "data_kinds",
            _workspace_write_texts(
                self.data_kinds, "invalid_mcp_server", limit=4096
            ),
        )


@dataclass(frozen=True, slots=True, repr=False)
class WorkspaceWriteConfig:
    """``workspace_write`` 档位的声明块；纯声明，不产生文件或网络副作用。

    构造即校验，全部失败使用稳定的 ``invalid_workspace_write_*`` 码。测试环境
    只接受显式 ``(name, value)`` 对，不读取进程环境；``managed_root`` 必须由
    配置显式给出绝对路径（解析器负责相对路径归属），装配层再校验它位于仓库外。
    """

    write_paths: tuple[str, ...]
    snapshot_paths: tuple[str, ...] = ()
    test_environment: tuple[tuple[str, str], ...] = ()
    network_allowlist: tuple[str, ...] = ()
    egress_proxy_available: bool = False
    tools: tuple[str, ...] = ()
    remote_operations: tuple[tuple[str, str], ...] = ()
    outbound_data: tuple[str, ...] = ()
    managed_root: Path | None = None
    task_id: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "write_paths",
            _workspace_write_texts(
                self.write_paths, "invalid_workspace_write_paths"
            ),
        )
        object.__setattr__(
            self,
            "snapshot_paths",
            _workspace_write_texts(
                self.snapshot_paths, "invalid_workspace_write_paths"
            ),
        )
        object.__setattr__(
            self,
            "test_environment",
            _workspace_write_environment(self.test_environment),
        )
        object.__setattr__(
            self,
            "network_allowlist",
            _workspace_write_network(self.network_allowlist),
        )
        if not isinstance(self.egress_proxy_available, bool):
            raise RuntimeConfigError("invalid_workspace_write_egress_proxy")
        object.__setattr__(
            self,
            "tools",
            _workspace_write_tools(self.tools),
        )
        object.__setattr__(
            self,
            "remote_operations",
            _workspace_write_remote_operations(self.remote_operations),
        )
        object.__setattr__(
            self,
            "outbound_data",
            _workspace_write_outbound_data(self.outbound_data),
        )
        if self.managed_root is not None:
            if not isinstance(self.managed_root, Path) or not self.managed_root.is_absolute():
                raise RuntimeConfigError("invalid_workspace_write_managed_root")
        if self.task_id is not None:
            if (
                not isinstance(self.task_id, str)
                or not TASK_ID_PATTERN.fullmatch(self.task_id)
            ):
                raise RuntimeConfigError("invalid_workspace_write_task_id")


@dataclass(frozen=True, slots=True, repr=False)
class SandboxConfig:
    runner: SandboxRunner = SandboxRunner.DOCKER
    image_id: str | None = None
    docker_executable: str = "docker"
    host_trust: RepositoryTrustMode = RepositoryTrustMode.USER_CONFIRMED

    def __post_init__(self) -> None:
        if not isinstance(self.runner, SandboxRunner):
            raise RuntimeConfigError("invalid_sandbox_runner")
        if self.runner is SandboxRunner.DOCKER:
            object.__setattr__(
                self,
                "image_id",
                _non_empty_text(
                    None if self.image_id is None else self.image_id,
                    "image_id",
                ),
            )
        elif self.image_id is not None:
            raise RuntimeConfigError("image_id_requires_docker")
        object.__setattr__(
            self,
            "docker_executable",
            _non_empty_text(self.docker_executable, "docker_executable"),
        )
        if not isinstance(self.host_trust, RepositoryTrustMode):
            raise RuntimeConfigError("invalid_host_trust")

    def __repr__(self) -> str:
        return (
            f"SandboxConfig(runner={self.runner.value!r}, "
            f"image_id_present={self.image_id is not None})"
        )


@dataclass(frozen=True, slots=True, repr=False)
class PolicyConfig:
    policy_version: str = "policy-v1"
    read_decision: Decision = Decision.ALLOW
    patch_decision: Decision = Decision.ALLOW
    test_decision: Decision = Decision.ALLOW
    principal_scopes: tuple[str, ...] = (
        "workspace.read",
        "workspace.write",
        "sandbox.test",
        "mcp.use",
    )
    # Policy gate: paths the patch tool must never modify.  Patterns are
    # exact paths, directory prefixes ending in "/", or basename prefixes
    # (e.g. "test_").  Removing the opportunity is stronger than auditing
    # a diff afterwards: the edit is refused at the tool boundary.
    protected_paths: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "policy_version",
            _provider_name(self.policy_version, "policy_version"),
        )
        for name in ("read_decision", "patch_decision", "test_decision"):
            value = getattr(self, name)
            if not isinstance(value, Decision):
                raise RuntimeConfigError(f"invalid_{name}")
        if not isinstance(self.principal_scopes, tuple) or not all(
            isinstance(value, str) and value for value in self.principal_scopes
        ):
            raise RuntimeConfigError("invalid_principal_scopes")
        object.__setattr__(
            self, "principal_scopes", tuple(dict.fromkeys(self.principal_scopes))
        )
        if not isinstance(self.protected_paths, tuple):
            raise RuntimeConfigError("invalid_protected_paths")
        for pattern in self.protected_paths:
            if (
                not isinstance(pattern, str)
                or not pattern
                or pattern.startswith("/")
                or "\\" in pattern
                or ".." in pattern.split("/")
                or len(pattern) > 256
            ):
                raise RuntimeConfigError("invalid_protected_paths")
        object.__setattr__(
            self,
            "protected_paths",
            tuple(dict.fromkeys(self.protected_paths)),
        )

    def __repr__(self) -> str:
        return (
            f"PolicyConfig(version={self.policy_version!r}, "
            f"read={self.read_decision.value!r}, "
            f"patch={self.patch_decision.value!r}, "
            f"test={self.test_decision.value!r})"
        )


@dataclass(frozen=True, slots=True, repr=False)
class RuntimeConfig:
    repo: Path
    db: Path
    provider: ProviderConfig
    sandbox: SandboxConfig
    test_profiles: tuple[TestProfileConfig, ...]
    policy: PolicyConfig
    system_prompt: str
    required_test_profiles: tuple[str, ...] | None = None
    mcp_servers: tuple[McpServerConfig, ...] = ()
    owner_id: str = "runtime-cli"
    lease_seconds: int = 30
    model_rounds: int = 32
    max_tool_calls: int = 128
    # Runtime-level in-flight Turn cap shared by parents and children.  None
    # (default) keeps the pre-existing unbounded behaviour; the scheduler
    # wiring that consumes it is tracked separately from the workspace modes.
    max_in_flight_turns: int | None = None
    # Verification budget: how many test-profile runs one turn may reserve.
    # None = derived from the required-profile count (min(32, max(4, 4n))).
    # Hard real-world issues need more repair cycles than the derivation
    # grants; the knob stays explicit rather than silently raising limits.
    verification_max_test_runs: int | None = None
    # D16 interactive session: bounded conversation history projection.
    history_max_turns: int = 16
    history_max_chars: int = 32_000
    compact_min_turns: int = 4
    # D23 unified memory envelope configuration (interactive + task paths).
    memory: MemoryConfig = MemoryConfig()
    # D22 F6b: optional summary-fallback model. 仅在回合主体完成但最终回复失败
    # 时，对一次摘要请求使用该模型（request-scoped，不切换会话模型）。
    # None/空 = 关闭（默认）：失败时只输出确定性摘要。
    fallback_summary_model: str | None = None
    # Per-principal tool action budget per run (D9). Sorted (principal, limit)
    # pairs; the interactive default is tight so small models cannot burn the
    # whole turn on repeated failed attempts.
    budget_action_limits: tuple[tuple[str, int], ...] = (("root", 20),)
    # RT/J J2 / PSEC semantics-C: optional canary gate activation.  The value
    # is the NAME of an environment variable holding the HMAC canary key —
    # never the key itself.  None (default) = gate inactive (executor skips
    # J2 checks).  A configured-but-missing variable is a hard error at
    # resolve time (fail closed): a typo must not silently disable security.
    canary_key_env: str | None = None
    # I4 exact-key runtime ingress policy; None = section 6.2 defaults.  When
    # an object is supplied it must contain all eleven documented keys — no
    # partial implicit merging of policies.
    durable_limits: Mapping[str, int] | None = None
    # I4 top-level config schema: 2 when the file explicitly declares it,
    # 1 for legacy v1 input (single compatible translator + deprecation).
    config_schema_version: int = 1
    # 工作区权限档位（read_only / sandbox_write / workspace_write /
    # user_trust）。None = 未配置，装配行为保持现状；本层不解释档位语义。
    workspace_mode: WorkspaceMode | None = None
    # user_trust 档位：用户显式挂载的目录声明。解析期只做字面校验，不 resolve；
    # 空值合法性由 UserTrustMode.activate 决定（user_trust_mounts_required）。
    user_trust_mounts: tuple[str, ...] = ()
    # workspace_write 档位声明块；None = 未声明（选中该档时装配层拒绝）。
    workspace_write: WorkspaceWriteConfig | None = None

    def __post_init__(self) -> None:
        if self.workspace_mode is not None and not isinstance(
            self.workspace_mode, WorkspaceMode
        ):
            # 字符串、bool、数字等一律拒绝：JSON 边界负责字符串转枚举，
            # 直接构造只接受枚举实例，避免两种表示并存。
            raise RuntimeConfigError("invalid_workspace_mode")
        if not isinstance(self.repo, Path) or not self.repo.is_absolute():
            raise RuntimeConfigError("invalid_repo_path")
        if not isinstance(self.db, Path) or not self.db.is_absolute():
            raise RuntimeConfigError("invalid_db_path")
        # Runtime state (event store/ledger/approvals) must never live inside the
        # verified repo: the GitFacade baseline would capture it as an untracked
        # dirty path and the D5 finalization gate would reject every run.
        if self.db.is_relative_to(self.repo):
            raise RuntimeConfigError("db_inside_repo")
        if self.canary_key_env is not None:
            if not isinstance(self.canary_key_env, str) or not _ENV_NAME.fullmatch(
                self.canary_key_env
            ):
                raise RuntimeConfigError("invalid_canary_key_env")
        for value in (self.provider, self.sandbox, self.policy):
            expected = (
                ProviderConfig
                if value is self.provider
                else SandboxConfig
                if value is self.sandbox
                else PolicyConfig
            )
            if not isinstance(value, expected):
                raise RuntimeConfigError("invalid_runtime_config")
        if not isinstance(self.memory, MemoryConfig):
            raise RuntimeConfigError("invalid_runtime_config")
        if not isinstance(self.test_profiles, tuple):
            raise RuntimeConfigError("invalid_test_profiles")
        # read_only 档位不运行测试：test_profiles 可省略（空 tuple）；其它
        # 档位与未配置档位保持基线的“必须至少一个 profile”约束。
        if not self.test_profiles and self.workspace_mode is not WorkspaceMode.READ_ONLY:
            raise RuntimeConfigError("test_profiles_required")
        if len(self.test_profiles) > 64:
            raise RuntimeConfigError("invalid_test_profiles")
        if (
            self.sandbox.runner is SandboxRunner.HOST
            and any(value.sensitive for value in self.test_profiles)
        ):
            # WP-C: sensitive profiles require the sandboxed runner; the
            # host runner is never a silent fallback.
            raise RuntimeConfigError("sensitive_profile_requires_sandbox")
        if any(not isinstance(value, TestProfileConfig) for value in self.test_profiles):
            raise RuntimeConfigError("invalid_test_profile")
        if len({value.profile_id for value in self.test_profiles}) != len(
            self.test_profiles
        ):
            raise RuntimeConfigError("duplicate_test_profile")
        registered_profile_ids = tuple(
            value.profile_id for value in self.test_profiles
        )
        required_profiles = self.required_test_profiles
        if not registered_profile_ids and self.workspace_mode is WorkspaceMode.READ_ONLY:
            if required_profiles not in (None, ()):
                raise RuntimeConfigError("required_test_profile_not_found")
            object.__setattr__(self, "required_test_profiles", ())
        else:
            if required_profiles is None:
                if len(registered_profile_ids) != 1:
                    raise RuntimeConfigError("required_test_profiles_required")
                required_profiles = registered_profile_ids
            elif not isinstance(required_profiles, tuple):
                raise RuntimeConfigError("invalid_required_test_profiles")
            if not required_profiles or len(required_profiles) > 64:
                raise RuntimeConfigError("invalid_required_test_profiles")
            if any(
                not isinstance(profile_id, str)
                or not _PROFILE_ID.fullmatch(profile_id)
                for profile_id in required_profiles
            ):
                raise RuntimeConfigError("invalid_required_test_profiles")
            if len(set(required_profiles)) != len(required_profiles):
                raise RuntimeConfigError("duplicate_required_test_profile")
            if any(
                profile_id not in registered_profile_ids
                for profile_id in required_profiles
            ):
                raise RuntimeConfigError("required_test_profile_not_found")
            object.__setattr__(
                self, "required_test_profiles", tuple(sorted(required_profiles))
            )
        if not isinstance(self.mcp_servers, tuple) or any(
            not isinstance(value, McpServerConfig) for value in self.mcp_servers
        ):
            raise RuntimeConfigError("invalid_mcp_server")
        if len(self.mcp_servers) > 32:
            raise RuntimeConfigError("invalid_mcp_server")
        if len({value.server_id for value in self.mcp_servers}) != len(
            self.mcp_servers
        ):
            raise RuntimeConfigError("duplicate_mcp_server")
        if not isinstance(self.user_trust_mounts, tuple):
            raise RuntimeConfigError("invalid_user_trust_mounts")
        if len(self.user_trust_mounts) > 1024:
            raise RuntimeConfigError("invalid_user_trust_mounts")
        seen_mounts: set[str] = set()
        for mount in self.user_trust_mounts:
            if (
                not isinstance(mount, str)
                or not mount
                or len(mount) > 4096
                or any(ord(char) < 32 or ord(char) == 127 for char in mount)
                or mount in seen_mounts
            ):
                raise RuntimeConfigError("invalid_user_trust_mounts")
            seen_mounts.add(mount)
        if self.workspace_write is not None and not isinstance(
            self.workspace_write, WorkspaceWriteConfig
        ):
            raise RuntimeConfigError("invalid_workspace_write_config")
        if not isinstance(self.config_schema_version, int) or isinstance(
            self.config_schema_version, bool
        ):
            raise RuntimeConfigError("config_unsupported_schema_version")
        if self.config_schema_version not in (1, 2, 3):
            raise RuntimeConfigError("config_unsupported_schema_version")
        try:
            normalized_limits = validate_runtime_ingress(self.durable_limits)
        except ValueError:
            raise RuntimeConfigError("invalid_durable_limits") from None
        object.__setattr__(
            self, "durable_limits", MappingProxyType(normalized_limits)
        )
        object.__setattr__(
            self, "system_prompt", _non_empty_text(self.system_prompt, "system_prompt")
        )
        if self.fallback_summary_model is not None:
            value = self.fallback_summary_model
            if (
                not isinstance(value, str)
                or not value.strip()
                or len(value) > 200
                or any(ord(char) < 32 for char in value)
            ):
                raise RuntimeConfigError("invalid_fallback_summary_model")
        object.__setattr__(
            self, "owner_id", _provider_name(self.owner_id, "owner_id")
        )
        # section 6.5 fixed ranges.
        if (
            not isinstance(self.lease_seconds, int)
            or isinstance(self.lease_seconds, bool)
            or not 3 <= self.lease_seconds <= 3_600
        ):
            raise RuntimeConfigError("invalid_lease_seconds")
        if (
            not isinstance(self.model_rounds, int)
            or isinstance(self.model_rounds, bool)
            or not 1 <= self.model_rounds <= 256
        ):
            raise RuntimeConfigError("invalid_model_rounds")
        if (
            not isinstance(self.max_tool_calls, int)
            or isinstance(self.max_tool_calls, bool)
            or not 1 <= self.max_tool_calls <= 1_024
        ):
            raise RuntimeConfigError("invalid_max_tool_calls")
        if self.max_in_flight_turns is not None and (
            not isinstance(self.max_in_flight_turns, int)
            or isinstance(self.max_in_flight_turns, bool)
            or not 1 <= self.max_in_flight_turns <= 1_024
        ):
            raise RuntimeConfigError("invalid_max_in_flight_turns")
        if (
            not isinstance(self.history_max_turns, int)
            or isinstance(self.history_max_turns, bool)
            or not 1 <= self.history_max_turns <= 1_024
        ):
            raise RuntimeConfigError("invalid_history_max_turns")
        if (
            not isinstance(self.history_max_chars, int)
            or isinstance(self.history_max_chars, bool)
            or not 1 <= self.history_max_chars <= 4_194_304
        ):
            raise RuntimeConfigError("invalid_history_max_chars")
        if (
            not isinstance(self.compact_min_turns, int)
            or isinstance(self.compact_min_turns, bool)
            or not 1 <= self.compact_min_turns <= max(1, self.history_max_turns)
        ):
            raise RuntimeConfigError("invalid_compact_min_turns")
        if not isinstance(self.budget_action_limits, tuple) or any(
            not isinstance(pair, tuple)
            or len(pair) != 2
            or not isinstance(pair[0], str)
            or not _ENV_NAME.fullmatch(pair[0])
            or not isinstance(pair[1], int)
            or isinstance(pair[1], bool)
            or pair[1] <= 0
            for pair in self.budget_action_limits
        ):
            raise RuntimeConfigError("invalid_budget_action_limits")
        if len(self.budget_action_limits) > 1_024:
            raise RuntimeConfigError("invalid_budget_action_limits")
        if len({pair[0] for pair in self.budget_action_limits}) != len(
            self.budget_action_limits
        ):
            raise RuntimeConfigError("duplicate_budget_principal")
        object.__setattr__(
            self,
            "budget_action_limits",
            tuple(sorted(self.budget_action_limits, key=lambda pair: pair[0])),
        )

    def __repr__(self) -> str:
        return (
            f"RuntimeConfig(repo={str(self.repo)!r}, db={str(self.db)!r}, "
            f"provider={self.provider!r}, sandbox={self.sandbox!r}, "
            f"test_profile_count={len(self.test_profiles)})"
        )

    def with_mode(self, mode: WorkspaceMode | None) -> "RuntimeConfig":
        """Return a validated copy with another workspace mode (CLI override).

        The selection itself stays in this module; callers never construct a
        partial config or bypass ``__post_init__`` validation.
        """
        if mode is not None and not isinstance(mode, WorkspaceMode):
            raise RuntimeConfigError("invalid_workspace_mode")
        return replace(self, workspace_mode=mode)



DEFAULT_SYSTEM_PROMPT = """You are KoawaAgent V2, a local durable coding agent.
Always reply to the user in Chinese.
Before every tool call, write one short Chinese progress line explaining what you are about to do and why.
After a tool result arrives, write one short Chinese progress line with the outcome and your next step.
Do not wait until the final answer to report progress.

Work inside the provided Git repository only.

Protocol:
1. Inspect with read_file, list_files, or search_text before editing.
2. Edit with apply_patch. Its patch_json is strict JSON: {"schema_version":1,"changes":[...]} where each change is exactly ADD {"operation":"add","path":...,"content":...,"newline":"lf","utf8_bom":false}, UPDATE {"operation":"update","path":...,"base_sha256":"<sha256 from read_file>","hunks":[{"old_start":<1-based line>,"old_lines":["<exact existing line, copied>"],"new_lines":["<replacement>"]}]}, or DELETE {"operation":"delete","path":...,"base_sha256":"<sha256 from read_file>"}. UPDATE/DELETE require the exact base_sha256 returned by read_file; old_lines must repeat existing lines character-for-character; never add extra fields.
3. After editing, run one of the pre-registered test profiles with run_test_profile.
4. Inspect git_status and git_diff.
5. Call finalize_task only after tests pass and status/diff describe the current generation.
6. If finalize_task returns an error, repair the problem and gather fresh evidence.
7. Never guess shell syntax or files not returned by read_file/list_files/search_text.

Final answer must summarize changed files, test evidence, and any residual risks in Chinese."""


def load_runtime_config(path: str | Path) -> RuntimeConfig:
    """Load and strictly validate a P0 runtime JSON config (I4 strict loader).

    Step order (section 6.5): bound the file bytes, strict UTF-8 decode,
    reject duplicate keys and non-finite numbers during parsing, apply the
    immutable CONFIG_READ_V1 profile, accept only exact top-level key sets,
    preflight every DTO/path, canonicalize free text, validate the optional
    durable-limits ingress policy.  Only after the complete config validates
    may a DB, client or MCP process be created (assembly does that, not this).
    Config errors carry only a stable code and field path — never the secret
    value that triggered them.
    """
    config_path = Path(path)
    try:
        with open(config_path, "rb") as handle:
            raw = handle.read(CONFIG_MAX_BYTES + 1)
    except FileNotFoundError:
        raise RuntimeConfigError("config_file_not_found") from None
    except OSError:
        raise RuntimeConfigError("config_file_invalid") from None
    if len(raw) > CONFIG_MAX_BYTES:
        raise RuntimeConfigError("config_file_too_large")
    try:
        text = raw.decode("utf-8", "strict")
    except UnicodeDecodeError:
        raise RuntimeConfigError("config_file_invalid") from None
    try:
        document = strict_json_loads_text(
            text,
            CONFIG_READ_V1,
            path="config",
            reject_string_controls=False,
        )
    except DurableJsonError as exc:
        raise _config_json_error(exc) from exc
    if not isinstance(document, dict):
        raise RuntimeConfigError("config_file_invalid")
    allowed = {
        "repo",
        "db",
        "provider",
        "sandbox",
        "test_profiles",
        "required_test_profiles",
        "policy",
        "mcp_servers",
        "system_prompt",
        "owner_id",
        "lease_seconds",
        "model_rounds",
        "max_tool_calls",
        "max_in_flight_turns",
        "verification_max_test_runs",
        "history_max_turns",
        "history_max_chars",
        "compact_min_turns",
        "budget_action_limits",
        "fallback_summary_model",
        "durable_limits",
        "memory",
        "canary_key_env",
        "config_schema_version",
        "workspace_mode",
        "user_trust_mounts",
        "workspace_write",
    }
    unknown = set(document) - allowed
    if unknown:
        raise RuntimeConfigError("config_unknown_field")

    # config_schema_version: explicit must be exactly 3 (I6).  Missing means
    # legacy v1 (single compatible translator + deprecation).  Legacy v1/v2
    # documents keep loading MCP servers without an execution_profile; v3
    # requires an explicit profile for every server (§8.3).
    raw_version = document.get("config_schema_version")
    if raw_version is None:
        schema_version = 1
        warnings.warn(
            "runtime config without config_schema_version is legacy v1 and "
            "deprecated; add \"config_schema_version\": 3",
            DeprecationWarning,
            stacklevel=2,
        )
    elif not isinstance(raw_version, int) or isinstance(raw_version, bool) or raw_version != CONFIG_SCHEMA_VERSION:
        raise RuntimeConfigError("config_unsupported_schema_version")
    else:
        schema_version = CONFIG_SCHEMA_VERSION

    strict_v3 = schema_version == CONFIG_SCHEMA_VERSION
    _reject_secret_config_literals(document)
    if "durable_limits" in document:
        try:
            durable_limits = validate_runtime_ingress(document["durable_limits"])
        except ValueError:
            raise RuntimeConfigError("invalid_durable_limits") from None
    else:
        durable_limits = None

    base = config_path.parent
    repo = _absolute_path(document.get("repo"), base, "repo")
    db = _absolute_path(document.get("db"), base, "db")
    provider = _parse_provider(document.get("provider"), strict_options=strict_v3)
    # 缺失 = 未配置（None）；显式 null 不是“缺省”的同义词，按非法值拒绝。
    workspace_mode = (
        _parse_workspace_mode(document["workspace_mode"])
        if "workspace_mode" in document
        else None
    )
    read_only = workspace_mode is WorkspaceMode.READ_ONLY
    # read_only 档位不运行测试、不需要沙箱：两节可整体省略；其它档位保持
    # 基线要求（sandbox 必须是对象，test_profiles 必须非空）。
    sandbox = (
        # read_only never runs project code or tests; a host runner with no
        # image is the only valid minimal sandbox shape (Docker requires an
        # immutable image id).  It is never used by the read_only plane.
        SandboxConfig(runner=SandboxRunner.HOST)
        if read_only
        and (
            "sandbox" not in document
            or document.get("sandbox") == {}
        )
        else _parse_sandbox(document.get("sandbox"))
    )
    test_profiles = _parse_test_profiles(
        document.get("test_profiles"), allow_empty=read_only
    )
    required_test_profiles = (
        _parse_required_test_profiles(
            document["required_test_profiles"], allow_empty=read_only
        )
        if "required_test_profiles" in document
        else None
    )
    policy = _parse_policy(document.get("policy"))
    user_trust_mounts = _parse_user_trust_mounts(
        document.get("user_trust_mounts", [])
    )
    workspace_write = (
        _parse_workspace_write(document["workspace_write"], base)
        if "workspace_write" in document
        else None
    )
    mcp_servers = _parse_mcp_servers(
        document.get("mcp_servers", []), base, strict=strict_v3,
    )
    system_prompt = document.get("system_prompt", DEFAULT_SYSTEM_PROMPT)
    if isinstance(system_prompt, str):
        try:
            canonical_prompt = canonicalize_text(
                system_prompt,
                INSTRUCTION_MAX_UTF8_BYTES,
                name="system_prompt",
            )
        except CanonicalTextError as exc:
            if exc.code == "text_too_large":
                raise RuntimeConfigError("config_text_limit_exceeded") from None
            raise RuntimeConfigError("invalid_system_prompt") from None
        system_prompt = canonical_prompt.value
    owner_id = document.get("owner_id", "runtime-cli")
    lease_seconds = document.get("lease_seconds", 30)
    model_rounds = document.get("model_rounds", 32)
    max_tool_calls = document.get("max_tool_calls", 128)
    max_in_flight_turns = document.get("max_in_flight_turns")
    if max_in_flight_turns is not None and (
        not isinstance(max_in_flight_turns, int)
        or isinstance(max_in_flight_turns, bool)
        or not 1 <= max_in_flight_turns <= 1_024
    ):
        raise RuntimeConfigError("invalid_max_in_flight_turns")
    raw_verification_runs = document.get("verification_max_test_runs")
    if raw_verification_runs is not None and (
        not isinstance(raw_verification_runs, int)
        or isinstance(raw_verification_runs, bool)
        or not 1 <= raw_verification_runs <= 64
    ):
        raise RuntimeConfigError("invalid_verification_max_test_runs")
    history_max_turns = document.get("history_max_turns", 16)
    history_max_chars = document.get("history_max_chars", 32_000)
    compact_min_turns = document.get("compact_min_turns", 4)
    fallback_summary_model = document.get("fallback_summary_model")
    canary_key_env = document.get("canary_key_env")
    raw_budget = document.get("budget_action_limits", {"root": 20})
    if not isinstance(raw_budget, dict):
        raise RuntimeConfigError("invalid_budget_action_limits")
    budget_action_limits = tuple(
        (str(key), value) for key, value in raw_budget.items()
    )
    raw_memory = document.get("memory")
    try:
        memory = MemoryConfig.from_mapping(raw_memory)
    except MemoryConfigError:
        raise RuntimeConfigError("invalid_memory_config") from None
    return RuntimeConfig(
        repo=repo,
        db=db,
        provider=provider,
        sandbox=sandbox,
        test_profiles=test_profiles,
        required_test_profiles=required_test_profiles,
        policy=policy,
        system_prompt=system_prompt,
        mcp_servers=mcp_servers,
        owner_id=owner_id,
        lease_seconds=lease_seconds,
        model_rounds=model_rounds,
        max_tool_calls=max_tool_calls,
        max_in_flight_turns=max_in_flight_turns,
        verification_max_test_runs=raw_verification_runs,
        history_max_turns=history_max_turns,
        history_max_chars=history_max_chars,
        compact_min_turns=compact_min_turns,
        memory=memory,
        budget_action_limits=budget_action_limits,
        fallback_summary_model=fallback_summary_model,
        canary_key_env=canary_key_env,
        durable_limits=durable_limits,
        config_schema_version=schema_version,
        workspace_mode=workspace_mode,
        user_trust_mounts=user_trust_mounts,
        workspace_write=workspace_write,
    )


def _config_json_error(exc: DurableJsonError) -> RuntimeConfigError:
    """Map strict-parse failures to stable, content-free config error codes."""
    if exc.code == "duplicate_key":
        return RuntimeConfigError("config_duplicate_key")
    if exc.code == "non_finite_number":
        return RuntimeConfigError("config_non_finite_number")
    if exc.code in ("invalid_json", "invalid_utf8", "invalid_value_type"):
        return RuntimeConfigError("config_file_invalid")
    return RuntimeConfigError("config_json_limit_exceeded")


def _parse_workspace_mode(value: Any) -> WorkspaceMode:
    """配置边界的工作区模式解析：只接受四个精确字符串。

    调用方负责区分“缺失”（保持现状）。这里显式拒绝 ``null``、布尔、数字、
    容器、未知字符串与大小写变体，错误码固定且不含值本身。
    """
    if not isinstance(value, str):
        raise RuntimeConfigError("invalid_workspace_mode")
    try:
        return WorkspaceMode(value)
    except ValueError:
        raise RuntimeConfigError("invalid_workspace_mode") from None


def _parse_user_trust_mounts(value: Any) -> tuple[str, ...]:
    """user_trust 的显式挂载声明：只做字面校验，解析期不 resolve 路径。"""
    if not isinstance(value, list):
        raise RuntimeConfigError("invalid_user_trust_mounts")
    if len(value) > 1024:
        raise RuntimeConfigError("invalid_user_trust_mounts")
    seen: set[str] = set()
    mounts: list[str] = []
    for item in value:
        if (
            not isinstance(item, str)
            or not item
            or len(item) > 4096
            or any(ord(char) < 32 or ord(char) == 127 for char in item)
            or item in seen
        ):
            raise RuntimeConfigError("invalid_user_trust_mounts")
        seen.add(item)
        mounts.append(item)
    return tuple(mounts)


def _parse_workspace_write(value: Any, base: Path) -> WorkspaceWriteConfig:
    """workspace_write 声明块：null、别名、重复项与未知字段稳定拒绝。"""
    if not isinstance(value, dict):
        raise RuntimeConfigError("invalid_workspace_write_config")
    allowed = {
        "write_paths",
        "snapshot_paths",
        "test_environment",
        "network_allowlist",
        "egress_proxy_available",
        "tools",
        "remote_operations",
        "outbound_data",
        "managed_root",
        "task_id",
    }
    if set(value) - allowed:
        raise RuntimeConfigError("invalid_workspace_write_unknown_field")
    _null_codes = {
        "write_paths": "invalid_workspace_write_paths",
        "snapshot_paths": "invalid_workspace_write_paths",
        "test_environment": "invalid_workspace_write_test_environment",
        "network_allowlist": "invalid_workspace_write_network_allowlist",
        "egress_proxy_available": "invalid_workspace_write_egress_proxy",
        "tools": "invalid_workspace_write_tools",
        "remote_operations": "invalid_workspace_write_remote_operations",
        "outbound_data": "invalid_workspace_write_outbound_data",
        "managed_root": "invalid_workspace_write_managed_root",
        "task_id": "invalid_workspace_write_task_id",
    }
    for name, code in _null_codes.items():
        if name in value and value[name] is None:
            raise RuntimeConfigError(code)

    def _list(name: str, code: str) -> tuple[Any, ...]:
        raw = value.get(name, [])
        if not isinstance(raw, list):
            raise RuntimeConfigError(code)
        return tuple(raw)

    raw_environment = value.get("test_environment", {})
    if not isinstance(raw_environment, dict):
        raise RuntimeConfigError("invalid_workspace_write_test_environment")
    raw_managed_root = value.get("managed_root")
    managed_root: Path | None = None
    if raw_managed_root is not None:
        if not isinstance(raw_managed_root, str) or not raw_managed_root.strip():
            raise RuntimeConfigError("invalid_workspace_write_managed_root")
        managed_path = Path(
            os.path.expandvars(raw_managed_root)
        ).expanduser()
        if not managed_path.is_absolute():
            managed_path = base / managed_path
        managed_root = managed_path.resolve()
    task_id = value.get("task_id")
    if task_id is not None and (
        not isinstance(task_id, str)
        or not TASK_ID_PATTERN.fullmatch(task_id)
    ):
        raise RuntimeConfigError("invalid_workspace_write_task_id")
    return WorkspaceWriteConfig(
        write_paths=_list("write_paths", "invalid_workspace_write_paths"),
        snapshot_paths=_list(
            "snapshot_paths", "invalid_workspace_write_paths"
        ),
        test_environment=tuple(sorted(raw_environment.items())),
        network_allowlist=_list(
            "network_allowlist", "invalid_workspace_write_network_allowlist"
        ),
        egress_proxy_available=value.get("egress_proxy_available", False),
        tools=_list("tools", "invalid_workspace_write_tools"),
        remote_operations=_list(
            "remote_operations", "invalid_workspace_write_remote_operations"
        ),
        outbound_data=_list(
            "outbound_data", "invalid_workspace_write_outbound_data"
        ),
        managed_root=managed_root,
        task_id=task_id,
    )


def _workspace_write_texts(
    value: object, code: str, *, limit: int = 4096
) -> tuple[str, ...]:
    if not isinstance(value, tuple):
        raise RuntimeConfigError(code)
    if len(value) > 1024:
        raise RuntimeConfigError(code)
    seen: set[str] = set()
    for item in value:
        if (
            not isinstance(item, str)
            or not item
            or len(item) > limit
            or any(ord(char) < 32 or ord(char) == 127 for char in item)
            or item in seen
        ):
            raise RuntimeConfigError(code)
        seen.add(item)
    return value


def _workspace_write_environment(
    value: object,
) -> tuple[tuple[str, str], ...]:
    if not isinstance(value, tuple):
        raise RuntimeConfigError("invalid_workspace_write_test_environment")
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, tuple) or len(item) != 2:
            raise RuntimeConfigError("invalid_workspace_write_test_environment")
        name, text = item
        if (
            not isinstance(name, str)
            or not _WORKSPACE_WRITE_ENV.fullmatch(name)
            or not isinstance(text, str)
            or len(text) > 4096
            or any(ord(char) < 32 or ord(char) == 127 for char in text)
            or name in seen
        ):
            raise RuntimeConfigError("invalid_workspace_write_test_environment")
        seen.add(name)
    return tuple(sorted(value))


def _workspace_write_network(value: object) -> tuple[str, ...]:
    code = "invalid_workspace_write_network_allowlist"
    items = _workspace_write_texts(value, code)
    for item in items:
        try:
            origin_from_url(item)
        except (PolicyError, TypeError, ValueError):
            raise RuntimeConfigError(code) from None
    return items


def _workspace_write_tools(value: object) -> tuple[str, ...]:
    code = "invalid_workspace_write_tools"
    items = _workspace_write_texts(value, code, limit=256)
    for item in items:
        if not TOOL_NAME_PATTERN.fullmatch(item):
            raise RuntimeConfigError(code)
    return items


def _workspace_write_remote_operations(
    value: object,
) -> tuple[tuple[str, str], ...]:
    code = "invalid_workspace_write_remote_operations"
    if not isinstance(value, tuple):
        raise RuntimeConfigError(code)
    seen: set[tuple[str, str]] = set()
    for item in value:
        if not isinstance(item, tuple) or len(item) != 2:
            raise RuntimeConfigError(code)
        resource, action = item
        if (
            not isinstance(resource, str)
            or not isinstance(action, str)
            or not REMOTE_PART_PATTERN.fullmatch(resource)
            or not REMOTE_PART_PATTERN.fullmatch(action)
            or item in seen
        ):
            raise RuntimeConfigError(code)
        seen.add(item)
    return value


def _workspace_write_outbound_data(value: object) -> tuple[str, ...]:
    code = "invalid_workspace_write_outbound_data"
    items = _workspace_write_texts(value, code, limit=128)
    for item in items:
        if not DATA_CATEGORY_PATTERN.fullmatch(item):
            raise RuntimeConfigError(code)
    return items


def _credential_shape(value: str) -> bool:
    """True when a free-text value carries a credential-like literal shape."""
    return bool(
        _BEARER.search(value) or _OPENAI_KEY.search(value) or _ASSIGNMENT.search(value)
    )


def _reject_secret_config_literals(document: Mapping[str, Any]) -> None:
    """Reject credential-like literals in generic config fields.

    provider_options secret-shaped keys, executable argv entries and
    environment entries containing credential literals, and secret-like
    environment names are all rejected with the stable
    config_secret_in_generic_field code (plan §9.3, §6.5).  The error never
    echoes the offending value.
    """
    # provider_options KEYS are checked in _validate_provider_options: legacy
    # v1 keeps the I1-released general map (runtime-owned keys such as
    # max_tokens remain legal for old configurations), while v2 enforces the
    # positive allowlist and secret-shaped key rejection.  Credential-shaped
    # VALUES are always rejected here because they would reach the provider.
    provider = document.get("provider")
    if isinstance(provider, dict):
        raw_options = provider.get("provider_options")
        if isinstance(raw_options, dict):
            for option_value in raw_options.values():
                if isinstance(option_value, str) and _credential_shape(option_value):
                    raise RuntimeConfigError("config_secret_in_generic_field")
    for section, argv_key, env_key in (
        ("test_profiles", "argv", "environment"),
        ("mcp_servers", "command", "environment"),
    ):
        entries = document.get(section)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            argv = entry.get(argv_key)
            if isinstance(argv, list):
                for argument in argv:
                    if isinstance(argument, str) and _credential_shape(argument):
                        raise RuntimeConfigError("config_secret_in_generic_field")
            environment = entry.get(env_key)
            if isinstance(environment, list):
                for pair in environment:
                    if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                        continue
                    name, value = pair
                    if isinstance(name, str) and _SENSITIVE_KEY.search(name):
                        raise RuntimeConfigError("config_secret_in_generic_field")
                    if isinstance(value, str) and _credential_shape(value):
                        raise RuntimeConfigError("config_secret_in_generic_field")
    workspace_write = document.get("workspace_write")
    if isinstance(workspace_write, dict):
        environment = workspace_write.get("test_environment")
        if isinstance(environment, dict):
            for name, value in environment.items():
                if isinstance(name, str) and _SENSITIVE_KEY.search(name):
                    raise RuntimeConfigError("config_secret_in_generic_field")
                if isinstance(value, str) and _credential_shape(value):
                    raise RuntimeConfigError("config_secret_in_generic_field")


def _validate_provider_options(
    raw: Mapping[str, Any],
    *,
    strict: bool,
) -> None:
    """Validate the provider_options container.

    Secret-shaped keys are always forbidden (config_secret_in_generic_field).
    In v2 (config_schema_version 2) the positive allowlist and value
    semantics from §6.5 apply; legacy v1 keeps the I1-released general
    JSON-safe map so existing configurations continue to load.
    """
    if not strict:
        return
    for option_key in raw:
        if _SENSITIVE_KEY.search(str(option_key)):
            raise RuntimeConfigError("config_secret_in_generic_field")
        if option_key not in _PROVIDER_OPTION_ALLOWLIST:
            raise RuntimeConfigError("invalid_provider_options")
        value = raw[option_key]
        if option_key in ("temperature", "top_p", "frequency_penalty", "presence_penalty"):
            if (
                not isinstance(value, (int, float))
                or isinstance(value, bool)
                or not math.isfinite(float(value))
                or not -2.0 <= float(value) <= 2.0
            ):
                raise RuntimeConfigError("invalid_provider_options")
        elif option_key == "seed":
            if (
                not isinstance(value, int)
                or isinstance(value, bool)
                or not (-(2**63) <= value <= 2**63 - 1)
            ):
                raise RuntimeConfigError("invalid_provider_options")
        elif option_key == "parallel_tool_calls":
            if not isinstance(value, bool):
                raise RuntimeConfigError("invalid_provider_options")
        elif option_key == "service_tier":
            if (
                not isinstance(value, str)
                or not 1 <= len(value.encode("utf-8")) <= 64
            ):
                raise RuntimeConfigError("invalid_provider_options")
        elif option_key == "stop":
            if (
                not isinstance(value, list)
                or len(value) > 16
                or any(
                    not isinstance(item, str)
                    or not 1 <= len(item.encode("utf-8")) <= 256
                    for item in value
                )
            ):
                raise RuntimeConfigError("invalid_provider_options")
        elif option_key == "response_format":
            if (
                not isinstance(value, dict)
                or set(value) != {"type"}
                or value.get("type") not in ("text", "json_object")
            ):
                raise RuntimeConfigError("invalid_provider_options")


def resolve_canary_key(config: "RuntimeConfig") -> bytes | None:
    """RT/J J2 / PSEC semantics-C: HMAC canary key from the configured env var.

    ``canary_key_env=None`` (default) means the gate is inactive and None is
    returned.  A configured env var that is missing or trivially short is a
    hard error (fail closed): a typo must not silently disable security.  The
    key value is read from the environment only and never persisted — config
    stores the variable name, mirroring ``api_key_env``.
    """
    env_name = config.canary_key_env
    if env_name is None:
        return None
    value = os.environ.get(env_name)
    if value is None:
        raise RuntimeConfigError("canary_key_missing")
    if len(value.encode("utf-8", "strict")) < 16:
        raise RuntimeConfigError("canary_key_invalid")
    return value.encode("utf-8", "strict")


def resolve_api_key(provider: ProviderConfig) -> str:
    """Read the configured provider key from the process environment only."""
    value = os.environ.get(provider.api_key_env)
    if value is None or not value or value != value.strip():
        raise RuntimeConfigError("api_key_missing")
    if "\r" in value or "\n" in value:
        raise RuntimeConfigError("api_key_invalid")
    return value


def _parse_provider(value: Any, *, strict_options: bool = False) -> ProviderConfig:
    if not isinstance(value, dict):
        raise RuntimeConfigError("invalid_provider_config")
    allowed = {
        "base_url",
        "api_key_env",
        "model",
        "provider",
        "timeout_seconds",
        "max_stream_seconds",
        "max_output_tokens",
        "max_request_bytes",
        "max_response_bytes",
        "max_sse_event_bytes",
        "provider_options",
        "reasoning_effort",
    }
    _reject_unknown(value, allowed, "invalid_provider_config")
    try:
        raw_options = value.get("provider_options")
        options: tuple[tuple[str, object], ...] = ()
        if raw_options is not None:
            if not isinstance(raw_options, dict):
                raise RuntimeConfigError("invalid_provider_options")
            _validate_provider_options(raw_options, strict=strict_options)
            options = tuple((str(key), item) for key, item in raw_options.items())
        return ProviderConfig(
            base_url=value.get("base_url", ""),
            api_key_env=value.get("api_key_env", ""),
            model=value.get("model", ""),
            provider=value.get("provider", "siliconflow"),
            timeout_seconds=value.get("timeout_seconds", 120.0),
            max_stream_seconds=value.get("max_stream_seconds", 600.0),
            max_output_tokens=value.get("max_output_tokens", 4096),
            max_request_bytes=value.get("max_request_bytes", 2 * 1024 * 1024),
            max_response_bytes=value.get("max_response_bytes", 16 * 1024 * 1024),
            max_sse_event_bytes=value.get("max_sse_event_bytes", 2 * 1024 * 1024),
            provider_options=options,
            reasoning_effort=value.get("reasoning_effort"),
        )
    except RuntimeConfigError:
        raise
    except (TypeError, ValueError):
        raise RuntimeConfigError("invalid_provider_config") from None


def _parse_sandbox(value: Any) -> SandboxConfig:
    if not isinstance(value, dict):
        raise RuntimeConfigError("invalid_sandbox_config")
    allowed = {"runner", "image_id", "docker_executable", "host_trust"}
    _reject_unknown(value, allowed, "invalid_sandbox_config")
    try:
        runner_value = value.get("runner", "docker")
        runner = (
            runner_value
            if isinstance(runner_value, SandboxRunner)
            else SandboxRunner(runner_value)
        )
        host_trust_value = value.get("host_trust", "user_confirmed")
        host_trust = (
            host_trust_value
            if isinstance(host_trust_value, RepositoryTrustMode)
            else RepositoryTrustMode(host_trust_value)
        )
        return SandboxConfig(
            runner=runner,
            image_id=value.get("image_id"),
            docker_executable=value.get("docker_executable", "docker"),
            host_trust=host_trust,
        )
    except RuntimeConfigError:
        raise
    except (TypeError, ValueError):
        raise RuntimeConfigError("invalid_sandbox_config") from None


def _parse_test_profiles(
    value: Any, *, allow_empty: bool = False
) -> tuple[TestProfileConfig, ...]:
    if value is None and allow_empty:
        return ()
    if not isinstance(value, list) or (not value and not allow_empty):
        raise RuntimeConfigError("invalid_test_profiles")
    profiles: list[TestProfileConfig] = []
    for item in value:
        if not isinstance(item, dict):
            raise RuntimeConfigError("invalid_test_profile")
        allowed = {
            "profile_id",
            "argv",
            "timeout_seconds",
            "max_stdout_bytes",
            "max_stderr_bytes",
            "environment",
            "release_fields",
            "sensitive",
            "workspace_manifest",
            "profile_version",
            "audience_policy_ref",
            "input_policy_ref",
            "candidate_admission_ref",
            "environment_ref",
            "release_mode",
            "producer_rules",
            "scratch_policy_ref",
            "budget_policy_ref",
        }
        _reject_unknown(item, allowed, "invalid_test_profile")
        try:
            argv = tuple(item.get("argv", ()))
            environment = tuple(tuple(pair) for pair in item.get("environment", ()))
            profiles.append(
                TestProfileConfig(
                    profile_id=item.get("profile_id", ""),
                    argv=argv,
                    timeout_seconds=item.get("timeout_seconds", 120.0),
                    max_stdout_bytes=item.get("max_stdout_bytes", 256_000),
                    max_stderr_bytes=item.get("max_stderr_bytes", 256_000),
                    environment=environment,
                    release_fields=(
                        tuple(item["release_fields"])
                        if item.get("release_fields") is not None
                        else None
                    ),
                    sensitive=bool(item.get("sensitive", False)),
                    workspace_manifest=tuple(
                        item.get("workspace_manifest", ()),
                    ),
                    profile_version=str(item.get("profile_version", "")),
                    audience_policy_ref=item.get("audience_policy_ref"),
                    input_policy_ref=item.get("input_policy_ref"),
                    candidate_admission_ref=item.get("candidate_admission_ref"),
                    environment_ref=item.get("environment_ref"),
                    release_mode=item.get("release_mode"),
                    producer_rules=tuple(item.get("producer_rules", ())),
                    scratch_policy_ref=item.get("scratch_policy_ref"),
                    budget_policy_ref=item.get("budget_policy_ref"),
                )
            )
        except RuntimeConfigError:
            raise
        except (TypeError, ValueError):
            raise RuntimeConfigError("invalid_test_profile") from None
    return tuple(profiles)


def _parse_required_test_profiles(
    value: Any, *, allow_empty: bool = False
) -> tuple[str, ...]:
    if isinstance(value, list) and not value and allow_empty:
        return ()
    if not isinstance(value, list) or not value or len(value) > 64:
        raise RuntimeConfigError("invalid_required_test_profiles")
    if any(
        not isinstance(profile_id, str)
        or not _PROFILE_ID.fullmatch(profile_id)
        for profile_id in value
    ):
        raise RuntimeConfigError("invalid_required_test_profiles")
    if len(set(value)) != len(value):
        raise RuntimeConfigError("duplicate_required_test_profile")
    return tuple(value)


def _parse_mcp_servers(
    value: Any, base: Path, *, strict: bool = False,
) -> tuple[McpServerConfig, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise RuntimeConfigError("invalid_mcp_server")
    servers: list[McpServerConfig] = []
    for item in value:
        if not isinstance(item, dict):
            raise RuntimeConfigError("invalid_mcp_server")
        allowed = {
            "server_id",
            "command",
            "cwd",
            "environment",
            "request_timeout_seconds",
            "process_start_timeout_seconds",
            "initialize_timeout_seconds",
            "tools_list_timeout_seconds",
            "tool_call_timeout_seconds",
            "io_poll_timeout_seconds",
            "shutdown_timeout_seconds",
            "max_pending_requests",
            "max_inbound_messages",
            "max_list_pages",
            "max_tools",
            "max_notifications_per_window",
            "max_cursor_bytes",
            "max_frame_bytes",
            "max_stderr_bytes",
            "max_result_bytes",
            "decision",
            "side_effect_class",
            "recovery_mode",
            "execution_profile",
            "image_id",
            "resource_limits",
            "read_only_mounts",
            "code_artifacts",
            "container_working_directory",
            "tool_allowlist",
            "user_trust_authorizations",
        }
        _reject_unknown(item, allowed, "invalid_mcp_server")
        # §8.3: v3 JSON must declare an explicit execution_profile for every
        # server; a missing profile cannot silently become host_trusted or
        # sandboxed.  Legacy v1/v2 keeps the pre-I6 behavior (None profile).
        if strict and "execution_profile" not in item:
            raise RuntimeConfigError("mcp_profile_migration_required")
        if strict and "request_timeout_seconds" in item:
            raise RuntimeConfigError("ambiguous_mcp_timeout_config")
        _new_timeouts = {
            "process_start_timeout_seconds",
            "initialize_timeout_seconds",
            "tools_list_timeout_seconds",
            "tool_call_timeout_seconds",
            "io_poll_timeout_seconds",
            "shutdown_timeout_seconds",
        }
        if "request_timeout_seconds" in item and _new_timeouts & set(item):
            raise RuntimeConfigError("ambiguous_mcp_timeout_config")
        try:
            command = tuple(item.get("command", ()))
            cwd_value = item.get("cwd")
            cwd = (
                None
                if cwd_value is None
                else _absolute_path(cwd_value, base, "mcp_cwd")
            )
            environment = tuple(
                tuple(pair) for pair in item.get("environment", ())
            )
            read_only_mounts = tuple(
                tuple(pair) for pair in item.get("read_only_mounts", ())
            )
            code_artifacts = _mcp_code_artifacts(item.get("code_artifacts"))
            resource_limits = _mcp_resource_limits(item.get("resource_limits"))
            user_trust_authorizations = _mcp_user_trust_authorizations(
                item.get("user_trust_authorizations")
            )
            legacy_timeout = item.get("request_timeout_seconds")
            deprecation = legacy_timeout is not None
            tool_call_timeout = item.get(
                "tool_call_timeout_seconds",
                15.0 if legacy_timeout is None else legacy_timeout,
            )
            servers.append(
                McpServerConfig(
                    server_id=item.get("server_id", ""),
                    command=command,
                    cwd=cwd,
                    environment=environment,
                    request_timeout_seconds=(
                        15.0 if legacy_timeout is None else legacy_timeout
                    ),
                    process_start_timeout_seconds=item.get(
                        "process_start_timeout_seconds", 30.0
                    ),
                    initialize_timeout_seconds=item.get(
                        "initialize_timeout_seconds", 30.0
                    ),
                    tools_list_timeout_seconds=item.get(
                        "tools_list_timeout_seconds", 30.0
                    ),
                    tool_call_timeout_seconds=tool_call_timeout,
                    io_poll_timeout_seconds=item.get(
                        "io_poll_timeout_seconds", 0.25
                    ),
                    shutdown_timeout_seconds=item.get(
                        "shutdown_timeout_seconds", 5.0
                    ),
                    max_pending_requests=item.get("max_pending_requests", 64),
                    max_inbound_messages=item.get("max_inbound_messages", 1024),
                    max_list_pages=item.get("max_list_pages", 32),
                    max_tools=item.get("max_tools", 512),
                    max_notifications_per_window=item.get(
                        "max_notifications_per_window", 64
                    ),
                    max_cursor_bytes=item.get("max_cursor_bytes", 4096),
                    max_frame_bytes=item.get("max_frame_bytes", 1_048_576),
                    max_stderr_bytes=item.get("max_stderr_bytes", 262_144),
                    max_result_bytes=item.get("max_result_bytes", 1_048_576),
                    request_timeout_deprecation=deprecation,
                    decision=_decision(item.get("decision", "ask")),
                    side_effect_class=item.get("side_effect_class", "read_only"),
                    recovery_mode=item.get("recovery_mode", "retry"),
                    execution_profile=_mcp_profile(item.get("execution_profile")),
                    image_id=item.get("image_id"),
                    resource_limits=resource_limits,
                    read_only_mounts=read_only_mounts,
                    code_artifacts=code_artifacts,
                    container_working_directory=item.get(
                        "container_working_directory"
                    ),
                    tool_allowlist=(
                        None
                        if item.get("tool_allowlist") is None
                        else tuple(item.get("tool_allowlist"))
                    ),
                    user_trust_authorizations=user_trust_authorizations,
                )
            )
        except RuntimeConfigError:
            raise
        except (TypeError, ValueError):
            raise RuntimeConfigError("invalid_mcp_server") from None
    return tuple(servers)


def _mcp_profile(value: Any) -> McpExecutionProfile | None:
    """Parse one explicit execution_profile; None stays legacy (unset)."""
    if value is None:
        return None
    if isinstance(value, McpExecutionProfile):
        return value
    if not isinstance(value, str):
        raise RuntimeConfigError("invalid_mcp_server")
    try:
        return McpExecutionProfile(value)
    except ValueError:
        raise RuntimeConfigError("invalid_mcp_server") from None


def _mcp_resource_limits(value: Any) -> McpResourceLimits | None:
    if value is None:
        return None
    if isinstance(value, McpResourceLimits):
        return value
    if not isinstance(value, dict):
        raise RuntimeConfigError("invalid_mcp_resource_limits")
    allowed = {"cpus", "memory_bytes", "pids", "tmpfs_bytes", "process_count"}
    _reject_unknown(value, allowed, "invalid_mcp_resource_limits")
    try:
        return McpResourceLimits(
            cpus=value.get("cpus", 1.0),
            memory_bytes=value.get("memory_bytes", 512 * 1024 * 1024),
            pids=value.get("pids", 256),
            tmpfs_bytes=value.get("tmpfs_bytes", 64 * 1024 * 1024),
            process_count=value.get("process_count", 1),
        )
    except RuntimeConfigError:
        raise
    except (TypeError, ValueError):
        raise RuntimeConfigError("invalid_mcp_resource_limits") from None


def _mcp_user_trust_authorizations(
    value: Any,
) -> McpUserTrustAuthorization | None:
    """单个 MCP 服务的 user_trust 三维授权；缺失/None = 未声明。"""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise RuntimeConfigError("invalid_mcp_server")
    allowed = {"destinations", "operations", "data_kinds"}
    if set(value) - allowed:
        raise RuntimeConfigError("invalid_mcp_server")

    def _texts(name: str) -> tuple[str, ...]:
        raw = value.get(name, [])
        if not isinstance(raw, list) or len(raw) > 1024:
            raise RuntimeConfigError("invalid_mcp_server")
        seen: set[str] = set()
        items: list[str] = []
        for entry in raw:
            if (
                not isinstance(entry, str)
                or not entry
                or len(entry) > 4096
                or any(ord(char) < 32 or ord(char) == 127 for char in entry)
                or entry in seen
            ):
                raise RuntimeConfigError("invalid_mcp_server")
            seen.add(entry)
            items.append(entry)
        return tuple(items)

    try:
        return McpUserTrustAuthorization(
            destinations=_texts("destinations"),
            operations=_texts("operations"),
            data_kinds=_texts("data_kinds"),
        )
    except RuntimeConfigError:
        raise
    except (TypeError, ValueError):
        raise RuntimeConfigError("invalid_mcp_server") from None


def _mcp_code_artifacts(value: Any) -> tuple[McpCodeArtifact, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise RuntimeConfigError("invalid_mcp_server")
    artifacts: list[McpCodeArtifact] = []
    for entry in value:
        if not isinstance(entry, dict):
            raise RuntimeConfigError("invalid_mcp_server")
        allowed = {"role", "argv_index"}
        _reject_unknown(entry, allowed, "invalid_mcp_server")
        artifacts.append(
            McpCodeArtifact(
                entry.get("role", ""),
                entry.get("argv_index", -1),
            )
        )
    return tuple(artifacts)


def _parse_policy(value: Any) -> PolicyConfig:
    if not isinstance(value, dict):
        raise RuntimeConfigError("invalid_policy_config")
    allowed = {
        "policy_version",
        "read_decision",
        "patch_decision",
        "test_decision",
        "principal_scopes",
        "protected_paths",
    }
    _reject_unknown(value, allowed, "invalid_policy_config")
    try:
        return PolicyConfig(
            policy_version=value.get("policy_version", "policy-v1"),
            read_decision=_decision(value.get("read_decision", "allow")),
            patch_decision=_decision(value.get("patch_decision", "allow")),
            test_decision=_decision(value.get("test_decision", "allow")),
            principal_scopes=tuple(
                value.get(
                    "principal_scopes",
                    (
                        "workspace.read",
                        "workspace.write",
                        "sandbox.test",
                        "mcp.use",
                    ),
                )
            ),
            protected_paths=tuple(value.get("protected_paths", ())),
        )
    except RuntimeConfigError:
        raise
    except (TypeError, ValueError):
        raise RuntimeConfigError("invalid_policy_config") from None


def _decision(value: Any) -> Decision:
    if isinstance(value, Decision):
        return value
    if not isinstance(value, str):
        raise RuntimeConfigError("invalid_policy_decision")
    try:
        return Decision(value)
    except ValueError:
        raise RuntimeConfigError("invalid_policy_decision") from None


def _absolute_path(value: Any, base: Path, code: str) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise RuntimeConfigError(f"invalid_{code}_path")
    expanded = os.path.expandvars(value)
    path = Path(expanded).expanduser()
    if not path.is_absolute():
        path = base / path
    return path.resolve()


def _reject_unknown(value: dict[str, Any], allowed: set[str], code: str) -> None:
    if set(value) - allowed:
        raise RuntimeConfigError(code)


def _json_safe(value: Any) -> bool:
    """Return True when value survives lossless JSON round-tripping."""
    if value is None or isinstance(value, (str, bool, int)):
        return True
    if isinstance(value, float):
        return value == value and value not in (float("inf"), float("-inf"))
    if isinstance(value, (list, tuple)):
        return all(_json_safe(item) for item in value)
    if isinstance(value, dict):
        return all(
            isinstance(key, str) and _json_safe(item) for key, item in value.items()
        )
    return False


def _non_empty_text(value: Any, code: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise RuntimeConfigError(f"invalid_{code}")
    if any(
        (ord(char) < 32 and char not in "\n\t") or ord(char) == 127
        for char in value
    ):
        raise RuntimeConfigError(f"invalid_{code}")
    return value


def _provider_name(value: Any, code: str) -> str:
    text = _non_empty_text(value, code)
    if len(text) > 64 or not all(char.isalnum() or char in "_-" for char in text):
        raise RuntimeConfigError(f"invalid_{code}")
    return text
