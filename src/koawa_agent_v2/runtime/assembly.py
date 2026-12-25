"""P0 runtime assembly: one real model/tool/policy/ledger/recovery chain.

``assemble_runtime`` is the only supported way to combine the production slices
for a real provider.  It intentionally builds the full verified coding registry
(D3+D4+D5), binds it behind the D9 policy gate and D7 ledger, and runs it through
the D2 loop and D6 worker.
"""

from __future__ import annotations

import logging
import re
import shutil
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from uuid import UUID, uuid4

from ..authorization.approval_service import ApprovalService
from ..agents.control import AgentControlPlane
from ..control.durable_json import CanonicalTextPolicy
from ..control.models import TurnStatus
from ..control.runtime import ThreadRuntime
from ..control.sqlite_store import SqliteEventStore
from ..execution.loop import (
    AgentLoop,
    AgentLoopLimits,
    ToolExecutionContext,
    ToolExecutionResult,
)
from ..execution.worker import TurnWorker
from ..ledger import (
    IDEMPOTENT_WRITE_PROFILE,
    MANUAL_WRITE_PROFILE,
    QUERYABLE_WRITE_PROFILE,
    READ_ONLY_PROFILE,
    LedgerExecutor,
    ToolLedgerStore,
)
from ..mcp import McpSession, StdioTransport
from ..mcp.activation import (
    ActivationService,
    ActivationView,
    AuthorizedLaunchTicket,
    McpActivationError,
    StagedLaunchPlan,
    process_start_scope,
    stage_code_artifacts,
)
from ..mcp.launcher import (
    HostTrustedLauncher,
    McpProcessLauncher,
    SandboxedLauncher,
)
from ..mcp.tool_binding import McpBinding, McpCatalog, build_mcp_registry
from ..mcp.transport import TransportError
from ..model.openai_client import OpenAICompatibleChatClient
from ..security import SecurityGate
from .config import resolve_canary_key
from ..disclosure import recipient_from_provider
from ..model.protocol import ModelContextItem
from ..model.stream import StreamLimits
from ..authorization.policy import (
    ActionKind,
    Decision,
    PolicyEngine,
    PolicyRule,
    Principal,
    ResolvedAction,
    SideEffectClass,
    canonical_arguments,
)
from ..recovery import CheckpointStore
from ..sandbox.protocol import SandboxCommandProfile, SandboxError
from ..sandbox.runtime import DockerCommandRunner
from ..telemetry.trace import BestEffortTraceSink, TraceSink, TraceStore
from ..tools.registry import ToolRegistry
from ..verification.runner import (
    CommandProfile,
    CommandRunnerError,
    RepositoryTrust,
    TrustedCommandRunner,
)
from ..verification.git import GitFacade, GitFacadeError
from ..verification.finalization import VerificationLimits
from ..verification.tools import build_verified_coding_tool_registry
from ..plan import PlanBoard
from .composite_registry import CompositeToolRegistry
from .config import (
    McpExecutionProfile,
    McpServerConfig,
    ProviderConfig,
    RepositoryTrustMode,
    RuntimeConfig,
    RuntimeConfigError,
    SandboxRunner,
    TestProfileConfig,
    WorkspaceMode,
    resolve_api_key,
)
from .modes.model_context import (
    model_instructions,
    test_profiles_instruction,
    workspace_scope,
)
from .loop_factory import AgentLoopFactory, build_agent_loop

_logger = logging.getLogger(__name__)

_ASSEMBLY_ERROR = re.compile(r"[a-z][a-z0-9_]{0,127}")

READ_TOOL_NAMES = (
    "read_file",
    "list_files",
    "search_text",
    "git_status",
    "git_diff",
    "finalize_task",
    # Audit F15: both tools are registered into the production registry and
    # classified READ_ONLY by the resolver/ledger profile, but were missing
    # from the policy rule's tool list -> denied_by_default ("registered but
    # dead").  update_plan mutates only the in-memory PlanBoard; repo_map is
    # a pure read.
    "update_plan",
    "repo_map",
    # N1 (WP-E): bounded result-retrieval reads — thread-scoped, three-valued
    # availability, per-profile granularity via release contracts.  Same
    # registered-but-dead failure class as F15 if omitted here.
    "read_result_projection",
    "search_result_projections",
    # Lane F: 委派入口由父回合调用。它只签发受限子 Agent 并排队 TASK，
    # 子权限必须 ⊆ 父权限；不直接改写工作区，故按 READ_ONLY 授权/恢复。
    "dispatch_child_task",
    # 起点快照捕获:只读父级工作目录生成会话快照,不改真实目录;与派单入口
    # 同一类只签发/准备受限子回合资源的入口。
    "capture_workspace_snapshot",
)
WRITE_TOOL_NAMES = ("apply_patch",)
TEST_TOOL_NAMES = ("run_test_profile", "request_dependency_preparation")
# Issue #8: structured argv only, allowlist-gated, default deny.  Registered
# only when ``policy.shell_mode`` is not "disabled".
SHELL_TOOL_NAMES = ("run_shell",)

#: user_trust 档内置工具面：只包含装配层实际交给用户模型的内置工具身份。
#: 按仓库根工作的 git_status/git_diff/repo_map 不在其中——它们的访问范围由
#: workspace_root 决定，无法被挂载 gate 约束，user_trust 装配时从 catalog 移除。
_USER_TRUST_BUILTIN_TOOL_IDS = (
    "read_file",
    "list_files",
    "search_text",
    "apply_patch",
    "run_test_profile",
    "finalize_task",
    "update_plan",
    # Lane F: user_trust 也接委派；子 Agent 的工作区准备仍由档位会话 gate
    # 约束，工具面必须显式列入，否则会被 tool_surface_gate 拒绝。
    "dispatch_child_task",
    "capture_workspace_snapshot",
)


class RuntimeAssemblyError(RuntimeError):
    """Stable, content-free assembly failure for operator-facing CLI output."""

    def __init__(self, code: str) -> None:
        if not isinstance(code, str) or not _ASSEMBLY_ERROR.fullmatch(code):
            raise ValueError("invalid assembly error code")
        self.code = code
        super().__init__(code)


@dataclass(frozen=True, slots=True, repr=False)
class AssembledRuntime:
    config: RuntimeConfig
    store: SqliteEventStore
    runtime: ThreadRuntime
    ledger: ToolLedgerStore
    approvals: ApprovalService
    trace: TraceStore
    trace_sink: TraceSink
    registry: object
    executor: LedgerExecutor
    client: object
    worker: TurnWorker
    checkpoint_store: CheckpointStore
    correlation_id: object
    loop: AgentLoop
    # 每 Turn 独立 Loop 的工厂；装配 `loop` 只作为原型供既有直接调用者。
    loop_factory: object | None = None
    # 线程级委派运行时（read_only 明确不接委派，保持 None）。
    delegation: object | None = None
    # 下一张单注入：子回合工作区准备回调（agent_id/run_id 维度）。
    child_workspace_provider: object | None = None
    mcp_sessions: tuple[tuple[McpServerConfig, McpSession, McpCatalog], ...] = ()
    # D24 W1: thread-lifetime plan board shared by the tool registry and the
    # session projection; durable journal binding happens per session.
    plan_board: object | None = None
    # 工作区档位会话（未配置档位时全为 None，保持基线装配对象不变）。
    read_only_mode: object | None = None
    sandbox_write_mode: object | None = None
    sandbox_private_root: object | None = None
    workspace_write_session: object | None = None
    workspace_write_candidate: object | None = None
    workspace_write_agent_id: object | None = None
    workspace_write_run_id: object | None = None
    user_trust_mode: object | None = None
    # user_trust 的挂载 gate 读取本字段指向的当前 mode；扩围批准后必须
    # rebind，否则旧实例仍按旧授权放行（模式模块没有第二份状态）。
    user_trust_gate: object | None = None
    # 中性模式门面：app 只调用它，不再分支具体模式对象。
    mode_facade: object | None = None
    # Idempotent teardown marker (frozen dataclass: mutated via object.__setattr__).
    _closed: bool = field(default=False, init=False, repr=False, compare=False)

    def __repr__(self) -> str:
        return (
            f"AssembledRuntime(repo={str(self.config.repo)!r}, "
            f"db={str(self.config.db)!r}, provider_model={self.config.provider.model!r})"
        )

    def build_worker(
        self,
        initial_context: Sequence[ModelContextItem] = (),
        *,
        task_mode: bool = True,
        claim_gate: bool = False,
    ) -> TurnWorker:
        """Build a fresh TurnWorker over a fresh AgentLoop instance.

        task_mode=False drops the D5 completion gate: conversational turns may
        stop without a finalize_task evidence trail (verification_required
        would otherwise reject any chat reply).  Each call builds an
        independent Loop through ``loop_factory``: AgentLoop carries per-turn
        mutable state, so concurrent parent/child Turns must never share it.
        """
        factory = self.loop_factory
        if factory is None:
            raise RuntimeAssemblyError("loop_factory_missing")
        loop = build_agent_loop(
            factory, task_mode=task_mode, claim_gate=claim_gate,
        )
        return TurnWorker(
            self.runtime,
            loop,
            provider=self.config.provider.provider,
            model=self.config.provider.model,
            instructions=model_instructions(self.config.system_prompt, self.config.workspace_mode),
            initial_context=tuple(initial_context),
            max_output_tokens=self.config.provider.max_output_tokens,
            checkpoint_store=self.checkpoint_store,
            owner_id=self.config.owner_id,
            lease_seconds=self.config.lease_seconds,
            disclosure_mode=self.config.disclosure_mode,
            recipient=recipient_from_provider(self.config.provider),
            slot_gate=getattr(self.delegation, "slot_gate", None),
        )

    def recover_child_turns(self, thread_id) -> tuple:
        """恢复该线程已知根 Agent 的子回合；无委派装配时返回空。"""

        delegation = self.delegation
        if delegation is None:
            return ()
        return delegation.recover_thread(thread_id)

    def resume_parent_turn(self, turn_id, *, chat: bool | None = None):
        """Execute a resumed parent Turn with the standard worker settings.

        The assembly-level, command-independent continuation entry: it uses
        the same context, task/chat selection and claim gate as a fresh
        command and drives waiting-child pauses until the Turn settles.  Chat
        Turns are recognised from the durable thread workspace reference when
        the caller has no in-process chat-turn set (fresh process).
        """

        resolved = UUID(str(turn_id))
        current = self.runtime.get_turn(resolved)
        if current.status is not TurnStatus.QUEUED:
            return None
        if chat is None:
            chat = self._is_chat_turn(current)
        instruction = test_profiles_instruction(self.config)
        standing = () if instruction is None else (instruction,)
        if chat:
            build_worker = lambda: self.build_worker(
                standing, task_mode=False, claim_gate=True,
            )
        else:
            build_worker = lambda: self.build_worker(standing, task_mode=True)
        current_id, current_version = current.turn_id, current.version
        while True:
            result = build_worker().execute(current_id, current_version)
            turn = result.turn
            if turn.status is not TurnStatus.PAUSED:
                return result
            status = self.advance_waiting_parent(turn.turn_id)
            if status is not TurnStatus.QUEUED:
                return result
            queued = self.runtime.get_turn(turn.turn_id)
            if queued.status is not TurnStatus.QUEUED:
                return result
            current_id, current_version = queued.turn_id, queued.version

    def _is_chat_turn(self, turn) -> bool:
        try:
            thread = self.runtime.get_thread(turn.thread_id)
        except Exception:
            return False
        ref = getattr(thread, "workspace_ref", "")
        return isinstance(ref, str) and ref.startswith("chat-")

    def advance_waiting_parent(self, turn_id):
        """Drive queued children of a waiting parent Turn (#51)."""

        delegation = self.delegation
        if delegation is None:
            return None
        advance = getattr(delegation, "advance_waiting_parent", None)
        if not callable(advance):
            return None
        return advance(turn_id)

    def register_parent_runner(self, turn_id, runner) -> None:
        """Register how to execute a paused delegation parent after resume."""

        delegation = self.delegation
        if delegation is None:
            return
        register = getattr(delegation, "register_parent_runner", None)
        if callable(register):
            register(turn_id, runner)

    def delegation_descriptor(self) -> dict[str, object] | None:
        """Return the mode-owned delegation descriptor, when the mode has one.

        F8 keeps the existing source-side/parent-side merge gates; the only
        thing the assembly contributes is the *start* reference.  For
        ``sandbox_write`` this is the candidate baseline
        (``delegation_descriptor()["start_ref"]``), never ``config.repo``'s
        current HEAD.
        """
        mode = self.sandbox_write_mode
        if mode is None:
            return None
        describe = getattr(mode, "delegation_descriptor", None)
        if not callable(describe):
            return None
        return describe()

    def close(self) -> None:
        """Idempotent teardown in reverse assembly order (doc 3.6).

        Closes every successfully created MCP session/transport in reverse
        assembly order. Re-calling close() is a no-op; close failures are
        logged and never escape, so teardown always converges to a fully
        closed runtime.
        """
        if self._closed:
            return
        object.__setattr__(self, "_closed", True)
        _close_mcp_sessions([item[1] for item in self.mcp_sessions])
        # 委派宿主的 keeper 线程与进程内名额不随档位资源回收；基线档也有
        # delegation，因此无条件关闭（close 幂等）。
        delegation = self.delegation
        if delegation is not None:
            # Let background parent continuations finish before the scheduler
            # drops process-local slot leases and snapshots close.
            wait_for_continuations = getattr(
                delegation, "wait_for_continuations", None,
            )
            if callable(wait_for_continuations):
                try:
                    wait_for_continuations(timeout=10.0)
                except Exception as exc:
                    _logger.warning(
                        "delegation continuation wait failed: %r", exc,
                    )
            scheduler = getattr(delegation, "scheduler", None)
            close = getattr(scheduler, "close", None)
            if callable(close):
                try:
                    close()
                except Exception as exc:
                    _logger.warning("delegation close failed: %r", exc)
            close_owner = getattr(delegation, "close", None)
            if callable(close_owner):
                try:
                    close_owner()
                except Exception as exc:
                    _logger.warning("delegation snapshot close failed: %r", exc)
        if self.config.workspace_mode is not None:
            _close_mode_resources(self)

    def __enter__(self) -> "AssembledRuntime":
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.close()


@dataclass(frozen=True, slots=True, repr=False)
class ControlPlaneRuntime:
    """I6 §8.9: control-plane resources only; never spawns MCP processes.

    status / doctor / approvals / approve / deny / cancel run entirely from
    this object; the execution plane (model client + MCP processes) is
    assembled lazily on the first real run/resume/chat.
    """

    config: RuntimeConfig
    config_base_dir: Path
    store: SqliteEventStore
    runtime: ThreadRuntime
    ledger: ToolLedgerStore
    approvals: ApprovalService
    trace: TraceStore
    trace_sink: TraceSink
    checkpoint_store: CheckpointStore
    correlation_id: object
    # None only for modes that never create or start MCP activation
    # (read_only / sandbox_write).
    activation: ActivationService | None
    staging_root: Path
    # read_only/sandbox_write 不要求宿主是 Git 仓库，因此允许为 None。
    git: GitFacade | None
    # 全 Runtime 唯一的 AgentControlPlane（owner 与 ThreadRuntime 一致）。
    agent_control: AgentControlPlane | None = None
    read_only_mode: object | None = None
    # True only when sandbox_write was explicitly selected; lets the app
    # reject delivery commands before lazily assembling a non-sandbox plane.
    sandbox_write_enabled: bool = False
    # Mode-derived capability flags consumed by app command entry points so a
    # wrong-mode command never has to assemble an execution plane first.
    read_expansion_supported: bool = False
    user_trust_enabled: bool = False
    _execution: object | None = field(
        default=None, init=False, repr=False, compare=False,
    )
    _closed: bool = field(default=False, init=False, repr=False, compare=False)

    def attach_execution(self, execution: object) -> None:
        object.__setattr__(self, "_execution", execution)

    @property
    def client(self):
        execution = self._execution
        return None if execution is None else getattr(execution, "client", None)

    @property
    def loop(self):
        execution = self._execution
        return None if execution is None else getattr(execution, "loop", None)

    @property
    def worker(self):
        execution = self._execution
        return None if execution is None else getattr(execution, "worker", None)

    @property
    def executor(self):
        execution = self._execution
        return None if execution is None else getattr(execution, "executor", None)

    @property
    def mcp_sessions(self) -> tuple:
        execution = self._execution
        return () if execution is None else getattr(execution, "mcp_sessions", ())

    def build_worker(
        self,
        initial_context: Sequence[ModelContextItem] = (),
        *,
        task_mode: bool = True,
        claim_gate: bool = False,
    ) -> TurnWorker:
        execution = self._execution
        if execution is None:
            raise RuntimeAssemblyError("execution_plane_not_assembled")
        return execution.build_worker(
            initial_context, task_mode=task_mode, claim_gate=claim_gate,
        )

    def close(self) -> None:
        """Close the execution plane (if any) and the control staging dir."""
        if self._closed:
            return
        object.__setattr__(self, "_closed", True)
        execution = self._execution
        if execution is not None:
            try:
                execution.close()
            except Exception as exc:
                _logger.warning("execution plane close failed: %r", exc)
        staging = self.staging_root
        if staging is not None:
            try:
                import shutil as _shutil

                _shutil.rmtree(staging, ignore_errors=True)
            except Exception:
                pass

    def __enter__(self) -> "ControlPlaneRuntime":
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.close()


@dataclass(frozen=True, slots=True)
class GrantedExecutionPlan:
    """Preflight outcome: every activated server has an effective grant."""

    activated_plans: Mapping[str, StagedLaunchPlan]
    activated_views: Mapping[str, ActivationView]
    legacy_servers: tuple[McpServerConfig, ...] = ()


@dataclass(frozen=True, slots=True)
class ActivationPending:
    """Preflight outcome: durable mcp_process_start ASKs exist; no Turn yet."""

    requests: Mapping[str, ActivationView]

    @property
    def request_ids(self) -> tuple[str, ...]:
        return tuple(
            view.request_id_str for view in self.requests.values()
        )


def _close_mcp_sessions(sessions: Sequence[object]) -> None:
    """Close sessions in reverse assembly order; never raises."""
    for session in reversed(tuple(sessions)):
        try:
            session.close()
        except Exception as exc:
            _logger.warning("mcp session close failed: %r", exc)


def _close_mode_resources(assembled: AssembledRuntime) -> None:
    """Close非缺省档位的 registry/候选资源；失败只记录，不阻断 teardown。"""
    registry = assembled.registry
    close_registry = getattr(registry, "close", None)
    if callable(close_registry):
        try:
            close_registry()
        except Exception as exc:
            _logger.warning("workspace mode registry close failed: %r", exc)
    else:
        # CompositeToolRegistry has no close(): release each delegate's
        # resolver/root handle explicitly (MCP sessions close separately).
        for delegate in getattr(registry, "_delegates", ()):
            close_delegate = getattr(delegate, "close", None)
            if callable(close_delegate):
                try:
                    close_delegate()
                except Exception as exc:
                    _logger.warning(
                        "workspace mode delegate close failed: %r", exc,
                    )
    sandbox = assembled.sandbox_write_mode
    if sandbox is not None:
        try:
            sandbox.discard()
        except Exception as exc:
            _logger.warning("sandbox_write discard failed: %r", exc)
    private_root = assembled.sandbox_private_root
    if private_root is not None:
        # delivery.lock 缺省落在 candidate_root.parent；连同私有根父目录清理。
        shutil.rmtree(str(private_root), ignore_errors=True)
    session = assembled.workspace_write_session
    if session is not None:
        agent_id = assembled.workspace_write_agent_id
        run_id = assembled.workspace_write_run_id
        worktrees = getattr(session, "worktrees", None)
        reap = getattr(worktrees, "reap", None)
        if (
            callable(reap)
            and isinstance(agent_id, UUID)
            and isinstance(run_id, UUID)
        ):
            try:
                reap(agent_id, run_id, reason="runtime_closed")
            except Exception as exc:
                _logger.warning("workspace_write reap failed: %r", exc)
        try:
            session.close()
        except Exception as exc:
            _logger.warning("workspace_write session close failed: %r", exc)


def _open_read_only_mode(root: Path):
    """打开 read_only 档位会话；工作区错误统一映射为稳定装配错误。"""
    from .modes import ReadOnlyMode, ReadOnlyModeError

    try:
        return ReadOnlyMode.open(root)
    except ReadOnlyModeError as exc:
        raise RuntimeAssemblyError(exc.code) from None


def _workspace_write_mcp_gate(session_getter):
    """Require the task grant's tool dimension before an MCP call executes."""

    def gate(server_config: McpServerConfig, binding: McpBinding, call) -> None:
        from ..errors import AgentError

        session = session_getter()
        if session is None:
            raise AgentError("workspace_write_session_unavailable")
        grant = getattr(session, "grant", None)
        if grant is None or not grant.authorizes_tool(call.name):
            raise AgentError("workspace_write_tool_not_authorized")

    return gate



def assemble_control_plane(
    config: RuntimeConfig,
    *,
    config_base_dir: Path | None = None,
) -> ControlPlaneRuntime:
    """Control plane only: no model client, no MCP process spawn (I6 §8.9)."""
    if not isinstance(config, RuntimeConfig):
        raise TypeError("config must be RuntimeConfig")
    if not config.repo.is_dir():
        raise RuntimeAssemblyError("repo_not_found")
    base_dir = (
        Path(config_base_dir).resolve()
        if config_base_dir is not None
        else config.repo
    )
    try:
        store = SqliteEventStore(config.db, durable_limits=config.durable_limits)
        runtime = ThreadRuntime(
            store,
            actor="p0-runtime",
            # F2: sessions record the configured owner; the AgentControlPlane
            # below issues roots only from sessions carrying the same owner.
            owner_id=config.owner_id,
            text_policy=CanonicalTextPolicy.from_ingress(config.durable_limits),
        )
        # 全 Runtime 唯一的控制面；owner 必须与 ThreadRuntime 一致。
        agent_control = AgentControlPlane(
            store,
            owner_id=config.owner_id,
            root_principal_id="root",
        )
        ledger = ToolLedgerStore(store)
        approvals = ApprovalService(
            store,
            ledger,
            budget_action_limits=dict(config.budget_action_limits),
        )
        trace = TraceStore(store)
        trace_sink = BestEffortTraceSink(trace)
        correlation_id = uuid4()
        mcp_disabled = config.workspace_mode in (
            WorkspaceMode.READ_ONLY,
            WorkspaceMode.SANDBOX_WRITE,
        )
        # read_only / sandbox_write never stage, request or start an MCP
        # activation: the service itself is not constructed for those modes.
        activation = (
            None
            if mcp_disabled
            else ActivationService(store, approval_ttl_seconds=300)
        )
        staging_root = Path(tempfile.mkdtemp(prefix="koawa-mcp-staging-"))
        checkpoint_store = CheckpointStore(store)
        # read_only 与 sandbox_write 不要求宿主是 Git 仓库：前者直接读文件，
        # 后者在私有副本内 git init。其它档位保持基线的 git facade 边界。
        read_only_mode = None
        git: GitFacade | None = None
        if config.workspace_mode is WorkspaceMode.READ_ONLY:
            read_only_mode = _open_read_only_mode(config.repo)
        elif config.workspace_mode is not WorkspaceMode.SANDBOX_WRITE:
            # Same repo boundary the execution registry uses: construct the git
            # facade so not_a_git_repository surfaces at control construction.
            from ..tools.workspace import WorkspacePathResolver

            git = GitFacade(
                config.repo,
                WorkspacePathResolver(config.repo),
            )
        return ControlPlaneRuntime(
            config=config,
            config_base_dir=base_dir,
            store=store,
            runtime=runtime,
            ledger=ledger,
            approvals=approvals,
            trace=trace,
            trace_sink=trace_sink,
            checkpoint_store=checkpoint_store,
            correlation_id=correlation_id,
            activation=activation,
            staging_root=staging_root,
            git=git,
            agent_control=agent_control,
            read_only_mode=read_only_mode,
            sandbox_write_enabled=(
                config.workspace_mode is WorkspaceMode.SANDBOX_WRITE
            ),
            read_expansion_supported=(
                config.workspace_mode
                in (WorkspaceMode.READ_ONLY, WorkspaceMode.USER_TRUST)
            ),
            user_trust_enabled=(
                config.workspace_mode is WorkspaceMode.USER_TRUST
            ),
        )
    except (RuntimeConfigError, RuntimeAssemblyError):
        raise
    except GitFacadeError as exc:
        raise RuntimeAssemblyError(getattr(exc, "code", "git_facade_failed")) from None
    except CommandRunnerError as exc:
        raise RuntimeAssemblyError(getattr(exc, "code", "command_runner_failed")) from None
    except SandboxError as exc:
        raise RuntimeAssemblyError(getattr(exc, "code", "sandbox_failed")) from None
    except Exception as exc:
        raise RuntimeAssemblyError("runtime_assembly_failed") from None


def _process_start_decision(
    server_config: McpServerConfig,
    scopes: tuple[str, ...],
) -> tuple[str, str]:
    """Policy decision for one process start (I6 §8.5)."""
    profile = server_config.execution_profile
    if profile is McpExecutionProfile.HOST_TRUSTED:
        scope = process_start_scope(profile)
        if scope not in scopes:
            return ("deny", scope)
        return ("ask", scope)
    if profile is McpExecutionProfile.SANDBOXED:
        # D25 W4: a valid sandboxed profile is a controlled allow inside the
        # mcp.use scope - the container boundary is the safety story, and the
        # per-tool policy/ledger chain still applies afterwards.
        scope = process_start_scope(profile)
        if scope not in scopes:
            return ("deny", scope)
        return ("allow", scope)
    # D25 W1: legacy (None-profile) configs lost the implicit allow in normal
    # assembly.  Only an explicitly marked test fixture keeps the old
    # decision; file-borne configs can never carry the marker.
    if not server_config.legacy_fixture:
        raise RuntimeAssemblyError("mcp_legacy_profile_requires_migration")
    return ("allow", process_start_scope(None))


def preflight_execution_activation(
    control: ControlPlaneRuntime,
    *,
    command_context: str,
) -> GrantedExecutionPlan | ActivationPending:
    """Resolve activated MCP launch identity + policy (I6 §8.5)."""
    if not isinstance(control, ControlPlaneRuntime):
        raise TypeError("control must be ControlPlaneRuntime")
    # read_only 与 sandbox_write 全程禁用 MCP：不 stage、不产生 pending ASK。
    if control.config.workspace_mode in (
        WorkspaceMode.READ_ONLY,
        WorkspaceMode.SANDBOX_WRITE,
    ):
        return GrantedExecutionPlan(activated_plans={}, activated_views={})
    activated_plans: dict[str, StagedLaunchPlan] = {}
    activated_views: dict[str, ActivationView] = {}
    legacy_servers: list[McpServerConfig] = []
    scopes = control.config.policy.principal_scopes
    try:
        for server_config in control.config.mcp_servers:
            if server_config.execution_profile is None:
                legacy_servers.append(server_config)
                continue
            plan = stage_code_artifacts(
                server_config,
                base_dir=control.config_base_dir,
                staging_root=control.staging_root,
            )
            decision, scope = _process_start_decision(
                server_config, scopes,
            )
            view = control.activation.plan_start(
                plan.identity,
                principal_id="root",
                scope=scope,
                decision=decision,
            )
            activated_plans[server_config.server_id] = plan
            activated_views[server_config.server_id] = view
    except McpActivationError as exc:
        raise RuntimeAssemblyError(getattr(exc, "code", "mcp_activation_failed")) from None
    pending = {
        server_id: view
        for server_id, view in activated_views.items()
        if view.status == ActivationService.STATUS_REQUESTED
    }
    if pending:
        return ActivationPending(requests=pending)
    return GrantedExecutionPlan(
        activated_plans=activated_plans,
        activated_views=activated_views,
        legacy_servers=tuple(legacy_servers),
    )


def _make_projection_publisher(store, runtime, ledger, disclosure_mode, recipient):
    """WP-D/R2: build the in-loop test-projection publication hook.

    Lazy import keeps the retrieval module out of assembly when unused; the
    hook itself is failure-isolated (never fails the turn, never re-runs
    tools) and the terminal catch-up stays authoritative for recovery.
    """

    from ..retrieval.projection import make_test_receipt_publisher

    return make_test_receipt_publisher(
        store, ledger, runtime,
        disclosure_mode=disclosure_mode,
        recipient=recipient,
    )


def _verification_limits(config: RuntimeConfig) -> VerificationLimits:
    # Hardening E1/E2: the JSON config admits up to 64 required profiles while
    # VerificationLimits defaults to max_test_runs=4, so 5+ profiles were
    # structurally unsatisfiable (the 5th reservation always failed).
    # Derive the budget from the config: every required profile must fit at
    # least one full pass plus repair cycles, inside the 1..32 bound.
    required_count = len(config.required_test_profiles or ())
    configured_runs = config.verification_max_test_runs
    return VerificationLimits(
        max_test_runs=(
            configured_runs
            if configured_runs is not None
            else min(32, max(4, 4 * required_count))
        )
    )


def _retrieval_registrar(
    control: ControlPlaneRuntime, runner, *, dependency_scope=None
):
    def _register_retrieval_tools(built_registry):
        # Hardening 2026-09-19 (WP-E): metadata-only history recall for the
        # model - thread-scoped, no result bodies.
        from ..retrieval.recall_tool import register_recall_tool

        register_recall_tool(
            built_registry, store=control.store, runtime=control.runtime
        )
        # R2 slice (b) + N1: read/search published result projections -
        # thread-scoped, three-valued availability, no raw bodies.  The
        # contract resolver gives the search per-profile granularity from
        # the CURRENT release contracts.
        from ..retrieval.result_read_tool import register_result_read_tool

        register_result_read_tool(
            built_registry,
            store=control.store,
            runtime=control.runtime,
            contract_resolver=getattr(runner, "release_contract", None),
            dependency_scope=dependency_scope,
        )

    return _register_retrieval_tools


def _dependency_scope(config: RuntimeConfig):
    """C1 依赖准备范围;没配置允许的包就是 None(不注册依赖准备工具)。"""

    if not config.policy.dependency_allowed_packages:
        return None
    from ..verification.dependency_preparation import DependencyScope

    return DependencyScope(
        allowed_packages=config.policy.dependency_allowed_packages,
        allow_install=config.policy.dependency_allow_install,
        max_packages=config.policy.dependency_max_packages,
        index_urls=config.policy.dependency_index_urls,
    )


def _shell_registrar(config: RuntimeConfig) -> tuple:
    """Issue #8: restricted shell.  Registered only when an explicit mode
    and allowlist are configured; the policy decision defaults to deny,
    so "registered" never means "usable"."""

    if config.policy.shell_mode == "disabled":
        return ()
    from ..tools.shell import (
        ShellExecutor,
        ShellLimits,
        ShellMode,
        ShellTool,
        shell_tool_spec,
    )

    shell_limits = ShellLimits(
        allowed_programs=tuple(config.policy.shell_allowlist),
        max_output_chars=config.policy.shell_max_output_chars,
        max_timeout_seconds=config.policy.shell_max_timeout_seconds,
    )
    shell_executor = ShellExecutor(
        config.repo,
        shell_limits,
        mode=ShellMode(config.policy.shell_mode),
        image_id=config.sandbox.image_id,
        docker_executable=config.sandbox.docker_executable,
    )

    def _register_shell_tool(built_registry):
        reviewer = None
        review_policy = None
        if config.policy.shell_review == "required":
            # Issue #9: the provider-backed judge is injected by the
            # deployment.  Until one is wired, the gate denies every
            # command instead of silently allowing it.
            from ..tools.shell_review import (
                ReviewPolicy,
                UnavailableShellReviewer,
            )

            reviewer = UnavailableShellReviewer()
            review_policy = ReviewPolicy(
                min_confidence=config.policy.shell_review_min_confidence
            )
        built_registry.register(
            shell_tool_spec(),
            ShellTool(
                shell_executor,
                shell_limits,
                reviewer=reviewer,
                review_policy=review_policy,
            ),
        )

    return (_register_shell_tool,)


def _finish_execution_plane(
    control: ControlPlaneRuntime,
    *,
    registry,
    mcp_sessions: tuple = (),
    mcp_bindings: Mapping[str, tuple] | None = None,
    plan_board=None,
    model_client: object | None,
    api_key: str | None,
    reasoning_sink: Callable[[str], None] | None,
    completion_gate=None,
    read_only: bool = False,
    tool_gate: Callable[[object], None] | None = None,
    mcp_gate: Callable[[McpServerConfig, McpBinding, object], None] | None = None,
    policy_builder: Callable[[Sequence[PolicyRule]], PolicyEngine] | None = None,
    mode_fields: Mapping[str, object] | None = None,
) -> AssembledRuntime:
    """Shared tail: executor + client + loop + worker + AssembledRuntime."""
    config = control.config
    store = control.store
    runtime = control.runtime
    ledger = control.ledger
    approvals = control.approvals
    trace = control.trace
    trace_sink = control.trace_sink
    correlation_id = control.correlation_id
    executor = _bind_ledger_policy(
        config,
        registry,
        ledger,
        approvals,
        trace_sink,
        correlation_id,
        mcp_bindings,
        read_only=read_only,
        tool_gate=tool_gate,
        mcp_gate=mcp_gate,
        policy_builder=policy_builder,
    )
    if model_client is None:
        key = api_key if api_key is not None else resolve_api_key(config.provider)
        client = _build_openai_client(
            config.provider,
            key,
            reasoning_sink=reasoning_sink,
        )
    else:
        if not callable(getattr(model_client, "stream", None)):
            raise RuntimeAssemblyError("invalid_model_client")
        client = model_client
    instructions = model_instructions(config.system_prompt, config.workspace_mode)
    # 所有 Loop 参数只在此处集中一次；build_worker 每 Turn 经工厂新建实例。
    loop_factory = AgentLoopFactory(
        client=client,
        tool_executor=executor,
        completion_gate=(registry if completion_gate is None and not read_only else completion_gate),
        # Audit S6 (DS smoke finding): the task path must keep the D22
        # anti-hallucination gate too - a STOP that claims file changes
        # without successful write tools fails fast here instead of at
        # finalize with a vaguer error.
        claim_gate=True,
        # Audit F12: wire the D23 in-run compaction budgets into the
        # production loop; TurnWorker binds the per-run recorder as the
        # durable compaction sink.
        memory=config.memory,
        limits=AgentLoopLimits(
            max_model_rounds=config.model_rounds,
            max_tool_calls=config.max_tool_calls,
        ),
        stream_limits=StreamLimits(),
        trace_sink=trace_sink,
        correlation_id=correlation_id,
        # WP-D/R2: publish test-result projections at the recording
        # point - after the durable fact, before any later model round.
        # read_only never runs a test profile, so it has no projection.
        result_projection_publisher=(
            None if read_only
            else _make_projection_publisher(
                store, runtime, ledger,
                config.disclosure_mode, config.disclosure_recipient,
            )
        ),
        disclosure_mode=config.disclosure_mode,
        recipient=recipient_from_provider(config.provider),
    )
    loop = build_agent_loop(loop_factory)
    checkpoint_store = control.checkpoint_store
    worker = TurnWorker(
        runtime,
        loop,
        provider=config.provider.provider,
        model=config.provider.model,
        instructions=instructions,
        max_output_tokens=config.provider.max_output_tokens,
        checkpoint_store=checkpoint_store,
        owner_id=config.owner_id,
        lease_seconds=config.lease_seconds,
        disclosure_mode=config.disclosure_mode,
        recipient=recipient_from_provider(config.provider),
    )
    assembled = AssembledRuntime(
        config=config,
        store=store,
        runtime=runtime,
        ledger=ledger,
        approvals=approvals,
        trace=trace,
        trace_sink=trace_sink,
        registry=registry,
        executor=executor,
        client=client,
        worker=worker,
        checkpoint_store=checkpoint_store,
        correlation_id=correlation_id,
        loop=loop,
        loop_factory=loop_factory,
        mcp_sessions=mcp_sessions,
        plan_board=plan_board,
        **(dict(mode_fields or {})),
    )
    from .modes.facade import build_mode_facade

    def _refresh_read_only(updated: object) -> object:
        refresh_read_only_mode(assembled, updated)
        object.__setattr__(control, "read_only_mode", updated)
        return updated

    def _refresh_user_trust(updated: object) -> object:
        refresh_user_trust_mode(assembled, updated)
        return updated

    object.__setattr__(
        assembled,
        "mode_facade",
        build_mode_facade(
            assembled,
            refresh_read_only=_refresh_read_only,
            refresh_user_trust=_refresh_user_trust,
        ),
    )
    control.attach_execution(assembled)
    return assembled


def _assemble_read_only_plane(
    control: ControlPlaneRuntime,
    *,
    model_client: object | None,
    api_key: str | None,
    reasoning_sink: Callable[[str], None] | None,
) -> AssembledRuntime:
    """read_only: one read_file tool, no runner, no MCP, no D4/D5 tools."""
    config = control.config
    mode = control.read_only_mode
    if mode is None:
        mode = _open_read_only_mode(config.repo)
    registry = mode.build_tool_registry(
        disclosure_mode=config.disclosure_mode,
        recipient=recipient_from_provider(config.provider),
    )
    try:
        return _finish_execution_plane(
            control,
            registry=registry,
            mcp_sessions=(),
            mcp_bindings=None,
            plan_board=None,
            model_client=model_client,
            api_key=api_key,
            reasoning_sink=reasoning_sink,
            completion_gate=None,
            read_only=True,
            mode_fields={"read_only_mode": mode},
        )
    except BaseException:
        close = getattr(registry, "close", None)
        if callable(close):
            close()
        raise


def _assemble_sandbox_write_plane(
    control: ControlPlaneRuntime,
    *,
    model_client: object | None,
    api_key: str | None,
    reasoning_sink: Callable[[str], None] | None,
    post_build_registrars,
) -> AssembledRuntime:
    """sandbox_write: private candidate + writable Docker runner + delivery."""
    config = control.config
    store = control.store
    if config.sandbox.runner is not SandboxRunner.DOCKER:
        raise RuntimeAssemblyError("sandbox_write_docker_runner_required")
    if config.sandbox.image_id is None:
        raise RuntimeAssemblyError("docker_image_id_required")
    if config.mcp_servers:
        # sandbox_write never starts, connects or proxies MCP.
        raise RuntimeAssemblyError("sandbox_write_mcp_forbidden")
    if any(item.workspace_manifest for item in config.test_profiles):
        # A manifest profile mounts a read-only manifest copy; the test would
        # not see the candidate edits at all.
        raise RuntimeAssemblyError("sandbox_write_workspace_manifest_unsupported")
    read_mode = _open_read_only_mode(config.repo)
    private_root = Path(control.staging_root) / "sandbox-write" / uuid4().hex
    private_root.mkdir(parents=True, exist_ok=True)
    from .modes import SandboxWriteMode

    mode = None
    registry = None
    try:
        from ..sandbox.workspace_tools import SandboxGitFacade, SandboxWorkspaceTools
        from .modes.facade_delivery import model_delivery_status
        from .modes.sandbox_write import SandboxWriteModeError

        runner = DockerCommandRunner(
            private_root,
            [_docker_profile(item) for item in config.test_profiles],
            store,
            config.sandbox.image_id,
            docker_executable=config.sandbox.docker_executable,
            workspace_writable=True,
        )
        workspace_tools = SandboxWorkspaceTools(runner, private_root)
        try:
            mode = SandboxWriteMode.activate(
                host_root=config.repo,
                private_root=private_root,
                read_scope=read_mode.scope,
                git_run=workspace_tools.run_git,
                mode=config.workspace_mode,
            )
        except SandboxWriteModeError as error:
            raise RuntimeAssemblyError(error.code) from None
        candidate_root = Path(mode.tool_binding().workspace_root)
        # 测试运行器显式经 mode.test_binding() 绑定同一候选根；两处绑定都
        # 由模式模块单点校验，避免只声明不消费。
        test_root = Path(mode.test_binding().workspace_root)
        if candidate_root != test_root or candidate_root != private_root.resolve():
            raise RuntimeAssemblyError("sandbox_write_binding_root_mismatch")
        plan_board = PlanBoard()
        registry = build_verified_coding_tool_registry(
            candidate_root,
            command_runner=runner,
            required_test_profiles=config.required_test_profiles,
            verification_limits=_verification_limits(config),
            git_facade=SandboxGitFacade(workspace_tools, mode.baseline_ref, limits=None),
            workspace_tools=workspace_tools,
            plan_board=plan_board,
            post_build_registrars=(
                *post_build_registrars,
                _retrieval_registrar(control, runner),
            ),
            protected_patterns=tuple(config.policy.protected_paths),
            workspace_scope=workspace_scope(config.workspace_mode),
            delivery_status=lambda: model_delivery_status(control.approvals, mode),
            disclosure_mode=config.disclosure_mode,
            recipient=recipient_from_provider(config.provider),
        )
        return _finish_execution_plane(
            control,
            registry=registry,
            mcp_sessions=(),
            mcp_bindings=None,
            plan_board=plan_board,
            model_client=model_client,
            api_key=api_key,
            reasoning_sink=reasoning_sink,
            mode_fields={
                "sandbox_write_mode": mode,
                "sandbox_private_root": private_root,
            },
        )
    except BaseException:
        if registry is not None:
            close = getattr(registry, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass
        if mode is not None:
            try:
                mode.discard()
            except Exception:
                pass
        shutil.rmtree(str(private_root), ignore_errors=True)
        raise


def _workspace_write_path_gate(session):
    """Keep apply_patch inside the declared write scope of the candidate."""

    def gate(path: str):
        from ..tools.errors import tool_error_result

        try:
            authorized = session.write_scope.contains(path)
        except Exception:
            authorized = False
        if authorized:
            return None
        return tool_error_result("workspace_write_path_not_authorized")

    return gate


#: Metadata-only retrieval tools are assembly infrastructure, not part of the
#: task's declared tool dimension; they never touch project files.
_WORKSPACE_WRITE_ALWAYS_TOOLS = frozenset(
    {
        "recall_history",
        "read_result_projection",
        "search_result_projections",
        # 委派入口与检索元数据同类：只签发受限子 Agent，子权限必须
        # ⊆ 父权限，工具面仍受本任务 grant 约束，不直接改写工作区。
        "dispatch_child_task",
        "capture_workspace_snapshot",
    }
)


def _workspace_write_tool_gate(session):
    """Consume the task grant's tool dimension for every dispatch."""

    def gate(call) -> None:
        from ..errors import AgentError

        if call.name in _WORKSPACE_WRITE_ALWAYS_TOOLS:
            return
        grant = getattr(session, "grant", None)
        if grant is None or not grant.authorizes_tool(call.name):
            raise AgentError("workspace_write_tool_not_authorized")

    return gate


def _assemble_workspace_write_plane(
    control: ControlPlaneRuntime,
    granted_plan: GrantedExecutionPlan,
    *,
    model_client: object | None,
    api_key: str | None,
    reasoning_sink: Callable[[str], None] | None,
    launcher_builder,
    post_build_registrars,
) -> AssembledRuntime:
    """workspace_write: per-task candidate worktree + declared task grant."""
    config = control.config
    store = control.store
    declared = config.workspace_write
    if declared is None:
        raise RuntimeAssemblyError("workspace_write_config_required")
    if config.sandbox.runner is not SandboxRunner.DOCKER:
        # This mode's tests still run in the offline container.
        raise RuntimeAssemblyError("workspace_write_docker_runner_required")
    if config.sandbox.image_id is None:
        raise RuntimeAssemblyError("docker_image_id_required")
    from .modes import workspace_write_delivery
    from .modes.workspace_write import WorkspaceWriteSpec, build_workspace_write_mode
    from .modes.workspace_write_spec import DEFAULT_TASK_ID

    spec = WorkspaceWriteSpec(
        repo_root=config.repo,
        write_paths=declared.write_paths,
        snapshot_paths=declared.snapshot_paths,
        test_environment=declared.test_environment,
        network_allowlist=declared.network_allowlist,
        egress_proxy_available=declared.egress_proxy_available,
        tools=declared.tools,
        remote_operations=declared.remote_operations,
        outbound_data=declared.outbound_data,
        task_id=declared.task_id or DEFAULT_TASK_ID,
    )
    managed_root = declared.managed_root
    if managed_root is None:
        managed_root = Path(control.staging_root) / "workspace-write"
    managed_root.mkdir(parents=True, exist_ok=True)
    session = None
    registry = None
    try:
        session = build_workspace_write_mode(
            spec,
            event_store=store,
            managed_root=managed_root,
            owner_id=config.owner_id,
            git_binary=None,
        )
        agent_id = uuid4()
        run_id = uuid4()
        candidate_root = Path(
            session.prepare_root(agent_id=agent_id, run_id=run_id)
        )
        runner = DockerCommandRunner(
            candidate_root,
            [
                _docker_profile(item, environment=spec.test_environment)
                for item in config.test_profiles
            ],
            store,
            config.sandbox.image_id,
            docker_executable=config.sandbox.docker_executable,
            workspace_writable=True,
        )
        plan_board = PlanBoard()
        registry = build_verified_coding_tool_registry(
            candidate_root,
            command_runner=runner,
            required_test_profiles=config.required_test_profiles,
            verification_limits=_verification_limits(config),
            git_facade=None,
            plan_board=plan_board,
            post_build_registrars=(
                *post_build_registrars,
                _retrieval_registrar(control, runner),
            ),
            protected_patterns=tuple(config.policy.protected_paths),
            write_gate=_workspace_write_path_gate(session),
            workspace_scope=workspace_scope(config.workspace_mode),
            disclosure_mode=config.disclosure_mode,
            recipient=recipient_from_provider(config.provider),
        )
        mcp_sessions, mcp_bindings = _connect_execution_mcp_servers(
            control, granted_plan, launcher_builder=launcher_builder,
        )
        final_registry = (
            registry
            if not mcp_sessions
            else CompositeToolRegistry(
                (registry, *(item[1] for item in mcp_bindings.values()))
            )
        )
        return _finish_execution_plane(
            control,
            registry=final_registry,
            mcp_sessions=mcp_sessions,
            mcp_bindings=mcp_bindings,
            plan_board=plan_board,
            model_client=model_client,
            api_key=api_key,
            reasoning_sink=reasoning_sink,
            tool_gate=_workspace_write_tool_gate(session),
            mcp_gate=_workspace_write_mcp_gate(lambda: session),
            # 生产策略引擎由会话的出口白名单构造；内置/MCP 规则原样传入。
            policy_builder=lambda rules: workspace_write_delivery.egress_policy(
                session, rules
            ),
            mode_fields={
                "workspace_write_session": session,
                "workspace_write_candidate": candidate_root,
                "workspace_write_agent_id": agent_id,
                "workspace_write_run_id": run_id,
                # delegation 的子回合候选入口；worktree 逻辑仍在会话内。
                "child_workspace_provider": (
                    workspace_write_delivery.child_workspace_provider(session)
                ),
            },
        )
    except BaseException:
        if registry is not None:
            close = getattr(registry, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass
        if session is not None:
            try:
                session.close()
            except Exception:
                pass
        raise


def _user_trust_mcp_grants(config: RuntimeConfig) -> tuple:
    from ..workspace.user_trust_session import McpGrant

    grants = []
    for server in config.mcp_servers:
        authorization = server.user_trust_authorizations
        if authorization is None:
            continue
        grants.append(
            McpGrant(
                server.server_id,
                authorization.destinations,
                authorization.operations,
                authorization.data_kinds,
            )
        )
    return tuple(grants)


def _user_trust_assembled_tool_ids(
    mcp_bindings: Mapping[str, tuple],
) -> tuple[str, ...]:
    """用户装配清单：本档内置工具 + 用户配置并已绑定的 MCP 工具身份。

    从配置派生的绑定清单构造，而不是把已构建 registry 的 ``definitions()``
    整体当作装配面；未列入其中的工具在分发前由
    ``user_trust_tools.tool_surface_gate`` 稳定拒绝。
    """
    bound = {
        binding.registry_name
        for _server, _adapter, catalog in mcp_bindings.values()
        for binding in catalog.bindings.values()
    }
    return tuple(sorted(set(_USER_TRUST_BUILTIN_TOOL_IDS) | bound))


def _assemble_user_trust_plane(
    control: ControlPlaneRuntime,
    granted_plan: GrantedExecutionPlan,
    *,
    model_client: object | None,
    api_key: str | None,
    reasoning_sink: Callable[[str], None] | None,
    launcher_builder,
    post_build_registrars,
) -> AssembledRuntime:
    """user_trust: explicit mounts + assembled tool surface + MCP grants."""
    config = control.config
    store = control.store
    from .modes import UserTrustMode, user_trust_tools
    from ..verification.os_file_boundary import UnavailableHostFileBoundary

    channel = user_trust_tools.UserTrustGateChannel()
    state = user_trust_tools.UserTrustRuntimeState(channel)
    runner = _build_command_runner(config, store, user_trust=True)
    plan_board = PlanBoard()
    registry = build_verified_coding_tool_registry(
        config.repo,
        command_runner=runner,
        required_test_profiles=config.required_test_profiles,
        verification_limits=_verification_limits(config),
        git_facade=control.git,
        plan_board=plan_board,
        post_build_registrars=(
            *post_build_registrars,
            _retrieval_registrar(control, runner),
        ),
        protected_patterns=tuple(config.policy.protected_paths),
        read_gate=channel.read_gate,
        list_gate=channel.directory_gate,
        search_gate=channel.directory_gate,
        write_gate=channel.write_gate,
        workspace_scope=workspace_scope(config.workspace_mode),
        # 挂载 gate 只能约束显式路径参数；按仓库根工作的 git_status /
        # git_diff / repo_map 无法被挂载范围约束，user_trust 档一律不装配。
        include_repository_wide_tools=False,
        disclosure_mode=config.disclosure_mode,
        recipient=recipient_from_provider(config.provider),
    )
    mcp_sessions: tuple = ()
    try:
        mcp_sessions, mcp_bindings = _connect_execution_mcp_servers(
            control, granted_plan, launcher_builder=launcher_builder,
        )
        final_registry = (
            registry
            if not mcp_sessions
            else CompositeToolRegistry(
                (registry, *(item[1] for item in mcp_bindings.values()))
            )
        )
        try:
            mode = UserTrustMode.activate(
                mount_declarations=config.user_trust_mounts,
                base=config.repo,
                assembled_tool_ids=_user_trust_assembled_tool_ids(mcp_bindings),
                host_file_boundary=UnavailableHostFileBoundary(),
                mcp_grants=_user_trust_mcp_grants(config),
            )
        except BaseException:
            _close_mcp_sessions([item[1] for item in mcp_sessions])
            raise
        # 内置文件工具共用的 resolver 必须与挂载声明的解析基准同根；两者
        # 都由 config.repo 解析而来，这里核对以防装配参数漂移。
        if Path(mode.base) != Path(config.repo).resolve():
            _close_mcp_sessions([item[1] for item in mcp_sessions])
            raise RuntimeAssemblyError("user_trust_resolver_root_mismatch")
        channel.bind(mode)
        state.mode = mode
        assembled = _finish_execution_plane(
            control,
            registry=final_registry,
            mcp_sessions=mcp_sessions,
            mcp_bindings=mcp_bindings,
            plan_board=plan_board,
            model_client=model_client,
            api_key=api_key,
            reasoning_sink=reasoning_sink,
            tool_gate=user_trust_tools.tool_surface_gate(state),
            mcp_gate=user_trust_tools.mcp_call_gate(state),
            mode_fields={
                "user_trust_mode": mode,
                "user_trust_gate": channel,
            },
        )
        state.bind_assembled(
            assembled, lambda: assembled.user_trust_mode,
        )
        return assembled
    except BaseException:
        close = getattr(registry, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass
        _close_mcp_sessions([item[1] for item in mcp_sessions])
        raise


def _finish_delegation(assembled: AssembledRuntime, control: ControlPlaneRuntime, holder) -> AssembledRuntime:
    """装配尾部：构造唯一委派运行时并回填 holder / AssembledRuntime。

    handler 在 registry seal 前已注册，读取的正是这个 holder；装配完成后
    才把线程级运行时放进去。``child_workspace_provider`` 允许后续注入，
    因此传给执行器的是读取当前字段的 getter，而不是快照。
    """
    from .delegation_wiring import build_delegation

    def _child_workspace(**kwargs):
        provider = assembled.child_workspace_provider
        return True if provider is None else provider(**kwargs)

    delegation = build_delegation(
        control.agent_control,
        assembled.runtime,
        client=assembled.client,
        provider=assembled.config.provider.provider,
        model=assembled.config.provider.model,
        max_in_flight=assembled.config.max_in_flight_turns,
        build_worker=assembled.build_worker,
        child_workspace=_child_workspace,
        snapshot_root=Path(control.config.db).parent / "workspace-snapshots",
        disclosure_mode=assembled.config.disclosure_mode,
        recipient=assembled.config.disclosure_recipient,
    )
    delegation.attach(assembled)
    holder.attach(delegation)
    object.__setattr__(assembled, "delegation", delegation)
    # Assembly-level, command-independent continuation for a parked parent;
    # a fresh process can finish a recovered parent as soon as it is wired.
    delegation.register_parent_executor(assembled.resume_parent_turn)
    return assembled


def assemble_execution_plane(
    control: ControlPlaneRuntime,
    granted_plan: GrantedExecutionPlan,
    *,
    model_client: object | None = None,
    api_key: str | None = None,
    reasoning_sink: Callable[[str], None] | None = None,
    launcher_builder=None,
    post_build_registrars: Callable | tuple = (),
) -> AssembledRuntime:
    """Build the lazy execution plane: verified registry + MCP + client."""
    if not isinstance(control, ControlPlaneRuntime):
        raise TypeError("control must be ControlPlaneRuntime")
    if not isinstance(granted_plan, GrantedExecutionPlan):
        raise TypeError("granted_plan must be GrantedExecutionPlan")
    config = control.config
    store = control.store
    runtime = control.runtime
    ledger = control.ledger
    approvals = control.approvals
    trace = control.trace
    trace_sink = control.trace_sink
    correlation_id = control.correlation_id
    # 四个 task 档位统一接委派；read_only 是问题型只读面，不接委派。
    from .delegation_wiring import DelegationHolder, delegation_registrar

    delegation_holder = DelegationHolder()
    base_registrars = (
        tuple(post_build_registrars)
        if isinstance(post_build_registrars, (tuple, list))
        else (post_build_registrars,)
    )
    registrars = (*base_registrars, delegation_registrar(delegation_holder))
    try:
        mode = config.workspace_mode
        if mode is WorkspaceMode.READ_ONLY:
            return _assemble_read_only_plane(
                control,
                model_client=model_client,
                api_key=api_key,
                reasoning_sink=reasoning_sink,
            )
        if mode is WorkspaceMode.SANDBOX_WRITE:
            return _finish_delegation(
                _assemble_sandbox_write_plane(
                    control,
                    model_client=model_client,
                    api_key=api_key,
                    reasoning_sink=reasoning_sink,
                    post_build_registrars=registrars,
                ),
                control,
                delegation_holder,
            )
        if mode is WorkspaceMode.WORKSPACE_WRITE:
            return _finish_delegation(
                _assemble_workspace_write_plane(
                    control,
                    granted_plan,
                    model_client=model_client,
                    api_key=api_key,
                    reasoning_sink=reasoning_sink,
                    launcher_builder=launcher_builder,
                    post_build_registrars=registrars,
                ),
                control,
                delegation_holder,
            )
        if mode is WorkspaceMode.USER_TRUST:
            return _finish_delegation(
                _assemble_user_trust_plane(
                    control,
                    granted_plan,
                    model_client=model_client,
                    api_key=api_key,
                    reasoning_sink=reasoning_sink,
                    launcher_builder=launcher_builder,
                    post_build_registrars=registrars,
                ),
                control,
                delegation_holder,
            )
        # Baseline (no workspace mode configured): byte-for-byte the old path.
        runner = _build_command_runner(config, store)
        plan_board = PlanBoard()
        dependency_scope = _dependency_scope(config)
        register_retrieval = _retrieval_registrar(
            control, runner, dependency_scope=dependency_scope,
        )
        shell_registrar = _shell_registrar(config)
        builtin_registry = build_verified_coding_tool_registry(
            config.repo,
            command_runner=runner,
            required_test_profiles=config.required_test_profiles,
            verification_limits=_verification_limits(config),
            git_facade=control.git,
            plan_board=plan_board,
            post_build_registrars=(
                *registrars,
                register_retrieval,
                *shell_registrar,
            ),
            # Policy gate: configured protected patterns (e.g. "tests/")
            # are refused at the patch-tool boundary.
            protected_patterns=config.policy.verification_protected_paths,
            dependency_scope=dependency_scope,
            disclosure_mode=config.disclosure_mode,
            recipient=recipient_from_provider(config.provider),
        )
        mcp_sessions, mcp_bindings = _connect_execution_mcp_servers(
            control, granted_plan, launcher_builder=launcher_builder,
        )
        registry = (
            builtin_registry
            if not mcp_sessions
            else CompositeToolRegistry(
                (
                    builtin_registry,
                    *(item[1] for item in mcp_bindings.values()),
                )
            )
        )
        return _finish_delegation(
            _finish_execution_plane(
                control,
                registry=registry,
                mcp_sessions=mcp_sessions,
                mcp_bindings=mcp_bindings,
                plan_board=plan_board,
                model_client=model_client,
                api_key=api_key,
                reasoning_sink=reasoning_sink,
            ),
            control,
            delegation_holder,
        )
    except (RuntimeConfigError, RuntimeAssemblyError):
        raise
    except CommandRunnerError as exc:
        raise RuntimeAssemblyError(getattr(exc, "code", "command_runner_failed")) from None
    except SandboxError as exc:
        raise RuntimeAssemblyError(getattr(exc, "code", "sandbox_failed")) from None
    except GitFacadeError as exc:
        raise RuntimeAssemblyError(getattr(exc, "code", "git_facade_failed")) from None
    except Exception:
        # 模式层错误在各自开启站点已显式包装为 RuntimeAssemblyError(code)；
        # 兜底不得按 code 形状透传，否则传输层等任意 code-bearing 错误
        # （如 mcp_process_start_failed）会顶替装配契约码
        # runtime_assembly_failed（test_unified_runtime 钉住的语义）。
        raise RuntimeAssemblyError("runtime_assembly_failed") from None



def refresh_read_only_mode(
    assembled: AssembledRuntime,
    mode: object,
) -> AssembledRuntime:
    """Replace the session read_only mode and rebuild its registry/loop.

    Approval of an expansion returns a new :class:`ReadOnlyMode`; the tool
    gate and Git summary are bound to the scope captured at construction, so
    the old registry/executor/loop must be replaced (and the old resolver
    closed).  The control-plane session copy is updated by the caller.
    """
    if not isinstance(assembled, AssembledRuntime):
        raise TypeError("assembled must be AssembledRuntime")
    build = getattr(mode, "build_tool_registry", None)
    if not callable(build):
        raise RuntimeAssemblyError("invalid_read_only_mode")
    old_registry = assembled.registry
    config = assembled.config
    registry = build(
        disclosure_mode=config.disclosure_mode,
        recipient=recipient_from_provider(config.provider),
    )
    try:
        executor = _bind_ledger_policy(
            assembled.config,
            registry,
            assembled.ledger,
            assembled.approvals,
            assembled.trace_sink,
            assembled.correlation_id,
            None,
            read_only=True,
        )
        loop_factory = AgentLoopFactory(
            client=assembled.client,
            tool_executor=executor,
            completion_gate=None,
            claim_gate=True,
            memory=config.memory,
            limits=AgentLoopLimits(
                max_model_rounds=config.model_rounds,
                max_tool_calls=config.max_tool_calls,
            ),
            stream_limits=StreamLimits(),
            trace_sink=assembled.trace_sink,
            correlation_id=assembled.correlation_id,
            result_projection_publisher=None,
            disclosure_mode=config.disclosure_mode,
            recipient=recipient_from_provider(config.provider),
        )
        loop = build_agent_loop(loop_factory)
        worker = TurnWorker(
            assembled.runtime,
            loop,
            provider=config.provider.provider,
            model=config.provider.model,
            instructions=model_instructions(config.system_prompt, config.workspace_mode),
            max_output_tokens=config.provider.max_output_tokens,
            checkpoint_store=assembled.checkpoint_store,
            owner_id=config.owner_id,
            lease_seconds=config.lease_seconds,
            disclosure_mode=config.disclosure_mode,
            recipient=recipient_from_provider(config.provider),
        )
    except BaseException:
        close = getattr(registry, "close", None)
        if callable(close):
            close()
        raise
    object.__setattr__(assembled, "registry", registry)
    object.__setattr__(assembled, "executor", executor)
    object.__setattr__(assembled, "loop", loop)
    object.__setattr__(assembled, "loop_factory", loop_factory)
    object.__setattr__(assembled, "worker", worker)
    object.__setattr__(assembled, "read_only_mode", mode)
    close = getattr(old_registry, "close", None)
    if callable(close):
        try:
            close()
        except Exception as exc:
            _logger.warning("old read_only registry close failed: %r", exc)
    return assembled


def refresh_user_trust_mode(
    assembled: AssembledRuntime,
    mode: object,
) -> AssembledRuntime:
    """Replace the session user_trust mode and rebind every mount gate.

    The gate functions must consult the *current* mode on each call; the
    channel therefore owns the binding and the old mode is never reused.
    """
    if not isinstance(assembled, AssembledRuntime):
        raise TypeError("assembled must be AssembledRuntime")
    channel = assembled.user_trust_gate
    bind = getattr(channel, "bind", None)
    if not callable(bind):
        raise RuntimeAssemblyError("invalid_user_trust_mode")
    bind(mode)
    object.__setattr__(assembled, "user_trust_mode", mode)
    return assembled


def assemble_runtime(
    config: RuntimeConfig,
    *,
    model_client: object | None = None,
    api_key: str | None = None,
    reasoning_sink: Callable[[str], None] | None = None,
    config_base_dir: Path | None = None,
) -> AssembledRuntime:
    """Eager composition for deterministic tests and legacy callers."""
    control = assemble_control_plane(
        config, config_base_dir=config_base_dir,
    )
    plan = preflight_execution_activation(
        control, command_context="eager",
    )
    if isinstance(plan, ActivationPending):
        raise RuntimeAssemblyError("mcp_process_activation_pending")
    return assemble_execution_plane(
        control,
        plan,
        model_client=model_client,
        api_key=api_key,
        reasoning_sink=reasoning_sink,
    )


def _build_command_runner(
    config: RuntimeConfig, store: SqliteEventStore, *, user_trust: bool = False,
):
    profiles = config.test_profiles
    if config.sandbox.runner is SandboxRunner.DOCKER:
        if config.sandbox.image_id is None:
            raise RuntimeAssemblyError("docker_image_id_required")
        return DockerCommandRunner(
            config.repo,
            [_docker_profile(item) for item in profiles],
            store,
            config.sandbox.image_id,
            docker_executable=config.sandbox.docker_executable,
        )
    trust = {
        RepositoryTrustMode.UNTRUSTED: RepositoryTrust.UNTRUSTED,
        RepositoryTrustMode.BUILTIN_FIXTURE: RepositoryTrust.BUILTIN_FIXTURE,
        RepositoryTrustMode.USER_CONFIRMED: RepositoryTrust.USER_CONFIRMED,
    }[config.sandbox.host_trust]
    runner = TrustedCommandRunner(
        config.repo,
        [_host_profile(item) for item in profiles],
        trust=trust,
    )
    if not user_trust:
        return runner
    # user_trust: the host runner only runs behind an honest OS-level file
    # boundary probe.  No AppContainer/restricted-token implementation exists
    # yet, so the injected probe is the fail-closed one.  The wrapper is added
    # here (before release_contract/build_registry) so every run_test_profile
    # and every isinstance(CommandRunner) sees the guarded runner; the mode's
    # own guard_host_runner is deliberately not applied a second time.
    from ..verification.os_file_boundary import (
        HostBoundaryGuardedRunner,
        UnavailableHostFileBoundary,
    )

    return HostBoundaryGuardedRunner(runner, UnavailableHostFileBoundary())



def _docker_profile(
    item: TestProfileConfig,
    *,
    environment: tuple[tuple[str, str], ...] | None = None,
) -> SandboxCommandProfile:
    return SandboxCommandProfile(
        item.profile_id,
        item.argv,
        timeout_seconds=item.timeout_seconds,
        max_stdout_bytes=item.max_stdout_bytes,
        max_stderr_bytes=item.max_stderr_bytes,
        environment=item.environment if environment is None else environment,
        release_fields=item.release_fields,
        sensitive=item.sensitive,
        workspace_manifest=item.workspace_manifest,
        profile_version=item.profile_version,
        audience_policy_ref=item.audience_policy_ref,
        input_policy_ref=item.input_policy_ref,
        candidate_admission_ref=item.candidate_admission_ref,
        environment_ref=item.environment_ref,
        release_mode=item.release_mode,
        producer_rules=item.producer_rules,
        scratch_policy_ref=item.scratch_policy_ref,
        budget_policy_ref=item.budget_policy_ref,
    )


def _host_profile(item: TestProfileConfig) -> CommandProfile:
    argv = list(item.argv)
    if not Path(argv[0]).is_absolute():
        resolved = shutil.which(argv[0])
        if resolved is None:
            raise RuntimeAssemblyError("command_executable_not_found")
        argv[0] = resolved
    return CommandProfile(
        item.profile_id,
        tuple(argv),
        timeout_seconds=item.timeout_seconds,
        max_stdout_bytes=item.max_stdout_bytes,
        max_stderr_bytes=item.max_stderr_bytes,
        environment=item.environment,
        release_fields=item.release_fields,
        sensitive=item.sensitive,
        workspace_manifest=item.workspace_manifest,
        profile_version=item.profile_version,
        audience_policy_ref=item.audience_policy_ref,
        input_policy_ref=item.input_policy_ref,
        candidate_admission_ref=item.candidate_admission_ref,
        environment_ref=item.environment_ref,
        release_mode=item.release_mode,
        producer_rules=item.producer_rules,
        scratch_policy_ref=item.scratch_policy_ref,
        budget_policy_ref=item.budget_policy_ref,
    )


def _connect_mcp_servers(
    config: RuntimeConfig,
    trace_sink: TraceSink,
    correlation_id: object,
):
    # Legacy eager connect path (I6 §8.9); only profile-None servers reach it.
    sessions: list[tuple[McpServerConfig, object, McpCatalog]] = []
    bindings: dict[str, tuple[McpServerConfig, object, McpCatalog]] = {}
    opened: list[object] = []
    try:
        for server_config in config.mcp_servers:
            transport, session, catalog, adapter = _connect_legacy_server(
                server_config, trace_sink, correlation_id,
            )
            opened.append(session)
            sessions.append((server_config, session, catalog))
            bindings[server_config.server_id] = (
                server_config,
                adapter,
                catalog,
            )
        return tuple(sessions), bindings
    except BaseException:
        _close_mcp_sessions(opened)
        raise


def _connect_legacy_server(
    server_config: McpServerConfig,
    trace_sink: TraceSink,
    correlation_id: object,
):
    # Connect one pre-I6 (fixture stdio) server exactly as before.
    transport = StdioTransport(
        server_config.command,
        env=dict(server_config.environment),
        cwd=(
            None
            if server_config.cwd is None
            else str(server_config.cwd)
        ),
        process_start_timeout_seconds=(
            server_config.process_start_timeout_seconds
        ),
        shutdown_timeout_seconds=server_config.shutdown_timeout_seconds,
        max_inbound_messages=server_config.max_inbound_messages,
        max_stderr_bytes=server_config.max_stderr_bytes,
    )
    session = McpSession(
        server_config.server_id,
        transport,
        initialize_timeout_seconds=server_config.initialize_timeout_seconds,
        tools_list_timeout_seconds=server_config.tools_list_timeout_seconds,
        tool_call_timeout_seconds=server_config.tool_call_timeout_seconds,
        io_poll_timeout_seconds=server_config.io_poll_timeout_seconds,
        shutdown_timeout_seconds=server_config.shutdown_timeout_seconds,
        max_pending_requests=server_config.max_pending_requests,
        max_tools=server_config.max_tools,
        max_list_pages=server_config.max_list_pages,
        max_cursor_bytes=server_config.max_cursor_bytes,
        max_notifications_per_window=server_config.max_notifications_per_window,
        max_result_chars=server_config.max_result_bytes,
        trace_sink=trace_sink,
        correlation_id=correlation_id,
        tool_allowlist=(
            frozenset(server_config.tool_allowlist)
            if server_config.tool_allowlist is not None
            else None
        ),
    )
    catalog = session.connect()
    adapter = build_mcp_registry(session, catalog)
    return transport, session, catalog, adapter


def _connect_execution_mcp_servers(
    control: ControlPlaneRuntime,
    granted_plan: GrantedExecutionPlan,
    *,
    launcher_builder=None,
):
    # Execution-plane MCP connect in config order (legacy + activated).
    config = control.config
    sessions: list[tuple[McpServerConfig, object, McpCatalog]] = []
    bindings: dict[str, tuple[McpServerConfig, object, McpCatalog]] = {}
    opened: list[object] = []
    try:
        for server_config in config.mcp_servers:
            if server_config.execution_profile is None:
                transport, session, catalog, adapter = _connect_legacy_server(
                    server_config, control.trace_sink, control.correlation_id,
                )
            else:
                transport, session, catalog, adapter = _connect_activated_server(
                    control,
                    granted_plan,
                    server_config,
                    launcher_builder=launcher_builder,
                )
            opened.append(session)
            sessions.append((server_config, session, catalog))
            bindings[server_config.server_id] = (
                server_config,
                adapter,
                catalog,
            )
        return tuple(sessions), bindings
    except BaseException:
        _close_mcp_sessions(opened)
        raise


def _connect_activated_server(
    control: ControlPlaneRuntime,
    granted_plan: GrantedExecutionPlan,
    server_config: McpServerConfig,
    *,
    launcher_builder=None,
):
    # grant -> intend -> claim -> ticket -> launcher -> transport (I6 §8.5).
    plan = granted_plan.activated_plans.get(server_config.server_id)
    view = granted_plan.activated_views.get(server_config.server_id)
    if plan is None or view is None:
        raise RuntimeAssemblyError("mcp_grant_missing")
    activation = control.activation
    if view.status != ActivationService.STATUS_GRANTED:
        raise RuntimeAssemblyError("mcp_no_effective_grant")
    intent = activation.intend(view)
    ticket = activation.claim(
        intent, view, principal_id="root",
    )
    # Keep one allocation-store facade for the launcher and the transport
    # lifecycle reporter.  A normal endpoint close must release the matching
    # sandbox allocation; otherwise the MCP ledger says ``stopped`` while
    # the sandbox ledger remains an orphaned ``STARTED`` allocation.
    from ..sandbox.runtime import SandboxAllocationStore

    sandbox_store = SandboxAllocationStore(control.store)
    launcher = (
        launcher_builder(activation, server_config, plan)
        if launcher_builder is not None
        else _default_launcher(
            control, server_config, plan, sandbox_store=sandbox_store,
        )
    )

    def factory():
        try:
            return launcher.launch(ticket)
        except McpActivationError as exc:
            raise TransportError(exc.code) from None

    def reporter(state: str) -> None:
        _allocation_reporter(
            activation, ticket, state, sandbox_store=sandbox_store,
        )

    transport = StdioTransport(
        (),
        env={},
        cwd=None,
        process_factory=factory,
        allocation_state_reporter=reporter,
        process_start_timeout_seconds=(
            server_config.process_start_timeout_seconds
        ),
        shutdown_timeout_seconds=server_config.shutdown_timeout_seconds,
        max_inbound_messages=server_config.max_inbound_messages,
        max_stderr_bytes=server_config.max_stderr_bytes,
    )
    session = McpSession(
        server_config.server_id,
        transport,
        initialize_timeout_seconds=server_config.initialize_timeout_seconds,
        tools_list_timeout_seconds=server_config.tools_list_timeout_seconds,
        tool_call_timeout_seconds=server_config.tool_call_timeout_seconds,
        io_poll_timeout_seconds=server_config.io_poll_timeout_seconds,
        shutdown_timeout_seconds=server_config.shutdown_timeout_seconds,
        max_pending_requests=server_config.max_pending_requests,
        max_tools=server_config.max_tools,
        max_list_pages=server_config.max_list_pages,
        max_cursor_bytes=server_config.max_cursor_bytes,
        max_notifications_per_window=server_config.max_notifications_per_window,
        max_result_chars=server_config.max_result_bytes,
        trace_sink=control.trace_sink,
        correlation_id=control.correlation_id,
        launch_identity=plan.identity,
    )
    try:
        catalog = session.connect()
        activation.record_ready(ticket)
    except BaseException:
        try:
            activation.record_outcome_unknown(
                ticket, reason="connect_failed",
            )
        except Exception:
            pass
        raise
    adapter = build_mcp_registry(session, catalog)
    return transport, session, catalog, adapter


def _allocation_reporter(
    activation: ActivationService,
    ticket: AuthorizedLaunchTicket,
    state: str,
    *,
    sandbox_store=None,
) -> None:
    # Map transport lifecycle states onto allocation events (§8.5).
    try:
        if state == "started":
            activation.record_started(ticket)
        elif state == "failed_before_start":
            activation.record_failed_before_start(
                ticket, reason="launcher_failed",
            )
        elif state == "stopped":
            # Stopped is the only close outcome that proves cleanup.  Mirror
            # that proof into the sandbox ledger with exact-version appends;
            # an uncertain close deliberately leaves the allocation open for
            # DualLedgerReconciler instead of being cosmetically released.
            release_failed = False
            if sandbox_store is not None:
                allocation = sandbox_store.load(ticket.allocation_id)
                if allocation is not None:
                    state_value = getattr(allocation.state, "value", None)
                    if state_value in {"intended", "bound", "started"}:
                        try:
                            sandbox_store.finish(
                                allocation.allocation_id,
                                outcome="stopped",
                                exit_code=None,
                                oom_killed=None,
                            )
                            sandbox_store.release(
                                allocation.allocation_id,
                                reason="transport_stopped",
                            )
                        except Exception:
                            release_failed = True
            if release_failed:
                activation.record_outcome_unknown(
                    ticket, reason="sandbox_release_failed",
                )
            else:
                activation.record_stopped(ticket)
        elif state == "outcome_unknown":
            activation.record_outcome_unknown(
                ticket, reason="cleanup_uncertain",
            )
    except Exception:
        pass


def _default_launcher(
    control: ControlPlaneRuntime,
    server_config: McpServerConfig,
    plan: StagedLaunchPlan,
    *,
    sandbox_store=None,
) -> McpProcessLauncher:
    if server_config.execution_profile is McpExecutionProfile.SANDBOXED:
        from ..sandbox.runtime import SandboxAllocationStore
        from .mcp_sandbox_labels import MCP_SANDBOX_LABELS

        if sandbox_store is None:
            sandbox_store = SandboxAllocationStore(control.store)

        return SandboxedLauncher(
            control.activation,
            plan,
            sandbox_store=sandbox_store,
            docker_executable=control.config.sandbox.docker_executable,
            container_labels=MCP_SANDBOX_LABELS,
            process_start_timeout_seconds=(
                server_config.process_start_timeout_seconds
            ),
        )
    return HostTrustedLauncher(
        control.activation,
        plan,
        staging_root=control.staging_root,
    )


def _mcp_policy_side_effect(config: McpServerConfig) -> SideEffectClass:
    return {
        "read_only": SideEffectClass.READ_ONLY,
        "idempotent_write": SideEffectClass.IDEMPOTENT_WRITE,
        "non_idempotent_write": SideEffectClass.NON_IDEMPOTENT_WRITE,
    }[config.side_effect_class]


def _mcp_recovery_profile(config: McpServerConfig):
    from ..ledger.protocol import (
        RecoveryMode,
        SideEffectClass as LedgerSideEffectClass,
        ToolRecoveryProfile,
    )

    side_effect = {
        "read_only": LedgerSideEffectClass.READ_ONLY,
        "idempotent_write": LedgerSideEffectClass.IDEMPOTENT_WRITE,
        "non_idempotent_write": LedgerSideEffectClass.NON_IDEMPOTENT_WRITE,
    }[config.side_effect_class]
    recovery_mode = {
        "retry": RecoveryMode.RETRY,
        "authoritative_query": RecoveryMode.AUTHORITATIVE_QUERY,
        "manual": RecoveryMode.MANUAL,
    }[config.recovery_mode]
    return ToolRecoveryProfile(side_effect, recovery_mode)


def _bind_ledger_policy(
    config: RuntimeConfig,
    registry,
    ledger: ToolLedgerStore,
    approvals: ApprovalService,
    trace_sink: TraceSink,
    correlation_id: object,
    mcp_bindings: Mapping[str, tuple[McpServerConfig, object, McpCatalog]] | None = None,
    *,
    read_only: bool = False,
    tool_gate: Callable[[object], None] | None = None,
    mcp_gate: Callable[[McpServerConfig, McpBinding, object], None] | None = None,
    policy_builder: Callable[[Sequence[PolicyRule]], PolicyEngine] | None = None,
) -> LedgerExecutor:
    definitions = registry.definitions()
    names = tuple(item.name for item in definitions)
    principal = Principal("root", config.policy.principal_scopes)
    mcp_by_tool: dict[str, tuple[McpServerConfig, object, McpBinding]] = {}
    mcp_rules: list[PolicyRule] = []
    for server_id, (server_config, _adapter, catalog) in (mcp_bindings or {}).items():
        tool_names = tuple(
            sorted(binding.registry_name for binding in catalog.bindings.values())
        )
        for binding in catalog.bindings.values():
            mcp_by_tool[binding.registry_name] = (
                server_config,
                _adapter,
                binding,
            )
        mcp_rules.append(
            PolicyRule(
                f"mcp-{server_id}-allow-or-ask",
                server_config.decision,
                action_kinds=(ActionKind.MCP_TOOL,),
                tool_names=tool_names,
                principal_ids=("root",),
                required_scopes=("mcp.use",),
            )
        )
    if read_only:
        # read_only 只运行内置 read_file：工具名严格来自实际注册表（未注册的
        # git_diff/update_plan/finalize_task 不进入规则），且不要求
        # workspace.write / sandbox.test scope。读决策保持配置的 read 决策。
        rules: tuple[PolicyRule, ...] = (
            PolicyRule(
                "builtin-read-allow-or-ask",
                config.policy.read_decision,
                action_kinds=(ActionKind.BUILTIN_TOOL,),
                tool_names=names,
                principal_ids=("root",),
                side_effect_classes=(SideEffectClass.READ_ONLY,),
            ),
        )
    else:
        rules = (
            PolicyRule(
                "builtin-read-allow-or-ask",
                config.policy.read_decision,
                action_kinds=(ActionKind.BUILTIN_TOOL,),
                tool_names=READ_TOOL_NAMES,
                principal_ids=("root",),
                required_scopes=("workspace.read",),
                side_effect_classes=(SideEffectClass.READ_ONLY,),
            ),
            PolicyRule(
                "builtin-patch-allow-or-ask",
                config.policy.patch_decision,
                action_kinds=(ActionKind.BUILTIN_TOOL,),
                tool_names=WRITE_TOOL_NAMES,
                principal_ids=("root",),
                required_scopes=("workspace.write",),
                side_effect_classes=(SideEffectClass.IDEMPOTENT_WRITE,),
            ),
            PolicyRule(
                "builtin-test-allow-or-ask",
                config.policy.test_decision,
                action_kinds=(ActionKind.BUILTIN_TOOL,),
                tool_names=TEST_TOOL_NAMES,
                principal_ids=("root",),
                required_scopes=("sandbox.test",),
                side_effect_classes=(SideEffectClass.READ_ONLY,),
            ),
            PolicyRule(
                "builtin-shell-allow-or-ask",
                config.policy.shell_decision,
                action_kinds=(ActionKind.BUILTIN_TOOL,),
                tool_names=SHELL_TOOL_NAMES,
                principal_ids=("root",),
                required_scopes=("workspace.write",),
                # Shell side effects are not enumerable: the ledger profile is
                # NON_IDEMPOTENT/MANUAL and blind retry is forbidden.
                side_effect_classes=(SideEffectClass.NON_IDEMPOTENT_WRITE,),
            ),
            *mcp_rules,
        )
    # 档位可注入策略构造（workspace_write 由会话的出口白名单构造引擎）；
    # 规则列表只组装一次并原样传入，不在模式层复制规则。
    engine = (
        policy_builder(rules)
        if policy_builder is not None
        else PolicyEngine(
            config.policy.policy_version,
            rules,
            network_enabled=False,
            proxy_required=True,
        )
    )

    def resolve_tool(
        call,
        context: ToolExecutionContext,
        profile,
        previous: ResolvedAction | None,
    ) -> ResolvedAction:
        del context, profile, previous
        if tool_gate is not None:
            # Task-level tool dimension (workspace_write) applies to every
            # dispatch, including MCP tools; the per-server MCP gate below
            # still checks the remote dimensions.
            tool_gate(call)
        mcp_entry = mcp_by_tool.get(call.name)
        if mcp_entry is not None:
            server_config, _adapter, binding = mcp_entry
            if mcp_gate is not None:
                # Fail-closed mode-specific authorization (user_trust /
                # workspace_write) before the existing policy/ledger chain.
                mcp_gate(server_config, binding, call)
            return ResolvedAction(
                kind=ActionKind.MCP_TOOL,
                tool_name=call.name,
                canonical_arguments_json=canonical_arguments(call.arguments_json),
                principal=principal,
                side_effect_class=_mcp_policy_side_effect(server_config),
                sandbox_profile_id=f"mcp-{server_config.server_id}",
                policy_version=engine.policy_version,
                mcp_server_id=server_config.server_id,
                mcp_session_generation=binding.session_generation,
                mcp_schema_hash=binding.schema_hash,
            )
        if not read_only and call.name == "apply_patch":
            side_effect = SideEffectClass.IDEMPOTENT_WRITE
            sandbox_profile_id = "builtin-patch"
        elif not read_only and call.name in TEST_TOOL_NAMES:
            side_effect = SideEffectClass.READ_ONLY
            sandbox_profile_id = "sandbox-test"
        elif call.name in SHELL_TOOL_NAMES:
            # Issue #8: not idempotent, never blindly retried.
            side_effect = SideEffectClass.NON_IDEMPOTENT_WRITE
            sandbox_profile_id = "builtin-shell"
        else:
            side_effect = SideEffectClass.READ_ONLY
            sandbox_profile_id = "builtin-read"
        return ResolvedAction(
            kind=ActionKind.BUILTIN_TOOL,
            tool_name=call.name,
            canonical_arguments_json=canonical_arguments(call.arguments_json),
            principal=principal,
            side_effect_class=side_effect,
            sandbox_profile_id=sandbox_profile_id,
            policy_version=engine.policy_version,
        )

    profiles: dict[str, object] = {}
    for name in names:
        if read_only:
            # read_only 没有测试证据门：所有已注册（仅 read_file）工具都是
            # 只读恢复语义，不需要 workspace.write / sandbox.test profile。
            profiles[name] = READ_ONLY_PROFILE
        elif name == "apply_patch":
            profiles[name] = IDEMPOTENT_WRITE_PROFILE
        elif name in SHELL_TOOL_NAMES:
            # NON_IDEMPOTENT_WRITE + MANUAL: a crashed shell call is never
            # re-executed automatically.
            profiles[name] = MANUAL_WRITE_PROFILE
        elif name in mcp_by_tool:
            profiles[name] = _mcp_recovery_profile(mcp_by_tool[name][0])
        else:
            profiles[name] = READ_ONLY_PROFILE
    # RT/J J2 / PSEC semantics-C: activate the canary gate only when the
    # config declares a canary key env var (resolve fails closed on a
    # configured-but-missing variable).  None keeps the executor's J2 checks
    # skipped — the pre-activation behavior, unchanged for existing configs.
    canary_key = resolve_canary_key(config)
    security_gate = (
        SecurityGate(ledger.event_store, canary_key)
        if canary_key is not None
        else None
    )
    return LedgerExecutor(
        registry,
        ledger,
        profiles,
        policy_engine=engine,
        approval_service=approvals,
        action_resolvers={name: resolve_tool for name in names},
        trace_sink=trace_sink,
        correlation_id=correlation_id,
        security_gate=security_gate,
    )


def _build_openai_client(
    provider: ProviderConfig,
    api_key: str | None,
    *,
    reasoning_sink: Callable[[str], None] | None = None,
):
    return OpenAICompatibleChatClient(
        provider.base_url,
        api_key,
        provider=provider.provider,
        timeout_seconds=provider.timeout_seconds,
        max_stream_seconds=provider.max_stream_seconds,
        max_request_bytes=provider.max_request_bytes,
        max_response_bytes=provider.max_response_bytes,
        max_sse_event_bytes=provider.max_sse_event_bytes,
        provider_options=dict(provider.provider_options),
        reasoning_effort=provider.reasoning_effort,
        reasoning_sink=reasoning_sink,
    )
