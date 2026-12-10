"""应用层把"已注册的测试 profile"作为运行时事实交给模型。

现象(2026-12-11 真实模型实测,DeepSeek-V4-Flash):系统提示只说"运行预注册的
测试 profile",``run_test_profile`` 的工具描述也不列出有哪些 id,模型只能猜——
default / test / all / unit / pytest / tests / unittest,错了 6 次才碰对一个;
配置里的 id 若是不常见的名字(如 python_unittest)就可能一直猜不中。

改法:应用层在组上下文时,把配置里的 profile id 作为一条 developer 指令放在
历史和用户消息之前。它是运行时自有的事实,不是仓库或用户数据。
"""

from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from koawa_agent_v2.model.protocol import (
    InstructionMessage,
    InstructionRole,
    ModelRequest,
    UserMessage,
)
from koawa_agent_v2.runtime.app import AppRuntime
from koawa_agent_v2.runtime.config import WorkspaceMode
from koawa_agent_v2.runtime.modes.model_context import test_profiles_instruction
from tests.test_lane_f_wiring import _config, _init_repo, _text_stream


class _RecordingModel:
    """每轮只回一段文字,并记下每个模型请求。"""

    def __init__(self) -> None:
        self.requests: list[ModelRequest] = []

    def stream(self, request: ModelRequest):
        self.requests.append(request)
        return _text_stream(request, "ok")


def _profile_notes(request: ModelRequest) -> list[str]:
    return [
        item.content for item in request.input_items
        if isinstance(item, InstructionMessage) and "run_test_profile" in item.content
    ]


class TestProfilesInstructionTest(unittest.TestCase):
    def test_no_registered_profile_means_no_instruction(self) -> None:
        config = SimpleNamespace(test_profiles=(), required_test_profiles=None)

        self.assertIsNone(test_profiles_instruction(config))

    def test_the_instruction_names_every_registered_profile(self) -> None:
        config = SimpleNamespace(
            test_profiles=(
                SimpleNamespace(profile_id="python_unittest"),
                SimpleNamespace(profile_id="mypy"),
            ),
            required_test_profiles=None,
        )

        instruction = test_profiles_instruction(config)

        self.assertEqual(InstructionRole.DEVELOPER, instruction.role)
        self.assertIn('"python_unittest", "mypy"', instruction.content)
        self.assertIn("only valid run_test_profile profile_id values", instruction.content)
        self.assertNotIn("finalize_task", instruction.content)

    def test_required_profiles_are_called_out(self) -> None:
        config = SimpleNamespace(
            test_profiles=(SimpleNamespace(profile_id="unit"),),
            required_test_profiles=("unit",),
        )

        instruction = test_profiles_instruction(config)

        self.assertIn('finalize_task requires: "unit"', instruction.content)


class StandingContextTest(unittest.TestCase):
    """真实 AppRuntime:chat 与 run 的第一个模型请求都带着这条指令。"""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="koawa-runtime-facts-")
        self.addCleanup(temporary.cleanup)
        self.repo = Path(temporary.name) / "repo"
        self.repo.mkdir()
        _init_repo(self.repo)
        self.config = _config(self.repo, max_in_flight_turns=None)
        self.model = _RecordingModel()

    def _app(self, config=None) -> AppRuntime:
        app = AppRuntime(config or self.config, model_client=self.model)
        self.addCleanup(app.close)
        return app

    def test_chat_tells_the_model_which_test_profiles_exist(self) -> None:
        self._app().chat("run the tests")

        (request,) = self.model.requests
        (note,) = _profile_notes(request)
        self.assertIn('"unit"', note)
        roles = [
            item.role for item in request.input_items
            if isinstance(item, InstructionMessage)
        ]
        self.assertEqual([InstructionRole.SYSTEM, InstructionRole.DEVELOPER], roles)
        # 指令在用户消息之前:模型第一次调用工具前就已经看得到。
        note_index = request.input_items.index(next(
            item for item in request.input_items
            if isinstance(item, InstructionMessage) and "run_test_profile" in item.content
        ))
        self.assertIsInstance(request.input_items[note_index + 1], UserMessage)

    def test_run_tells_the_model_which_test_profiles_exist(self) -> None:
        outcome = self._app().run("run the tests")

        (request,) = self.model.requests
        (note,) = _profile_notes(request)
        self.assertIn('"unit"', note)
        # 任务面的完成门原样保留:只回文字的脚本模型照样过不了。
        self.assertEqual((False, "turn_failed"), (outcome.ok, outcome.code))
        self.assertEqual("d2:verification_required", outcome.payload["error"])

    def test_every_chat_turn_gets_the_same_instruction_in_the_same_place(self) -> None:
        app = self._app()
        app.chat("first")
        app.chat("second")

        notes = [tuple(_profile_notes(request)) for request in self.model.requests]

        self.assertEqual(2, len(notes))
        self.assertEqual(notes[0], notes[1])
        self.assertEqual(1, len(notes[0]))

    def test_a_plane_without_test_profiles_adds_nothing(self) -> None:
        config = replace(
            self.config, workspace_mode=WorkspaceMode.READ_ONLY,
            test_profiles=(), required_test_profiles=(),
        )

        self._app(config).chat("just talk")

        (request,) = self.model.requests
        self.assertEqual([], _profile_notes(request))


if __name__ == "__main__":
    unittest.main()
