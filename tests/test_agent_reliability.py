import threading
import time

import httpx
import pytest

from agent_cli.agent import AgentInterrupted, CodingAgent, answer_open_tool_calls
from agent_cli.events import Error, PermissionDecision, TurnFinished
from agent_cli.gemini import GeminiClient
from agent_cli.llm import LLMError
from agent_cli.types import LLMEvent, Message, ToolCall


class Sink:
    def __init__(self) -> None:
        self.events = []
        self.cancelled = threading.Event()

    def emit(self, event) -> None:
        self.events.append(event)

    def request_permission(self, request) -> PermissionDecision:
        return PermissionDecision("deny")

    def is_cancelled(self) -> bool:
        return self.cancelled.is_set()

    def errors(self) -> list[str]:
        return [event.message for event in self.events if isinstance(event, Error)]


class ScriptedLLM:
    def __init__(self, *turns) -> None:
        self.turns = iter(turns)
        self.requests = []

    def stream(self, messages, tools):
        self.requests.append(list(messages))
        yield from next(self.turns)


def _text(text: str) -> LLMEvent:
    return LLMEvent(kind="text_delta", text=text)


def _call(name: str = "get_time") -> LLMEvent:
    return LLMEvent(kind="tool_call", tool_call=ToolCall(name, {}))


def _finish(reason: str) -> LLMEvent:
    return LLMEvent(kind="finish", finish_reason=reason)


def test_truncated_reply_is_reported(tmp_path) -> None:
    sink = Sink()
    llm = ScriptedLLM([_text("half"), _finish("MAX_TOKENS")])
    CodingAgent(llm, event_sink=sink, project_root=tmp_path).run_turn("hi")
    assert any("cut off" in message for message in sink.errors())


def test_normal_finish_is_silent(tmp_path) -> None:
    sink = Sink()
    llm = ScriptedLLM([_text("done"), _finish("STOP")])
    CodingAgent(llm, event_sink=sink, project_root=tmp_path).run_turn("hi")
    assert sink.errors() == []


def test_blocked_empty_reply_names_the_reason(tmp_path) -> None:
    llm = ScriptedLLM([_finish("SAFETY")])
    with pytest.raises(LLMError, match="SAFETY"):
        CodingAgent(llm, project_root=tmp_path).run_turn("hi")


def test_cancel_interrupts_a_stalled_request(tmp_path) -> None:
    release = threading.Event()

    class StalledLLM:
        def stream(self, messages, tools):
            release.wait(20)
            yield _text("late")

    sink = Sink()
    agent = CodingAgent(StalledLLM(), event_sink=sink, project_root=tmp_path)
    threading.Timer(0.2, sink.cancelled.set).start()
    started = time.monotonic()
    try:
        with pytest.raises(AgentInterrupted):
            agent.run_turn("hi")
    finally:
        release.set()
    assert time.monotonic() - started < 5
    assert sink.events[-1] == TurnFinished("interrupted")


def test_cancel_during_tools_answers_every_call(tmp_path) -> None:
    sink = Sink()
    agent = CodingAgent(
        ScriptedLLM([_call("cancel"), _call()]), event_sink=sink, project_root=tmp_path
    )

    def cancel(_arguments) -> str:
        sink.cancelled.set()
        return "cancelled"

    agent.tools.permission_manager = None
    agent.tools.register("cancel", "", {}, cancel)
    with pytest.raises(AgentInterrupted):
        agent.run_turn("hi")
    results = [message.content for message in agent.messages if message.role == "tool"]
    assert results == ["cancelled", "Skipped: the user interrupted this turn."]


def test_open_tool_calls_are_answered_before_the_next_turn() -> None:
    calls = (ToolCall("Read", {}), ToolCall("Glob", {}))
    messages = [
        Message("user", "q"),
        Message("assistant", "", tool_calls=calls),
        Message("tool", "ok", name="Read"),
        Message("user", "next"),
        Message("assistant", "", tool_calls=calls[:1]),
    ]
    repaired = answer_open_tool_calls(messages)
    assert [(m.role, m.name) for m in repaired] == [
        ("user", None), ("assistant", None), ("tool", "Read"), ("tool", "Glob"),
        ("user", None), ("assistant", None), ("tool", "Read"),
    ]
    assert answer_open_tool_calls(repaired) == repaired


def test_results_of_a_large_batch_reach_the_model_untrimmed(tmp_path) -> None:
    llm = ScriptedLLM(
        [_call("big") for _ in range(5)], [_text("done")]
    )
    agent = CodingAgent(llm, project_root=tmp_path)
    agent.tools.permission_manager = None
    agent.tools.register("big", "", {}, lambda _arguments: "x" * 5_000)
    agent.run_turn("hi")
    results = [m.content for m in llm.requests[1] if m.role == "tool"]
    assert [len(result) for result in results] == [5_000] * 5


def _gemini(handler, **kwargs) -> GeminiClient:
    client = GeminiClient("key", **kwargs)
    client.close()
    client._client = httpx.Client(transport=httpx.MockTransport(handler))
    return client


def test_parallel_tool_results_share_one_gemini_turn() -> None:
    client = GeminiClient("key")
    calls = (ToolCall("Read", {}), ToolCall("Glob", {}))
    contents = client._make_payload(
        [
            Message("user", "q"),
            Message("assistant", "", tool_calls=calls),
            Message("tool", "1", name="Read"),
            Message("tool", "2", name="Glob"),
            Message("user", "next"),
        ],
        [],
    )["contents"]
    client.close()
    assert [item["role"] for item in contents] == ["user", "model", "user", "user"]
    assert [p["functionResponse"]["name"] for p in contents[2]["parts"]] == [
        "Read", "Glob",
    ]


def test_dropped_connection_is_retried_then_reported(monkeypatch) -> None:
    monkeypatch.setattr("agent_cli.gemini.time.sleep", lambda _seconds: None)
    attempts = []

    def drop(request):
        attempts.append(request)
        raise httpx.RemoteProtocolError("peer closed connection")

    client = _gemini(drop, max_retries=2)
    with pytest.raises(LLMError, match="peer closed"):
        list(client.stream([Message("user", "hi")], []))
    assert len(attempts) == 3


def test_finish_and_block_reasons_are_surfaced() -> None:
    events = list(
        GeminiClient._events_from_chunk(
            {"candidates": [{"content": {}, "finishReason": "MAX_TOKENS"}]}
        )
    )
    assert events == [_finish("MAX_TOKENS")]
    with pytest.raises(LLMError, match="PROHIBITED"):
        list(
            GeminiClient._events_from_chunk(
                {
                    "usageMetadata": {"promptTokenCount": 1},
                    "promptFeedback": {"blockReason": "PROHIBITED_CONTENT"},
                }
            )
        )
