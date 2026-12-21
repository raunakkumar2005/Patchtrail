from collections.abc import Iterator, Sequence
from typing import Protocol

from agent_cli.types import LLMEvent, Message, ToolSpec


class LLMError(RuntimeError):
    """Raised when a model request fails or returns an unusable response."""


class LLMClient(Protocol):
    def stream(
        self, messages: Sequence[Message], tools: Sequence[ToolSpec]
    ) -> Iterator[LLMEvent]:
        """Yield text chunks and completed tool calls for one model turn."""
        ...
