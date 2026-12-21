from dataclasses import dataclass
from typing import Literal, Protocol, TypeAlias


ToolOutcome = Literal["success", "error", "denied"]
TurnOutcome = Literal["complete", "error", "interrupted"]
PermissionChoice = Literal["allow_once", "allow_session", "deny"]


@dataclass(frozen=True)
class TextDelta:
    text: str


@dataclass(frozen=True)
class TurnStarted:
    user_text: str


@dataclass(frozen=True)
class ToolCallStarted:
    call_id: str
    tool_name: str
    arguments: object


@dataclass(frozen=True)
class ToolCallFinished:
    call_id: str
    tool_name: str
    result: str
    outcome: ToolOutcome


@dataclass(frozen=True)
class PermissionRequest:
    request_id: str
    tool_name: str
    resource: str
    preview: str = ""


@dataclass(frozen=True)
class PermissionDecision:
    choice: PermissionChoice


@dataclass(frozen=True)
class UsageUpdate:
    context_tokens: int
    context_limit: int
    turn_tokens: int
    prompt_tokens: int
    response_tokens: int


@dataclass(frozen=True)
class Error:
    message: str
    recoverable: bool = True


@dataclass(frozen=True)
class TurnFinished:
    outcome: TurnOutcome


AgentEvent: TypeAlias = (
    TurnStarted
    | TextDelta
    | ToolCallStarted
    | ToolCallFinished
    | PermissionRequest
    | UsageUpdate
    | Error
    | TurnFinished
)


class EventSink(Protocol):
    def emit(self, event: AgentEvent) -> None:
        """Receive a typed event from the agent."""
        ...

    def request_permission(self, request: PermissionRequest) -> PermissionDecision:
        """Publish a permission request and synchronously return its decision."""
        ...

    def is_cancelled(self) -> bool:
        """Return whether the current turn has been interrupted."""
        ...


class NullEventSink:
    def emit(self, event: AgentEvent) -> None:
        pass

    def request_permission(self, request: PermissionRequest) -> PermissionDecision:
        return PermissionDecision("deny")

    def is_cancelled(self) -> bool:
        return False
