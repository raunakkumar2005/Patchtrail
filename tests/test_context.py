from collections.abc import Iterator, Sequence
from pathlib import Path

from agent_cli.agent import CodingAgent
from agent_cli.context import estimate_text_tokens, estimate_tokens
from agent_cli.events import PermissionDecision, UsageUpdate
from agent_cli.types import LLMEvent, Message, ToolSpec, Usage


class CompactionLLM:
    def __init__(self) -> None:
        self.requests: list[tuple[list[Message], list[ToolSpec]]] = []

    def stream(
        self, messages: Sequence[Message], tools: Sequence[ToolSpec]
    ) -> Iterator[LLMEvent]:
        self.requests.append((list(messages), list(tools)))
        if not tools and messages[0].content.startswith("Summarize"):
            yield LLMEvent(kind="text_delta", text="Earlier user goal: learn the agent.")
        else:
            yield LLMEvent(kind="text_delta", text="Turn complete.")


class UsageLLM:
    def stream(
        self, messages: Sequence[Message], tools: Sequence[ToolSpec]
    ) -> Iterator[LLMEvent]:
        yield LLMEvent(kind="text_delta", text="Done.")
        yield LLMEvent(
            kind="usage",
            usage=Usage(prompt_tokens=17, completion_tokens=5, total_tokens=24),
        )


class RecordingSink:
    def __init__(self) -> None:
        self.events = []

    def emit(self, event) -> None:
        self.events.append(event)

    def request_permission(self, request) -> PermissionDecision:
        return PermissionDecision("deny")

    def is_cancelled(self) -> bool:
        return False


def test_token_estimate_uses_characters_divided_by_four() -> None:
    assert estimate_text_tokens("12345678") == 2
    assert estimate_tokens([Message(role="user", content="hello")]) > 0


def test_agent_uses_provider_token_metadata_for_turn_totals() -> None:
    sink = RecordingSink()
    agent = CodingAgent(UsageLLM(), event_sink=sink)

    agent.run_turn("Say hello.")

    assert agent._turn_prompt_tokens == 17
    assert agent._turn_completion_tokens == 5
    assert agent._turn_token_total == 24
    assert agent.total_tokens == 24
    assert any(
        isinstance(event, UsageUpdate)
        and event.context_tokens == 17
        and event.turn_tokens == 24
        for event in sink.events
    )


def test_compaction_summarizes_old_turns_and_keeps_system_and_recent_verbatim(
    tmp_path: Path,
) -> None:
    llm = CompactionLLM()
    agent = CodingAgent(
        llm,
        project_root=tmp_path,
        context_window_tokens=900,
        compaction_threshold=0.4,
        recent_turns_to_keep=1,
        system_prompt="You are a helpful coding assistant.",
    )
    old_user_text = "old context " * 90
    current_user_text = "latest request " * 90

    agent.run_turn(old_user_text)
    agent.run_turn(current_user_text)

    assert len(llm.requests) == 3
    assert llm.requests[1][0][0].content.startswith("Summarize")
    assert llm.requests[1][1] == []
    assert "latest request" in llm.requests[2][0][-1].content
    assert "You are a helpful coding assistant." in agent.messages[0].content
    assert "Earlier user goal: learn the agent." in agent.messages[0].content
    assert agent.messages[-2].role == "user"
    assert agent.messages[-2].content == current_user_text
    assert agent.total_tokens > 0


def test_old_tool_outputs_are_trimmed_but_recent_outputs_are_retained() -> None:
    llm = CompactionLLM()
    agent = CodingAgent(llm)
    agent.messages.extend(
        Message(role="tool", name="Read", content=str(index) * 2_000)
        for index in range(5)
    )

    agent._trim_old_tool_outputs()

    tool_messages = [message for message in agent.messages if message.role == "tool"]
    assert len(tool_messages[0].content) == 1_200
    assert tool_messages[0].content.endswith("[truncated]")
    assert len(tool_messages[1].content) == 1_200
    assert len(tool_messages[2].content) == 2_000
