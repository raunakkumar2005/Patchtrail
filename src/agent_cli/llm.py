import queue
import threading
from collections.abc import Callable, Iterator, Sequence
from typing import Protocol

from agent_cli.types import LLMEvent, Message, ToolSpec


class LLMError(RuntimeError):
    """Raised when a model request fails or returns an unusable response."""


class LLMCancelled(LLMError):
    """Raised when the user cancels a model request."""


class LLMClient(Protocol):
    def stream(
        self, messages: Sequence[Message], tools: Sequence[ToolSpec]
    ) -> Iterator[LLMEvent]:
        """Yield text chunks and completed tool calls for one model turn."""
        ...


def stream_with_cancel(
    llm: LLMClient,
    messages: Sequence[Message],
    tools: Sequence[ToolSpec],
    is_cancelled: Callable[[], bool],
) -> Iterator[LLMEvent]:
    """Stream events while staying responsive to cancellation.

    The request runs on a worker thread because a blocked network read cannot
    be interrupted. After cancellation the worker is abandoned and ends at its
    next event or network timeout.
    """
    results: queue.Queue[tuple[str, object]] = queue.Queue()
    stop = threading.Event()
    request_messages, request_tools = list(messages), list(tools)

    def work() -> None:
        try:
            for event in llm.stream(request_messages, request_tools):
                if stop.is_set():
                    return
                results.put(("event", event))
        except BaseException as exc:
            results.put(("error", exc))
        else:
            results.put(("end", None))

    threading.Thread(target=work, name="llm-stream", daemon=True).start()
    try:
        while True:
            if is_cancelled():
                raise LLMCancelled("Model request cancelled.")
            try:
                kind, value = results.get(timeout=0.1)
            except queue.Empty:
                continue
            if kind == "end":
                return
            if kind == "error":
                raise value  # type: ignore[misc]
            yield value  # type: ignore[misc]
    finally:
        stop.set()
