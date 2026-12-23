"""Render the workspace facts that Runtime supplies to the model."""

from __future__ import annotations

import json
from collections.abc import Mapping

from ...model.protocol import InstructionMessage, InstructionRole
from ...mode_names import WorkspaceMode


_MODE_CONTEXT = {
    WorkspaceMode.READ_ONLY: (
        "none",
        "Read authorized paths. There is no write target.",
    ),
    WorkspaceMode.SANDBOX_WRITE: (
        "sandbox_candidate",
        "apply_patch edits the private candidate used by the sandbox. "
        "Host delivery requires user approval for the exact patch and a successful writeback.",
    ),
    WorkspaceMode.WORKSPACE_WRITE: (
        "candidate_worktree",
        "apply_patch edits a candidate Git worktree. Host delivery is a separate verified writeback.",
    ),
    WorkspaceMode.USER_TRUST: (
        "host_workspace",
        "apply_patch edits authorized paths directly in the host workspace. "
        "The test runner is configured separately.",
    ),
}


def workspace_scope(mode: WorkspaceMode | None) -> dict[str, str] | None:
    """Describe the write target for patch and finalization receipts."""
    if mode is None:
        return None
    target, _ = _MODE_CONTEXT[mode]
    return {"mode": mode.value, "write_target": target}


def model_instructions(
    system_prompt: str, mode: WorkspaceMode | None,
) -> tuple[InstructionMessage, ...]:
    """Add the active workspace boundary to the initial model context."""
    system = InstructionMessage(InstructionRole.SYSTEM, system_prompt)
    if mode is None:
        return (system,)
    target, description = _MODE_CONTEXT[mode]
    mode_instruction = InstructionMessage(
        InstructionRole.DEVELOPER,
        (
            f"Runtime workspace mode: {mode.value}. "
            f"Write target: {target}. "
            f"{description} "
            "Describe verification and host delivery separately. "
            "Report a host change only when a tool receipt confirms it. "
            "Approval applies only to the request and patch digest in its receipt."
        ),
    )
    return (system, mode_instruction)


def test_profiles_instruction(config) -> InstructionMessage | None:
    """Name the registered test profiles so the model never has to guess one.

    ``run_test_profile`` only accepts administrator-configured ids, and
    neither the system prompt nor the tool description enumerates them.  A
    real model was observed guessing ids ("default", "test", "all", ...) until
    one happened to exist.  The list is a runtime-owned fact, not repository
    or user data, so it rides as a developer instruction.  ``None`` when the
    configuration registers no test profile (read_only).
    """

    profiles = tuple(getattr(config, "test_profiles", ()) or ())
    if not profiles:
        return None
    names = ", ".join(f'"{profile.profile_id}"' for profile in profiles)
    text = (
        "Runtime configuration: the registered test profiles are "
        f"{names}. These are the only valid run_test_profile profile_id values."
    )
    required = tuple(getattr(config, "required_test_profiles", None) or ())
    if required:
        text += " finalize_task requires: " + ", ".join(
            f'"{name}"' for name in required
        ) + "."
    return InstructionMessage(InstructionRole.DEVELOPER, text)


def delivery_instruction(delivery: Mapping[str, object]) -> InstructionMessage:
    """Render a previously projected, patch-bound delivery receipt."""
    return InstructionMessage(
        InstructionRole.DEVELOPER,
        "Runtime delivery receipt for this request and patch only. "
        "An approved request is separate from successful host writeback. "
        "This receipt does not apply to a different candidate.\n"
        + json.dumps(dict(delivery), sort_keys=True, separators=(",", ":")),
    )
