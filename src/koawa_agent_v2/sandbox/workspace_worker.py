"""Run publication-independent candidate filesystem operations in a sandbox."""

from __future__ import annotations

import base64
import json
import tempfile
from dataclasses import asdict
from pathlib import Path
from uuid import uuid4

from ..disclosure import DisclosureMode
from ..editing.protocol import PatchLimits
from ..editing.tools import register_patch_tool
from ..execution.loop import ToolExecutionContext
from ..model.protocol import ModelCallRef, ToolCallItem
from ..tools.repo_map import register_repo_map_tool
from ..tools.repository import RepositoryToolLimits, RepositoryToolRegistry, register_repository_tools
from ..tools.workspace import WorkspacePathError, WorkspacePathResolver
from ..verification.git import GitFacade, GitFacadeError, GitLimits
from ..workspace.sandbox_write_git import _GitRunner, _resolve_git
from ..workspace.sandbox_write_models import SandboxWriteError
from ..workspace.sandbox_write_support import _chmod_private_git


_GIT_OPERATIONS = frozenset({
    "init", "hash-object", "update-index", "write-tree", "commit-tree", "update-ref",
    "symbolic-ref", "ls-tree", "cat-file", "rev-parse",
})
_REPOSITORY_OPERATIONS = frozenset({
    "read_file", "list_files", "search_text", "repo_map", "apply_patch",
})


def _run_git(root: Path, request: dict) -> dict:
    args = tuple(request["arguments"])
    if not args or args[0] not in _GIT_OPERATIONS:
        raise SandboxWriteError("invalid_sandbox_workspace_tool_operation")
    data = request["input"]
    if data is not None:
        data = base64.b64decode(data, validate=True)
    with tempfile.TemporaryDirectory(prefix="koawa-git-") as home:
        git = _GitRunner(_resolve_git(None), home)
        output = git.run(root, args, input_bytes=data)
    if args[0] in ("init", "symbolic-ref"):
        _chmod_private_git(root)
    offset = request["offset"]
    if type(offset) is not int or not 0 <= offset <= len(output):
        raise SandboxWriteError("invalid_sandbox_workspace_tool_offset")
    chunk = output[offset:offset + 4 * 1024 * 1024]
    return {"stdout": base64.b64encode(chunk).decode("ascii"), "total": len(output)}


def _repository_tool(root: Path, request: dict) -> dict:
    name = request["name"]
    if name not in _REPOSITORY_OPERATIONS:
        raise SandboxWriteError("invalid_sandbox_workspace_tool_operation")
    repository_limits = RepositoryToolLimits(**request["repository_limits"])
    patch_limits = PatchLimits(**request["patch_limits"])
    try:
        disclosure_mode = DisclosureMode(
            request.get("disclosure_mode", DisclosureMode.FULL.value)
        )
    except (TypeError, ValueError):
        raise SandboxWriteError("invalid_sandbox_workspace_tool_operation") from None
    resolver = WorkspacePathResolver(
        root,
        hard_max_read_bytes=max(repository_limits.max_file_bytes, patch_limits.max_file_bytes),
        hard_max_directory_scan_entries=repository_limits.max_directory_scan_entries,
    )
    receipt = None

    def record_patch(_context, result) -> None:
        nonlocal receipt
        receipt = {"digest": result.patch_sha256, "paths": [item.path for item in result.files]}

    with RepositoryToolRegistry(resolver) as registry:
        register_repository_tools(
            registry, resolver, limits=repository_limits,
            disclosure_mode=disclosure_mode,
        )
        register_repo_map_tool(registry, resolver)
        register_patch_tool(
            registry, root, resolver, limits=patch_limits,
            protected_patterns=tuple(request["protected_patterns"]),
            observer=record_patch, workspace_scope=request["workspace_scope"],
        )
        model_turn_id = uuid4()
        call_ref = ModelCallRef(model_turn_id, "sandbox-workspace-call")
        result = registry.execute(
            ToolCallItem(0, "sandbox-workspace-item", call_ref.call_id, name, json.dumps(request["arguments"])),
            context=ToolExecutionContext(uuid4(), model_turn_id, 1, call_ref),
        )
    return {"content": result.content, "is_error": result.is_error, "patch_receipt": receipt}


def _git_view(root: Path, request: dict) -> dict:
    limits = GitLimits(**(request["git_limits"] or {}))
    with WorkspacePathResolver(root, hard_max_read_bytes=limits.max_untracked_file_bytes) as resolver:
        git = GitFacade(
            root, resolver, limits=limits, clean_baseline=True,
            ignore_file_modes=request["ignore_file_modes"],
        )
        head = git._git_command(("rev-parse", "HEAD"), max_bytes=128).decode("ascii").strip()
        if head != request["baseline_ref"]:
            raise GitFacadeError("sandbox_git_baseline_changed")
        # All candidate changes must remain in the work tree. The trusted
        # private init is the only operation that writes the baseline index.
        git._git_command(("diff", "--cached", "--quiet", "HEAD", "--"), max_bytes=1024)
        operation = request["operation"]
        if operation == "git_status":
            return asdict(git.status())
        if operation == "git_diff":
            return asdict(git.diff())
        return {}


def run_request(root: Path, request: dict) -> dict:
    try:
        operation = request["operation"]
        if operation == "baseline_git":
            return _run_git(root, request)
        if operation == "repository_tool":
            return _repository_tool(root, request)
        if operation in ("git_status", "git_diff", "git_check_baseline"):
            return _git_view(root, request)
        raise SandboxWriteError("invalid_sandbox_workspace_tool_operation")
    except (SandboxWriteError, GitFacadeError) as error:
        return {"error": error.code}


def main(*, request_path: Path = Path("/koawa-request/request.json"),
         root: Path = Path("/workspace")) -> None:
    with request_path.open("rb") as file:
        raw = file.read(16 * 1024 * 1024 + 1)
    if len(raw) > 16 * 1024 * 1024:
        print('{"error":"sandbox_workspace_request_too_large"}')
        return
    try:
        request = json.loads(raw)
        response = run_request(root, request)
    except (KeyError, TypeError, ValueError, OSError, WorkspacePathError):
        response = {"error": "sandbox_workspace_tool_invalid_request"}
    print(json.dumps(response, ensure_ascii=True, allow_nan=False))
