from collections.abc import Iterator, Sequence

import pytest

from agent_cli.agent import AgentLoopError, CodingAgent
from agent_cli.events import (
    Error,
    PermissionDecision,
    TextDelta,
    ToolCallFinished,
    ToolCallStarted,
    TurnFinished,
)
from agent_cli.types import LLMEvent, Message, ToolCall, ToolSpec


class FakeLLM:
    def __init__(self, turns: list[list[LLMEvent]]) -> None:
        self.turns = iter(turns)
        self.requests: list[tuple[list[Message], list[ToolSpec]]] = []

    def stream(
        self, messages: Sequence[Message], tools: Sequence[ToolSpec]
    ) -> Iterator[LLMEvent]:
        self.requests.append((list(messages), list(tools)))
        yield from next(self.turns)


class RecordingSink:
    def __init__(self) -> None:
        self.events = []

    def emit(self, event) -> None:
        self.events.append(event)

    def request_permission(self, request) -> PermissionDecision:
        return PermissionDecision("deny")

    def is_cancelled(self) -> bool:
        return False


def test_agent_executes_tool_and_sends_result_back_to_model() -> None:
    llm = FakeLLM(
        [
            [
                LLMEvent(kind="text_delta", text="Checking the time."),
                LLMEvent(
                    kind="tool_call",
                    tool_call=ToolCall(name="get_time", arguments={}),
                ),
            ],
            [LLMEvent(kind="text_delta", text="The clock returned a time.")],
        ]
    )
    sink = RecordingSink()
    agent = CodingAgent(llm, event_sink=sink)

    agent.run_turn("What time is it?")

    assert any(
        isinstance(event, TextDelta) and event.text == "Checking the time."
        for event in sink.events
    )
    assert any(
        isinstance(event, TextDelta)
        and event.text == "The clock returned a time."
        for event in sink.events
    )
    assert any(
        isinstance(event, ToolCallFinished)
        and event.tool_name == "get_time"
        and event.outcome == "success"
        for event in sink.events
    )
    assert any(
        isinstance(event, ToolCallStarted) and event.tool_name == "get_time"
        for event in sink.events
    )
    assert isinstance(sink.events[-1], TurnFinished)
    messages_seen_by_second_call = llm.requests[1][0]
    assert messages_seen_by_second_call[-2].role == "assistant"
    assert messages_seen_by_second_call[-2].tool_calls[0].name == "get_time"
    assert messages_seen_by_second_call[-1].role == "tool"
    assert messages_seen_by_second_call[-1].name == "get_time"
    assert messages_seen_by_second_call[-1].content.startswith("20")


def test_malformed_tool_arguments_are_returned_as_tool_error() -> None:
    llm = FakeLLM(
        [
            [
                LLMEvent(
                    kind="tool_call",
                    tool_call=ToolCall(name="get_time", arguments=["not", "an", "object"]),
                )
            ],
            [LLMEvent(kind="text_delta", text="I could not read the arguments.")],
        ]
    )
    agent = CodingAgent(llm)

    agent.run_turn("What time is it?")

    result_message = llm.requests[1][0][-1]
    assert result_message.content == "Error: tool arguments must be a JSON object."


def test_agent_stops_after_iteration_limit() -> None:
    loop_forever = [
        LLMEvent(
            kind="tool_call",
            tool_call=ToolCall(name="get_time", arguments={}),
        )
    ]
    llm = FakeLLM([loop_forever, loop_forever])
    sink = RecordingSink()
    agent = CodingAgent(
        llm, max_iterations=2, event_sink=sink
    )

    with pytest.raises(AgentLoopError, match="2 model iterations"):
        agent.run_turn("Keep checking the time.")

    assert len(llm.requests) == 2
    assert any(isinstance(event, Error) for event in sink.events)
    assert any(
        isinstance(event, TurnFinished) and event.outcome == "error"
        for event in sink.events
    )
