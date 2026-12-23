"""D4 ``apply_patch`` ToolSpec、handler 与 D3+D4 组合 Registry。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from ..execution.loop import ToolExecutionContext, ToolExecutionResult
from .protocol import PatchError, PatchLimits, parse_patch_document
from .transaction import (
    AtomicPatchWorkspace,
    FaultInjector,
    PatchTransactionResult,
)
from ..tools.repository import (
    RepositoryToolLimits,
    RepositoryToolRegistry,
    register_repository_tools,
)
from ..tools.errors import (
    ToolConfigurationError,
    ToolRegistryError,
    tool_error_result,
)
from ..tools.schema import ToolSpec
from ..tools.workspace import WorkspacePathResolver


PatchObserver = Callable[
    [ToolExecutionContext, PatchTransactionResult],
    None,
]
PathGate = Callable[[str], ToolExecutionResult | None]


@dataclass(frozen=True, slots=True)
class ApplyPatchArguments:
    patch_json: str


def apply_patch_tool_spec(limits: PatchLimits | None = None) -> ToolSpec[ApplyPatchArguments]:
    """外层 schema 保持 D3 子集；嵌套 Patch 文档由版本化 parser 严格校验。"""
    limits = limits or PatchLimits()
    if not isinstance(limits, PatchLimits):
        raise TypeError("limits must be PatchLimits")
    return ToolSpec(
        "apply_patch",
        (
            "Atomically add, update, or delete UTF-8 workspace files with one "
            "transactional patch document (format on the patch_json parameter; "
            "failures return an error code plus a detail hint)."
        ),
        ApplyPatchArguments,
        {
            "type": "object",
            "properties": {
                "patch_json": {
                    "type": "string",
                    "description": (
                        'Strict JSON: {"schema_version": 1, "changes": [change]}. '
                        "Each change is exactly one of:\n"
                        'ADD, all 5 fields: {"operation": "add", "path": '
                        '"dir/file.py", "content": "line1\\nline2\\n", '
                        '"newline": "lf", "utf8_bom": false} (content uses \\n; '
                        'a trailing \\n means final newline).\n'
                        'UPDATE, all 4 fields: {"operation": "update", "path": '
                        '"dir/file.py", "base_sha256": "<64-hex sha256 returned '
                        'by read_file>", "hunks": [{"old_start": 3, "old_lines": '
                        '["exact existing line"], "new_lines": ["replacement '
                        'line"]}]} - old_lines must repeat the file\'s existing '
                        "lines character-for-character starting at 1-based line "
                        "old_start; never include \\n inside the strings.\n"
                        'DELETE, all 3 fields: {"operation": "delete", "path": '
                        '"dir/file.py", "base_sha256": "<64-hex from '
                        'read_file>"}.\n'
                        'No extra fields. "newline" is "lf" or "crlf".'
                    ),
                    "minLength": 1,
                    "maxLength": limits.max_patch_json_chars,
                }
            },
            "required": ["patch_json"],
            "additionalProperties": False,
        },
    )


class _ApplyPatchTool:
    def __init__(
        self,
        workspace: AtomicPatchWorkspace,
        limits: PatchLimits,
        *,
        protected_paths: frozenset[str] = frozenset(),
        protected_patterns: tuple[str, ...] = (),
        observer: PatchObserver | None = None,
        path_gate: PathGate | None = None,
        workspace_scope: Mapping[str, str] | None = None,
    ) -> None:
        if path_gate is not None and not callable(path_gate):
            raise TypeError("path_gate must be callable or None")
        self._workspace = workspace
        self._limits = limits
        self._protected_paths = protected_paths
        # Policy gate (config-driven): patterns the agent may never edit.
        # Removing the opportunity at the tool boundary beats auditing the
        # diff afterwards.
        self._protected_patterns = tuple(protected_patterns)
        self._observer = observer
        self._path_gate = path_gate
        self._workspace_scope = workspace_scope

    def _policy_blocked(self, path: str) -> bool:
        lowered = path.casefold()
        for pattern in self._protected_patterns:
            needle = pattern.casefold()
            if needle.endswith("/"):
                if lowered.startswith(needle):
                    return True
                continue
            if "/" in needle:
                if lowered == needle:
                    return True
                continue
            # Bare token: match the basename exactly or as a prefix.
            basename = lowered.rsplit("/", 1)[-1]
            if basename == needle or basename.startswith(needle):
                return True
        return False

    def __call__(
        self,
        arguments: ApplyPatchArguments,
        *,
        context: ToolExecutionContext,
    ) -> ToolExecutionResult:
        # D7 会在这里用 context.call_ref/run_id 做 durable claim；D4 只在当前
        # 活跃 Worker 的工具边界内完成原子文件事务，不声称 crash exactly-once。
        try:
            patch = parse_patch_document(arguments.patch_json, self._limits)
            if self._path_gate is not None:
                for change in patch.changes:
                    gated = self._path_gate(change.path)
                    if gated is not None:
                        if not isinstance(gated, ToolExecutionResult):
                            raise ToolRegistryError("invalid_tool_handler_result")
                        return gated
            if any(
                change.path.casefold() in self._protected_paths
                for change in patch.changes
            ):
                # D22 F3: 保护路径 = 启动时内容真脏/未跟踪的用户工作；detail
                # 只出现在真实保护场景（幻影已由 F2 内容锚定判定剔除）。
                return tool_error_result(
                    "baseline_dirty_path_forbidden",
                    detail="protected_user_changes:start",
                )
            blocked = [
                change.path
                for change in patch.changes
                if self._policy_blocked(change.path)
            ]
            if blocked:
                # Policy gate: the path matches a configured protected
                # pattern (e.g. tests/).  Deterministic refusal - no edit,
                # no partial transaction.
                return tool_error_result(
                    "protected_path_forbidden", detail=blocked[0],
                )
            result = self._workspace.apply(
                patch,
                progress_guard=context.check_progress,
            )
            if self._observer is not None:
                self._observer(context, result)
            scope = self._workspace_scope
            workspace = None if scope is None else {
                **scope,
                "host_workspace_updated": (
                    scope["write_target"] == "host_workspace" and bool(result.files)
                ),
            }
            return ToolExecutionResult(result.to_tool_content(
                max_chars=self._limits.max_result_chars,
                workspace=workspace,
            ))
        except PatchError as error:
            return tool_error_result(error.code, detail=error.detail)


def register_patch_tool(
    registry: RepositoryToolRegistry,
    workspace_root: str | Path,
    resolver: WorkspacePathResolver,
    *,
    limits: PatchLimits | None = None,
    fault_injector: FaultInjector | None = None,
    protected_paths: frozenset[str] = frozenset(),
    protected_patterns: tuple[str, ...] = (),
    observer: PatchObserver | None = None,
    path_gate: PathGate | None = None,
    workspace_scope: Mapping[str, str] | None = None,
) -> None:
    """注册 D4 工具；D5 可附加脏文件保护与成功修改证据。

    ``path_gate`` 在解析补丁后、任何事务写入前逐 change 执行；返回
    :class:`ToolExecutionResult` 即整份拒绝，返回 ``None`` 放行。
    """
    limits = limits or PatchLimits()
    if path_gate is not None and not callable(path_gate):
        raise TypeError("path_gate must be callable or None")
    workspace = AtomicPatchWorkspace(
        workspace_root,
        resolver,
        limits=limits,
        fault_injector=fault_injector,
    )
    registry.register(
        apply_patch_tool_spec(limits),
        _ApplyPatchTool(
            workspace,
            limits,
            protected_paths=protected_paths,
            protected_patterns=protected_patterns,
            observer=observer,
            path_gate=path_gate,
            workspace_scope=workspace_scope,
        ),
    )


def build_coding_tool_registry(
    workspace_root: str | Path,
    *,
    repository_limits: RepositoryToolLimits | None = None,
    patch_limits: PatchLimits | None = None,
    fault_injector: FaultInjector | None = None,
    protected_patterns: tuple[str, ...] = (),
) -> RepositoryToolRegistry:
    """构建 D3 read/list/search + D4 apply_patch 的单一、可 seal Registry。"""
    repository_limits = repository_limits or RepositoryToolLimits()
    patch_limits = patch_limits or PatchLimits()
    if not isinstance(repository_limits, RepositoryToolLimits):
        raise TypeError("repository_limits must be RepositoryToolLimits")
    if not isinstance(patch_limits, PatchLimits):
        raise TypeError("patch_limits must be PatchLimits")
    if patch_limits.max_file_bytes > repository_limits.max_file_bytes:
        raise ToolConfigurationError("incompatible_coding_tool_limits")
    resolver = WorkspacePathResolver(
        workspace_root,
        hard_max_read_bytes=max(
            repository_limits.max_file_bytes, patch_limits.max_file_bytes
        ),
        hard_max_directory_scan_entries=repository_limits.max_directory_scan_entries,
    )
    try:
        registry = RepositoryToolRegistry(resolver)
        register_repository_tools(
            registry, resolver, limits=repository_limits
        )
        register_patch_tool(
            registry,
            workspace_root,
            resolver,
            limits=patch_limits,
            fault_injector=fault_injector,
            protected_patterns=protected_patterns,
        )
        return registry
    except BaseException:
        resolver.close()
        raise
