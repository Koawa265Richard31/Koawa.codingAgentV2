"""子回合的 reasoning 显示:与父回合区分开,而且只影响显示。

被委派的子回合与父回合共用同一个模型客户端,也就共用同一份 reasoning 显示。
这里验三件事:作用域内的顶替只管自己那一段;它不改变发给模型的内容;终端上
子回合的思考另起一行并标明是谁的。最后一组带反向对照——不分作用域时,子回合
的思考接着父回合那一行往下打,而且看不出是谁的(修复前的样子)。
"""

from __future__ import annotations

import contextlib
import io
import json
import threading
import unittest
from dataclasses import replace
from uuid import uuid4

from koawa_agent_v2.model.openai_client import (
    OpenAICompatibleChatClient,
    reasoning_sink_override,
)
from koawa_agent_v2.model.protocol import (
    InstructionMessage,
    InstructionRole,
    ModelCallRef,
    ModelRequest,
    ToolCallEcho,
    ToolCallItem,
    ToolDefinition,
    ToolResultMessage,
    UserMessage,
)
from koawa_agent_v2.model.stream import assemble_model_stream
from koawa_agent_v2.runtime.cli import _ThinkingDisplay
from koawa_agent_v2.runtime.delegation import _child_reasoning


class _FakeResponse:
    """只实现 urllib response 在本适配器使用的最小读取面。"""

    def __init__(self, body: bytes) -> None:
        self._body = io.BytesIO(body)
        self.status = 200
        self.headers = {"Content-Type": "text/event-stream; charset=utf-8"}

    def readline(self, size: int = -1) -> bytes:
        return self._body.readline(size)

    def getcode(self) -> int:
        return self.status

    def close(self) -> None:
        self._body.close()

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.close()


class _RecordingUrlOpen:
    def __init__(self) -> None:
        self.response: _FakeResponse | None = None
        self.request = None

    def __call__(self, request, *, timeout):
        self.request = request
        assert self.response is not None
        return self.response


def _request(*, provider: str = "openai_compatible", model: str = "gpt-test", tools: bool = False):
    definitions = (
        ToolDefinition(
            "read_file", None,
            '{"type":"object","properties":{"path":{"type":"string"}}}',
        ),
    ) if tools else ()
    return ModelRequest(
        model_turn_id=uuid4(),
        provider=provider,
        model=model,
        input_items=(
            InstructionMessage(InstructionRole.SYSTEM, "你是 coding agent"),
            UserMessage("input-1", "检查仓库"),
        ),
        tool_definitions=definitions,
        max_output_tokens=321,
    )


def _chunk(delta, finish=None, *, model: str = "gpt-test") -> dict:
    return {
        "id": "chatcmpl-fixture",
        "object": "chat.completion.chunk",
        "model": model,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }


def _sse(*events) -> bytes:
    parts = [f"data: {json.dumps(event, ensure_ascii=False, separators=(',', ':'))}\n\n" for event in events]
    parts.append("data: [DONE]\n\n")
    return "".join(parts).encode("utf-8")


def _reasoning_sse(*fragments: str, model: str = "gpt-test") -> bytes:
    """一次只输出 reasoning 片段和一句话的完成。"""

    events = [_chunk({"role": "assistant", "reasoning_content": fragments[0]}, model=model)]
    events += [_chunk({"reasoning_content": item}, model=model) for item in fragments[1:]]
    events += [_chunk({"content": "done"}, model=model), _chunk({}, "stop", model=model)]
    return _sse(*events)


class _Recorder:
    """记下收到的 reasoning 片段。"""

    def __init__(self) -> None:
        self.fragments: list[str] = []

    def __call__(self, fragment: str) -> None:
        self.fragments.append(fragment)


class ReasoningSinkOverrideTest(unittest.TestCase):
    def _client(self, sink):
        opener = _RecordingUrlOpen()
        client = OpenAICompatibleChatClient(
            "https://api.example.invalid", reasoning_sink=sink, urlopen=opener,
        )
        return client, opener

    def _stream(self, client, opener, *fragments: str, **options) -> None:
        model = options.get("model", "gpt-test")
        opener.response = _FakeResponse(_reasoning_sse(*fragments, model=model))
        turn = assemble_model_stream(tuple(client.stream(_request(**options))))
        self.assertEqual("done", turn.final_text)

    def test_fragments_follow_the_override_only_inside_its_scope(self) -> None:
        base, child = _Recorder(), _Recorder()
        client, opener = self._client(base)

        self._stream(client, opener, "parent-1")
        with reasoning_sink_override(child):
            self._stream(client, opener, "child-1")
        self._stream(client, opener, "parent-2")

        self.assertEqual(["parent-1", "parent-2"], base.fragments)
        self.assertEqual(["child-1"], child.fragments)
        # 装配时传入的那一份不因作用域内的顶替而变。
        self.assertIs(base, client.reasoning_sink)

    def test_none_silences_the_display_inside_the_scope(self) -> None:
        base = _Recorder()
        client, opener = self._client(base)

        with reasoning_sink_override(None):
            self._stream(client, opener, "quiet")

        self.assertEqual([], base.fragments)

    def test_the_override_is_cleared_even_when_the_body_raises(self) -> None:
        base, child = _Recorder(), _Recorder()
        client, opener = self._client(base)

        with self.assertRaises(RuntimeError):
            with reasoning_sink_override(child):
                raise RuntimeError("boom")
        self._stream(client, opener, "after")

        self.assertEqual(["after"], base.fragments)
        self.assertEqual([], child.fragments)

    def test_an_override_does_not_leak_across_threads(self) -> None:
        # 子回合在自己的执行线程里发起模型流;别的线程(比如同时还在输出的
        # 父回合)不受影响。
        base, child = _Recorder(), _Recorder()
        client, opener = self._client(base)
        entered, release = threading.Event(), threading.Event()
        errors: list[BaseException] = []

        def worker() -> None:
            try:
                with reasoning_sink_override(child):
                    entered.set()
                    release.wait(30)
                    self._stream(client, opener, "from-child-thread")
            except BaseException as error:  # noqa: BLE001
                errors.append(error)

        thread = threading.Thread(target=worker, name="child-turn")
        thread.start()
        try:
            self.assertTrue(entered.wait(30))
            self._stream(client, opener, "from-main")
        finally:
            release.set()
            thread.join(30)
        self.assertEqual([], errors)
        self.assertEqual(["from-main"], base.fragments)
        self.assertEqual(["from-child-thread"], child.fragments)

    def test_the_wire_copy_of_native_thinking_is_untouched(self) -> None:
        # DeepSeek 的原生思考要原样回到线上;换显示对象不能动这一份。
        base, child = _Recorder(), _Recorder()
        opener = _RecordingUrlOpen()
        client = OpenAICompatibleChatClient(
            "https://api.deepseek.com",
            provider="deepseek",
            reasoning_effort="high",
            reasoning_sink=base,
            urlopen=opener,
        )
        request = _request(provider="deepseek", model="deepseek-flash", tools=True)
        opener.response = _FakeResponse(_sse(
            _chunk({"role": "assistant", "reasoning_content": "fixture "}, model="deepseek-flash"),
            _chunk(
                {
                    "reasoning_content": "first",
                    "tool_calls": [{
                        "index": 0, "id": "call-read", "type": "function",
                        "function": {"name": "read_file", "arguments": '{"path":"calc.py"}'},
                    }],
                },
                model="deepseek-flash",
            ),
            _chunk({}, "tool_calls", model="deepseek-flash"),
        ))

        with reasoning_sink_override(child):
            turn = assemble_model_stream(tuple(client.stream(request)))

        self.assertEqual(["fixture ", "first"], child.fragments)
        self.assertEqual([], base.fragments)
        call = turn.output_items[0]
        self.assertIsInstance(call, ToolCallItem)
        call_ref = ModelCallRef(turn.model_turn_id, call.call_id)
        opener.response = _FakeResponse(_sse(
            _chunk({"content": "done"}, model="deepseek-flash"),
            _chunk({}, "stop", model="deepseek-flash"),
        ))
        tuple(client.stream(replace(
            request,
            model_turn_id=uuid4(),
            input_items=(
                *request.input_items,
                ToolCallEcho("deepseek", call_ref, call),
                ToolResultMessage(call_ref, "read result"),
            ),
        )))
        messages = json.loads(opener.request.data)["messages"]
        self.assertEqual("fixture first", messages[-2]["reasoning_content"])


class ThinkingDisplayTest(unittest.TestCase):
    def _client(self, display):
        opener = _RecordingUrlOpen()
        client = OpenAICompatibleChatClient(
            "https://api.example.invalid", reasoning_sink=display, urlopen=opener,
        )
        return client, opener

    def _think(self, client, opener, *fragments: str) -> None:
        opener.response = _FakeResponse(_reasoning_sse(*fragments))
        tuple(client.stream(_request()))

    def test_child_reasoning_gets_its_own_labelled_line(self) -> None:
        buffer = io.StringIO()
        display = _ThinkingDisplay()
        client, opener = self._client(display)

        with contextlib.redirect_stdout(buffer):
            self._think(client, opener, "parent thinks")
            with display.scoped("子回合 思考"):
                self._think(client, opener, "child thinks")
            self._think(client, opener, "parent again")
            display.finish()

        self.assertEqual(
            "\n  … 思考: parent thinks"
            "\n  … 子回合 思考: child thinks"
            "\n  … 思考: parent again\n",
            buffer.getvalue(),
        )

    def test_without_scoping_child_reasoning_runs_on_into_the_parents_line(self) -> None:
        # 反向对照(修复前的样子):子回合的思考接着父回合那一行,而且看不出是谁的。
        buffer = io.StringIO()
        display = _ThinkingDisplay()
        client, opener = self._client(display)

        with contextlib.redirect_stdout(buffer):
            self._think(client, opener, "parent thinks")
            self._think(client, opener, "child thinks")

        self.assertEqual("\n  … 思考: parent thinkschild thinks", buffer.getvalue())

    def test_a_scope_where_the_child_thought_nothing_changes_nothing(self) -> None:
        buffer = io.StringIO()
        display = _ThinkingDisplay()
        client, opener = self._client(display)

        with contextlib.redirect_stdout(buffer):
            self._think(client, opener, "parent ", "thinks")
            with display.scoped("子回合 思考"):
                pass
            self._think(client, opener, "still parent")
            display.finish()

        # 子回合什么都没想:父回合接着同一行走,不多出标题也不多出空行。
        self.assertEqual("\n  … 思考: parent thinksstill parent\n", buffer.getvalue())

    def test_the_delegation_helper_labels_the_child_and_leaves_other_sinks_alone(self) -> None:
        buffer = io.StringIO()
        display = _ThinkingDisplay()
        client, opener = self._client(display)
        with contextlib.redirect_stdout(buffer), _child_reasoning(client):
            self._think(client, opener, "child")
        self.assertEqual("\n  … 子回合 思考: child\n", buffer.getvalue())

        # 普通的可调用对象(没有分作用域的能力):行为不变,片段照常交给它。
        plain = _Recorder()
        client, opener = self._client(plain)
        with _child_reasoning(client):
            self._think(client, opener, "child")
        self.assertEqual(["child"], plain.fragments)

        # 根本没有 reasoning 显示(非交互命令):什么都不做,也不出错。
        opener = _RecordingUrlOpen()
        client = OpenAICompatibleChatClient(
            "https://api.example.invalid", urlopen=opener,
        )
        with _child_reasoning(client):
            self._think(client, opener, "child")


if __name__ == "__main__":
    unittest.main()
