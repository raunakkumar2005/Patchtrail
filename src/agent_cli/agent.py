import json
from collections.abc import Iterator, Sequence
from dataclasses import replace
from pathlib import Path

from agent_cli.context import (
    estimate_text_tokens,
    estimate_tokens,
    group_conversation_turns,
    render_turns,
)
from agent_cli.events import (
    AgentEvent,
    Error,
    EventSink,
    NullEventSink,
    TextDelta,
    ToolCallFinished,
    ToolCallStarted,
    TurnFinished,
    TurnStarted,
    UsageUpdate,
)
from agent_cli.llm import LLMCancelled, LLMClient, LLMError, stream_with_cancel
from agent_cli.permissions import PermissionManager
from agent_cli.prompt import BASE_INSTRUCTIONS
from agent_cli.sessions import SessionStore, SessionStoreError
from agent_cli.tools import ToolExecution, ToolRegistry, truncate_output
from agent_cli.types import LLMEvent, Message, ToolCall, ToolSpec, Usage


DEFAULT_MAX_ITERATIONS = 50
FINISH_NOTICES = {
    "MAX_TOKENS": "The reply was cut off at the model's output limit; ask it to continue.",
    "MALFORMED_FUNCTION_CALL": "The model produced an invalid tool call; try again.",
}


class AgentLoopError(RuntimeError):
    """Raised when an agent turn cannot finish safely."""


class AgentInterrupted(AgentLoopError):
    """Raised when the UI requests cancellation of an active turn."""


class CodingAgent:
    def __init__(
        self,
        llm: LLMClient,
        *,
        max_iterations: int = DEFAULT_MAX_ITERATIONS,
        project_root: Path | None = None,
        tool_registry: ToolRegistry | None = None,
        event_sink: EventSink | None = None,
        context_window_tokens: int = 1_000_000,
        compaction_threshold: float = 0.8,
        recent_turns_to_keep: int = 4,
        system_prompt: str | None = None,
        messages: list[Message] | None = None,
        session_store: SessionStore | None = None,
        session_id: str | None = None,
    ) -> None:
        if max_iterations < 1:
            raise ValueError("max_iterations must be at least 1.")
        if context_window_tokens < 1:
            raise ValueError("context_window_tokens must be at least 1.")
        if not 0 < compaction_threshold < 1:
            raise ValueError("compaction_threshold must be between 0 and 1.")
        if recent_turns_to_keep < 1:
            raise ValueError("recent_turns_to_keep must be at least 1.")
        self.llm = llm
        self.max_iterations = max_iterations
        self.event_sink = event_sink or NullEventSink()
        self.context_window_tokens = context_window_tokens
        self.compaction_threshold = compaction_threshold
        self.recent_turns_to_keep = recent_turns_to_keep
        self._last_prompt_tokens: int | None = None
        self._turn_prompt_tokens = 0
        self._turn_completion_tokens = 0
        self._turn_token_total = 0
        self.total_tokens = 0
        if (session_store is None) != (session_id is None):
            raise ValueError("session_store and session_id must be provided together.")
        root = (project_root or Path.cwd()).resolve()
        self.tools = tool_registry or ToolRegistry(
            root,
            permission_manager=PermissionManager(
                root,
                permission_resolver=self.event_sink.request_permission,
            ),
        )
        self.tools.is_cancelled = self.event_sink.is_cancelled
        if messages is not None:
            if not messages or messages[0].role != "system":
                raise ValueError("Restored conversation must start with a system message.")
            self.messages = list(messages)
        else:
            self.messages = [
                Message(
                    role="system",
                    content=system_prompt or BASE_INSTRUCTIONS,
                )
            ]
        self.session_store = session_store
        self.session_id = session_id
        self._persist()

    def run_turn(self, user_text: str) -> None:
        try:
            self._run_turn(user_text)
        except AgentInterrupted as exc:
            self._emit(Error(str(exc)))
            self._emit(TurnFinished("interrupted"))
            raise
        except LLMCancelled as exc:
            interrupted = AgentInterrupted("Turn interrupted.")
            self._emit(Error(str(interrupted)))
            self._emit(TurnFinished("interrupted"))
            raise interrupted from exc
        except (AgentLoopError, LLMError, SessionStoreError) as exc:
            self._emit(Error(str(exc)))
            self._emit(TurnFinished("error"))
            raise

    def record_external_usage(
        self,
        prompt_tokens: int,
        completion_tokens: int,
        total_tokens: int | None = None,
    ) -> None:
        prompt_tokens = max(0, prompt_tokens)
        completion_tokens = max(0, completion_tokens)
        measured_total = (
            max(0, total_tokens)
            if total_tokens is not None
            else prompt_tokens + completion_tokens
        )
        self._turn_prompt_tokens += prompt_tokens
        self._turn_completion_tokens += completion_tokens
        self._turn_token_total += measured_total
        self.total_tokens += measured_total
        self._last_prompt_tokens = (
            self._last_prompt_tokens + prompt_tokens
            if self._last_prompt_tokens is not None
            else prompt_tokens
        )
        self._emit_context_status()

    def _run_turn(self, user_text: str) -> None:
        self._emit(TurnStarted(user_text))
        self.messages = answer_open_tool_calls(self.messages)
        self.messages.append(Message(role="user", content=user_text))
        self._persist()
        tool_specs = self.tools.specs()
        self._turn_prompt_tokens = 0
        self._turn_completion_tokens = 0
        self._turn_token_total = 0

        for iteration_index in range(self.max_iterations):
            self._check_cancelled()
            self._maybe_compact(tool_specs)
            prompt_estimate = estimate_tokens(self.messages, tool_specs)
            assistant_text: list[str] = []
            tool_calls: list[ToolCall] = []
            usage: Usage | None = None
            saw_response = False
            finish_reason: str | None = None

            for event in self._stream(self.messages, tool_specs):
                if event.kind == "text_delta":
                    saw_response = True
                    assistant_text.append(event.text)
                    self._emit(TextDelta(event.text))
                elif event.kind == "tool_call":
                    if event.tool_call is None:
                        raise LLMError("Model emitted an empty tool-call event.")
                    saw_response = True
                    tool_calls.append(event.tool_call)
                elif event.kind == "usage":
                    usage = event.usage
                elif event.kind == "finish":
                    finish_reason = event.finish_reason
                else:
                    raise LLMError(f"Unknown model event kind: {event.kind}")

            if not saw_response:
                raise LLMError(
                    self._finish_notice(finish_reason)
                    or "Model returned no text or tool calls."
                )

            self._record_usage(
                tool_specs,
                "".join(assistant_text),
                tool_calls,
                usage,
                prompt_estimate,
                update_context=True,
            )
            self._emit_context_status()
            self.messages.append(
                Message(
                    role="assistant",
                    content="".join(assistant_text),
                    tool_calls=tuple(tool_calls),
                )
            )
            self._persist()
            notice = self._finish_notice(finish_reason)
            if notice:
                self._emit(Error(notice))
            if not tool_calls:
                self._emit(TurnFinished("complete"))
                return

            for call_index, call in enumerate(tool_calls, start=1):
                call_id = f"{iteration_index + 1}-{call_index}"
                self._emit(
                    ToolCallStarted(
                        call_id=call_id,
                        tool_name=call.name,
                        arguments=call.arguments,
                    )
                )
                execution = (
                    ToolExecution("Skipped: the user interrupted this turn.", "denied")
                    if self.event_sink.is_cancelled()
                    else self.tools.execute_with_status(call.name, call.arguments)
                )
                result = execution.result
                self._emit(
                    ToolCallFinished(
                        call_id=call_id,
                        tool_name=call.name,
                        result=result,
                        outcome=execution.outcome,
                    )
                )
                self.messages.append(
                    Message(role="tool", name=call.name, content=result)
                )
                self._persist()
            # Never trim results the model has not seen yet.
            self._trim_old_tool_outputs(keep=max(3, len(tool_calls)))
            self._persist()

        raise AgentLoopError(
            f"Stopped after {self.max_iterations} model iterations; "
            "the model kept requesting tools. Send another message to continue, "
            "or raise --max-iterations."
        )

    def _stream(
        self, messages: Sequence[Message], tools: Sequence[ToolSpec]
    ) -> Iterator[LLMEvent]:
        return stream_with_cancel(
            self.llm, messages, tools, self.event_sink.is_cancelled
        )

    @staticmethod
    def _finish_notice(reason: str | None) -> str | None:
        if reason in {None, "STOP", "FINISH_REASON_UNSPECIFIED"}:
            return None
        return FINISH_NOTICES.get(
            str(reason), f"The model stopped early (reason: {reason})."
        )

    def _record_usage(
        self,
        tools: list[ToolSpec],
        response_text: str,
        tool_calls: list[ToolCall],
        usage: Usage | None,
        prompt_estimate: int,
        *,
        update_context: bool,
    ) -> None:
        prompt_tokens = (
            usage.prompt_tokens
            if usage is not None and usage.prompt_tokens is not None
            else prompt_estimate
        )
        completion_tokens = (
            usage.completion_tokens
            if usage is not None and usage.completion_tokens is not None
            else None
        )
        if (
            completion_tokens is None
            and usage is not None
            and usage.total_tokens is not None
        ):
            completion_tokens = max(0, usage.total_tokens - prompt_tokens)
        if completion_tokens is None:
            calls_text = json.dumps(
                [
                    {"name": call.name, "arguments": call.arguments}
                    for call in tool_calls
                ],
                ensure_ascii=False,
            )
            completion_tokens = estimate_text_tokens(response_text + calls_text)
        self._turn_prompt_tokens += prompt_tokens
        self._turn_completion_tokens += completion_tokens
        call_total = (
            usage.total_tokens
            if usage is not None and usage.total_tokens is not None
            else prompt_tokens + completion_tokens
        )
        self._turn_token_total += call_total
        self.total_tokens += call_total
        if update_context:
            self._last_prompt_tokens = prompt_tokens

    def _emit_context_status(self) -> None:
        context_tokens = self._last_prompt_tokens or 0
        self._emit(
            UsageUpdate(
                context_tokens=context_tokens,
                context_limit=self.context_window_tokens,
                turn_tokens=self._turn_token_total,
                prompt_tokens=self._turn_prompt_tokens,
                response_tokens=self._turn_completion_tokens,
            )
        )

    def _maybe_compact(self, tool_specs: list[ToolSpec]) -> None:
        estimated = estimate_tokens(self.messages, tool_specs)
        current = max(estimated, self._last_prompt_tokens or 0)
        if current <= self.context_window_tokens * self.compaction_threshold:
            return

        turns = group_conversation_turns(self.messages)
        older_turn_count = len(turns) - self.recent_turns_to_keep
        if older_turn_count <= 0:
            if current >= self.context_window_tokens:
                raise AgentLoopError(
                    "Context is at or above the configured limit, but there are no "
                    "older turns available to compact."
                )
            return

        older_turns = turns[:older_turn_count]
        recent_turns = turns[older_turn_count:]
        summary = self._summarize_older_turns(older_turns)
        system_messages = [message for message in self.messages if message.role == "system"]
        if not system_messages:
            raise AgentLoopError("Cannot compact context without a system message.")
        base_system = system_messages[0]
        compacted_system = replace(
            base_system,
            content=(
                f"{base_system.content}\n\n"
                "Summary of earlier conversation (model-generated):\n"
                f"{summary}"
            ),
        )
        additional_system_messages = system_messages[1:]
        self.messages = [
            compacted_system,
            *additional_system_messages,
            *(message for turn in recent_turns for message in turn),
        ]
        self._persist()
        self._last_prompt_tokens = None
        if estimate_tokens(self.messages, tool_specs) >= self.context_window_tokens:
            raise AgentLoopError(
                "Compaction completed, but the remaining recent context still "
                "exceeds the configured context window."
            )

    def _summarize_older_turns(self, turns: list[list[Message]]) -> str:
        older_messages = [message for turn in turns for message in turn]
        summary_request = [
            Message(
                role="system",
                content=(
                    "Summarize the earlier conversation for a coding assistant. "
                    "Preserve user goals, decisions, constraints, file names, "
                    "important tool findings, and unresolved work. Be concise and "
                    "do not invent facts."
                ),
            ),
            Message(role="user", content=render_turns(older_messages)),
        ]
        prompt_estimate = estimate_tokens(summary_request)
        text: list[str] = []
        usage: Usage | None = None
        for event in self._stream(summary_request, []):
            if event.kind == "text_delta":
                text.append(event.text)
            elif event.kind == "usage":
                usage = event.usage
            elif event.kind == "finish":
                continue
            elif event.kind == "tool_call":
                raise LLMError("Context summarization unexpectedly requested a tool.")
            else:
                raise LLMError(f"Unknown model event kind: {event.kind}")
        summary = "".join(text).strip()
        if not summary:
            raise LLMError("Model returned an empty context summary.")
        self._record_usage(
            [],
            summary,
            [],
            usage,
            prompt_estimate,
            update_context=False,
        )
        return summary

    def _trim_old_tool_outputs(self, keep: int = 3) -> None:
        tool_message_indices = [
            index
            for index, message in enumerate(self.messages)
            if message.role == "tool"
        ]
        for index in tool_message_indices[:-keep]:
            message = self.messages[index]
            self.messages[index] = replace(
                message, content=truncate_output(message.content, 1_200)
            )

    def _persist(self) -> None:
        if self.session_store is not None and self.session_id is not None:
            self.session_store.save(self.session_id, self.messages)

    def _emit(self, event: AgentEvent) -> None:
        self.event_sink.emit(event)

    def _check_cancelled(self) -> None:
        if self.event_sink.is_cancelled():
            raise AgentInterrupted("Turn interrupted.")


def answer_open_tool_calls(messages: list[Message]) -> list[Message]:
    """Give every tool call a result, since providers reject unanswered calls.

    A turn killed while a tool was running (Ctrl+C, a crash) leaves calls
    without results in the history or in a resumed session.
    """
    repaired: list[Message] = []
    pending: list[ToolCall] = []

    def close() -> None:
        repaired.extend(
            Message(role="tool", name=call.name, content="Interrupted: no result.")
            for call in pending
        )
        pending.clear()

    for message in messages:
        if message.role == "tool" and pending:
            pending.pop(0)
        elif message.role != "tool":
            close()
            pending.extend(message.tool_calls)
        repaired.append(message)
    close()
    return repaired
