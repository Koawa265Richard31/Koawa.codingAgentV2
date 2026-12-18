"""OpenAI-compatible SSE Adapter 的固定协议夹具。"""

from __future__ import annotations

import io
import json
import unittest
import urllib.error
from dataclasses import replace
from uuid import uuid4

from koawa_agent_v2.model.protocol import (
    FinishReason,
    InstructionMessage,
    InstructionRole,
    ItemCompleted,
    ModelCallRef,
    ModelRequest,
    ModelStreamFailure,
    StreamFailed,
    StreamFailureKind,
    ToolCallEcho,
    ToolCallItem,
    ToolDefinition,
    ToolResultMessage,
    TurnCompleted,
    UserMessage,
)
from koawa_agent_v2.model.stream import assemble_model_stream
from koawa_agent_v2.model.openai_client import (
    OpenAICompatibleChatClient,
    OpenAICompatibleClientError,
    ReasoningEffort,
    _AdapterFault,
    _reasoning_effort_body,
    _request_body,
    reasoning_family,
)


class _FakeResponse:
    """只实现 urllib response 在本适配器使用的最小读取面。"""

    def __init__(
        self,
        body: bytes,
        *,
        status: int = 200,
        content_type: str = "text/event-stream; charset=utf-8",
    ) -> None:
        self._body = io.BytesIO(body)
        self.status = status
        self.headers = {"Content-Type": content_type}
        self.closed = False

    def readline(self, size: int = -1) -> bytes:
        return self._body.readline(size)

    def getcode(self) -> int:
        return self.status

    def close(self) -> None:
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.close()


class _RecordingUrlOpen:
    """记录唯一网络尝试，并返回预置 response。"""

    def __init__(self, response=None, *, error: Exception | None = None) -> None:
        self.response = response
        self.error = error
        self.calls = 0
        self.request = None
        self.timeout = None

    def __call__(self, request, *, timeout):
        self.calls += 1
        self.request = request
        self.timeout = timeout
        if self.error is not None:
            raise self.error
        return self.response


def _request(*, tools: bool = False) -> ModelRequest:
    definitions = (
        ToolDefinition(
            "read_file",
            "读取文件",
            '{"type":"object","properties":{"path":{"type":"string"}}}',
        ),
        ToolDefinition(
            "search",
            None,
            '{"type":"object","properties":{"query":{"type":"string"}}}',
        ),
    ) if tools else ()
    return ModelRequest(
        model_turn_id=uuid4(),
        provider="openai_compatible",
        model="gpt-test",
        input_items=(
            InstructionMessage(InstructionRole.SYSTEM, "你是 coding agent"),
            UserMessage("input-1", "检查仓库"),
        ),
        tool_definitions=definitions,
        max_output_tokens=321,
    )


def _chunk(
    *,
    choices,
    usage=None,
    response_id: str = "chatcmpl-fixture",
    model: str = "gpt-test",
) -> dict:
    value = {
        "id": response_id,
        "object": "chat.completion.chunk",
        "model": model,
        "choices": choices,
    }
    if usage is not None:
        value["usage"] = usage
    return value


def _sse(*events, done: bool = True) -> bytes:
    parts = []
    for event in events:
        raw = event if isinstance(event, str) else json.dumps(
            event,
            ensure_ascii=False,
            separators=(",", ":"),
        )
        parts.append(f"data: {raw}\n\n")
    if done:
        parts.append("data: [DONE]\n\n")
    return "".join(parts).encode("utf-8")


class OpenAICompatibleChatClientTest(unittest.TestCase):
    def test_adapter_fault_allows_traceback_assignment(self) -> None:
        fault = _AdapterFault("stable.code", StreamFailureKind.STREAM_INTERRUPTED, True)
        fault.__traceback__ = None
        self.assertEqual("stable.code", fault.code)
        self.assertEqual(StreamFailureKind.STREAM_INTERRUPTED, fault.kind)
        self.assertTrue(fault.retryable)

    def test_streams_text_usage_and_safe_request_projection(self) -> None:
        """文本 delta、usage 和完整 Turn snapshot 保持同一身份与严格顺序。"""
        body = _sse(
            _chunk(
                choices=[
                    {
                        "index": 0,
                        "delta": {"role": "assistant", "content": "测试"},
                        "finish_reason": None,
                    }
                ]
            ),
            _chunk(
                choices=[
                    {
                        "index": 0,
                        "delta": {"content": "通过"},
                        "finish_reason": None,
                    }
                ]
            ),
            _chunk(
                choices=[
                    {"index": 0, "delta": {}, "finish_reason": "stop"}
                ]
            ),
            _chunk(
                choices=[],
                usage={
                    "prompt_tokens": 11,
                    "completion_tokens": 2,
                    "total_tokens": 13,
                },
            ),
        )
        opener = _RecordingUrlOpen(_FakeResponse(body))
        client = OpenAICompatibleChatClient(
            "https://example.test/v1/",
            "super-secret-key",
            timeout_seconds=7,
            urlopen=opener,
        )

        events = tuple(client.stream(_request(tools=True)))
        turn = assemble_model_stream(events)

        self.assertEqual("测试通过", turn.final_text)
        self.assertEqual(FinishReason.STOP, turn.finish_reason)
        self.assertEqual(13, turn.usage.total_tokens)
        self.assertIsInstance(events[-1], TurnCompleted)
        self.assertEqual(list(range(len(events))), [e.header.sequence for e in events])
        self.assertEqual(1, opener.calls)
        self.assertEqual(7.0, opener.timeout)

        wire = json.loads(opener.request.data.decode("utf-8"))
        self.assertTrue(wire["stream"])
        self.assertEqual({"include_usage": True}, wire["stream_options"])
        self.assertEqual(321, wire["max_tokens"])
        self.assertEqual(["system", "user"], [m["role"] for m in wire["messages"]])
        self.assertEqual(["read_file", "search"], [t["function"]["name"] for t in wire["tools"]])
        self.assertNotIn("super-secret-key", opener.request.data.decode("utf-8"))
        self.assertNotIn("super-secret-key", repr(client))

    def test_reasoning_effort_translation_per_family(self) -> None:
        """抽象档位按 provider/model 家族翻译成各自请求体字段。"""
        cases = (
            (
                "siliconflow",
                "Qwen/Qwen3.5-35B-A3B",
                ReasoningEffort.OFF,
                {"thinking": {"type": "disabled"}},
            ),
            (
                "siliconflow",
                "Qwen/Qwen3.5-35B-A3B",
                ReasoningEffort.HIGH,
                {"thinking": {"type": "enabled"}},
            ),
            (
                "siliconflow",
                "Qwen/Qwen3-32B",
                ReasoningEffort.OFF,
                {"chat_template_kwargs": {"enable_thinking": False}},
            ),
            (
                "deepseek",
                "deepseek-flash",
                ReasoningEffort.HIGH,
                {"thinking": {"type": "enabled"}, "reasoning_effort": "high"},
            ),
            (
                "deepseek",
                "deepseek-flash",
                ReasoningEffort.OFF,
                {"thinking": {"type": "disabled"}},
            ),
            (
                "openai",
                "o3-mini",
                ReasoningEffort.MEDIUM,
                {"reasoning_effort": "medium"},
            ),
        )
        for provider, model, effort, expected in cases:
            self.assertEqual(expected, _reasoning_effort_body(provider, model, effort))

    def test_reasoning_effort_unknown_family_fails_closed(self) -> None:
        self.assertIsNone(reasoning_family("siliconflow", "some/unknown"))
        with self.assertRaises(OpenAICompatibleClientError) as raised:
            _reasoning_effort_body("siliconflow", "some/unknown", ReasoningEffort.OFF)
        self.assertEqual("reasoning_effort_unsupported", raised.exception.code)

    def test_reasoning_effort_off_unsupported_on_openai_reasoning(self) -> None:
        with self.assertRaises(OpenAICompatibleClientError) as raised:
            _reasoning_effort_body("openai", "o3-mini", ReasoningEffort.OFF)
        self.assertEqual("reasoning_effort_off_unsupported", raised.exception.code)

    def test_wire_body_merges_reasoning_and_provider_options(self) -> None:
        """请求体：canonical + reasoning 字段，raw provider_options 后合并覆盖。"""
        request = _request(tools=True)
        request = ModelRequest(
            model_turn_id=request.model_turn_id,
            provider="siliconflow",
            model="Qwen/Qwen3.5-35B-A3B",
            input_items=request.input_items,
            max_output_tokens=request.max_output_tokens,
            tool_definitions=request.tool_definitions,
        )
        body = json.loads(
            _request_body(
                request,
                provider_options={"thinking": {"type": "enabled"}},
                reasoning_effort=ReasoningEffort.OFF,
            ).decode("utf-8")
        )
        # reasoning_effort=off generates disabled, but the raw override wins.
        self.assertEqual({"type": "enabled"}, body["thinking"])

        plain = json.loads(
            _request_body(request, reasoning_effort=ReasoningEffort.OFF).decode("utf-8")
        )
        self.assertEqual({"type": "disabled"}, plain["thinking"])

    def test_deepseek_thinking_is_echoed_only_on_the_wire_after_a_tool(self) -> None:
        request = _request(tools=True)
        runtime_note = InstructionMessage(InstructionRole.DEVELOPER, "Runtime workspace mode.")
        request = replace(
            request,
            provider="deepseek",
            model="deepseek-flash",
            input_items=(request.input_items[0], runtime_note, *request.input_items[1:]),
        )

        def chunk(delta, finish=None):
            return _chunk(
                choices=[{"index": 0, "delta": delta, "finish_reason": finish}],
                model=request.model,
            )

        opener = _RecordingUrlOpen(_FakeResponse(_sse(
            chunk({"role": "assistant", "reasoning_content": "fixture first"}),
            chunk({
                "reasoning_content": " + second",
                "tool_calls": [{
                    "index": 0,
                    "id": "call-read",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": '{"path":"calc.py"}'},
                }],
            }),
            chunk({}, "tool_calls"),
        )))
        client = OpenAICompatibleChatClient(
            "https://api.deepseek.com",
            provider="deepseek",
            reasoning_effort="high",
            urlopen=opener,
        )
        first = tuple(client.stream(request))
        first_wire = json.loads(opener.request.data)
        self.assertEqual({"type": "enabled"}, first_wire["thinking"])
        self.assertEqual("high", first_wire["reasoning_effort"])
        self.assertEqual(
            {"role": "system", "content": runtime_note.content},
            first_wire["messages"][1],
        )
        self.assertNotIn("fixture first", repr(first))
        first_turn = assemble_model_stream(first)
        first_call = first_turn.output_items[0]
        self.assertIsInstance(first_call, ToolCallItem)
        call_ref = ModelCallRef(first_turn.model_turn_id, first_call.call_id)
        next_request = replace(
            request,
            model_turn_id=uuid4(),
            input_items=(
                *request.input_items,
                ToolCallEcho("deepseek", call_ref, first_call),
                ToolResultMessage(call_ref, "read result"),
            ),
        )
        opener.response = _FakeResponse(_sse(
            chunk({"role": "assistant", "reasoning_content": "fixture followup"}),
            chunk({"content": "done"}),
            chunk({}, "stop"),
        ))
        second_turn = assemble_model_stream(tuple(client.stream(next_request)))
        messages = json.loads(opener.request.data)["messages"]
        self.assertEqual("fixture first + second", messages[-2]["reasoning_content"])
        self.assertEqual("call-read", messages[-2]["tool_calls"][0]["id"])
        self.assertEqual("call-read", messages[-1]["tool_call_id"])
        self.assertEqual("done", second_turn.final_text)
        self.assertEqual(2, opener.calls)

        # Reloaded processes have only canonical history and cannot replay the
        # missing reasoning, so they must stop before submitting another request.
        fresh_client = OpenAICompatibleChatClient(
            "https://api.deepseek.com", provider="deepseek", reasoning_effort="high", urlopen=opener,
        )
        with self.assertRaises(OpenAICompatibleClientError) as raised:
            tuple(fresh_client.stream(next_request))
        self.assertEqual("deepseek.reasoning_context_unavailable", raised.exception.code)
        self.assertEqual(2, opener.calls)

    def test_reasoning_sink_receives_fragments_without_touching_stream(self) -> None:
        """reasoning_content 只进显示通道，canonical stream 不受影响。"""
        body = _sse(
            _chunk(
                choices=[
                    {
                        "index": 0,
                        "delta": {
                            "role": "assistant",
                            "reasoning_content": "think a",
                            "content": "",
                        },
                        "finish_reason": None,
                    }
                ]
            ),
            _chunk(
                choices=[
                    {
                        "index": 0,
                        "delta": {"reasoning_content": "b", "content": "答案"},
                        "finish_reason": None,
                    }
                ]
            ),
            _chunk(choices=[{"index": 0, "delta": {}, "finish_reason": "stop"}]),
        )
        opener = _RecordingUrlOpen(_FakeResponse(body))
        fragments: list[str] = []
        client = OpenAICompatibleChatClient(
            "https://example.test/v1/",
            "super-secret-key",
            reasoning_sink=fragments.append,
            urlopen=opener,
        )
        events = tuple(client.stream(_request(tools=False)))
        turn = assemble_model_stream(events)
        self.assertEqual(["think a", "b"], fragments)
        self.assertEqual("答案", turn.final_text)
        self.assertEqual(FinishReason.STOP, turn.finish_reason)

    def test_interleaved_multiple_tool_calls_complete_in_canonical_order(self) -> None:
        """两个调用的 argument delta 可交错，但 call identity 和最终顺序不能串。"""
        body = _sse(
            _chunk(
                choices=[
                    {
                        "index": 0,
                        "delta": {
                            "role": "assistant",
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "call-A",
                                    "type": "function",
                                    "function": {
                                        "name": "read_file",
                                        "arguments": '{"pa',
                                    },
                                },
                                {
                                    "index": 1,
                                    "id": "call-B",
                                    "type": "function",
                                    "function": {
                                        "name": "search",
                                        "arguments": '{"qu',
                                    },
                                },
                            ],
                        },
                        "finish_reason": None,
                    }
                ]
            ),
            _chunk(
                choices=[
                    {
                        "index": 0,
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 1,
                                    "function": {"arguments": 'ery":"agent"}'},
                                },
                                {
                                    "index": 0,
                                    "function": {"arguments": 'th":"README.md"}'},
                                },
                            ]
                        },
                        "finish_reason": None,
                    }
                ]
            ),
            _chunk(
                choices=[
                    {"index": 0, "delta": {}, "finish_reason": "tool_calls"}
                ]
            ),
        )
        client = OpenAICompatibleChatClient(
            "http://localhost:9999/v1",
            provider="openai_compatible",
            urlopen=_RecordingUrlOpen(_FakeResponse(body)),
        )

        events = tuple(client.stream(_request(tools=True)))
        turn = assemble_model_stream(events)
        calls = tuple(item for item in turn.output_items if isinstance(item, ToolCallItem))

        self.assertEqual(FinishReason.TOOL_CALLS, turn.finish_reason)
        self.assertEqual(["call-A", "call-B"], [call.call_id for call in calls])
        self.assertEqual(
            [{"path": "README.md"}, {"query": "agent"}],
            [call.arguments for call in calls],
        )
        completed = [event.item for event in events if isinstance(event, ItemCompleted)]
        self.assertEqual(tuple(completed), turn.output_items)

    def test_stream_failure_after_identity_never_publishes_completed_snapshot(self) -> None:
        """未知必需语义和缺失 DONE 都只能产生 typed failure terminal。"""
        cases = {
            "unknown_delta": _sse(
                _chunk(
                    choices=[
                        {
                            "index": 0,
                            "delta": {"content": "partial"},
                            "finish_reason": None,
                        }
                    ]
                ),
                _chunk(
                    choices=[
                        {
                            "index": 0,
                            "delta": {"audio": {"id": "opaque"}},
                            "finish_reason": None,
                        }
                    ]
                ),
            ),
            "missing_done": _sse(
                _chunk(
                    choices=[
                        {
                            "index": 0,
                            "delta": {"content": "partial"},
                            "finish_reason": None,
                        }
                    ]
                ),
                _chunk(
                    choices=[
                        {"index": 0, "delta": {}, "finish_reason": "stop"}
                    ]
                ),
                done=False,
            ),
        }
        for name, body in cases.items():
            with self.subTest(name=name):
                client = OpenAICompatibleChatClient(
                    "https://example.test/v1",
                    urlopen=_RecordingUrlOpen(_FakeResponse(body)),
                )
                events = tuple(client.stream(_request()))
                self.assertIsInstance(events[-1], StreamFailed)
                self.assertFalse(any(isinstance(event, ItemCompleted) for event in events))
                self.assertFalse(any(isinstance(event, TurnCompleted) for event in events))
                with self.assertRaises(ModelStreamFailure):
                    assemble_model_stream(events)

    def test_malformed_first_event_and_multiple_choices_are_rejected_without_retry(self) -> None:
        """identity 前的畸形数据抛安全错误，且适配器不会隐式重试。"""
        cases = {
            "malformed_json": _sse('{"id":'),
            "multiple_choices": _sse(
                _chunk(
                    choices=[
                        {"index": 0, "delta": {}, "finish_reason": None},
                        {"index": 1, "delta": {}, "finish_reason": None},
                    ]
                )
            ),
        }
        for name, body in cases.items():
            with self.subTest(name=name):
                opener = _RecordingUrlOpen(_FakeResponse(body))
                client = OpenAICompatibleChatClient(
                    "https://example.test/v1",
                    urlopen=opener,
                )
                with self.assertRaises(OpenAICompatibleClientError):
                    tuple(client.stream(_request()))
                self.assertEqual(1, opener.calls)

    def test_http_and_sse_limits_do_not_leak_api_key_or_raw_body(self) -> None:
        """transport/限额错误只暴露稳定 code，不回显凭据或 Provider 正文。"""
        secret = "api-key-do-not-log"
        raw_secret = "raw-provider-secret"
        too_large = _sse(
            _chunk(
                choices=[
                    {
                        "index": 0,
                        "delta": {"content": raw_secret * 20},
                        "finish_reason": None,
                    }
                ]
            )
        )
        opener = _RecordingUrlOpen(_FakeResponse(too_large))
        client = OpenAICompatibleChatClient(
            "https://example.test/v1",
            secret,
            max_sse_event_bytes=128,
            urlopen=opener,
        )
        with self.assertRaises(OpenAICompatibleClientError) as caught:
            tuple(client.stream(_request()))
        rendered = f"{caught.exception!r} {caught.exception} {client!r}"
        self.assertNotIn(secret, rendered)
        self.assertNotIn(raw_secret, rendered)
        self.assertEqual(1, opener.calls)

        http_error = urllib.error.HTTPError(
            "https://example.test/v1/chat/completions",
            401,
            raw_secret,
            {},
            io.BytesIO(raw_secret.encode()),
        )
        failing = _RecordingUrlOpen(error=http_error)
        client = OpenAICompatibleChatClient(
            "https://example.test/v1",
            secret,
            urlopen=failing,
        )
        with self.assertRaises(OpenAICompatibleClientError) as caught:
            tuple(client.stream(_request()))
        self.assertNotIn(secret, str(caught.exception))
        self.assertNotIn(raw_secret, str(caught.exception))
        self.assertEqual(1, failing.calls)

    def test_invalid_content_type_and_event_after_done_fail_closed(self) -> None:
        """非 SSE 响应和 DONE 后追加 data 都不能被当作合法完成。"""
        invalid_type = _RecordingUrlOpen(
            _FakeResponse(b"{}", content_type="application/json")
        )
        client = OpenAICompatibleChatClient(
            "https://example.test/v1",
            urlopen=invalid_type,
        )
        with self.assertRaises(OpenAICompatibleClientError):
            tuple(client.stream(_request()))

        body = _sse(
            _chunk(
                choices=[
                    {"index": 0, "delta": {}, "finish_reason": "stop"}
                ]
            )
        ) + _sse(
            _chunk(choices=[]),
            done=False,
        )
        client = OpenAICompatibleChatClient(
            "https://example.test/v1",
            urlopen=_RecordingUrlOpen(_FakeResponse(body)),
        )
        events = tuple(client.stream(_request()))
        self.assertIsInstance(events[-1], StreamFailed)
        self.assertFalse(any(isinstance(event, TurnCompleted) for event in events))


if __name__ == "__main__":
    unittest.main()
