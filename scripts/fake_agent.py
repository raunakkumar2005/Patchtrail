from time import sleep

from agent_cli.events import (
    Error,
    PermissionRequest,
    TextDelta,
    ToolCallFinished,
    ToolCallStarted,
    TurnFinished,
    UsageUpdate,
)
from agent_cli.ui.renderer import PlainEventRenderer


def main() -> None:
    renderer = PlainEventRenderer()
    events = [
        TextDelta("Here is a **streamed** answer with `code`.\n\n```py"),
        TextDelta("thon\nprint('hello')\n```"),
        ToolCallStarted("demo-1", "Read", {"path": "README.md"}),
        PermissionRequest("permission-1", "Read", "README.md"),
        ToolCallFinished(
            "demo-1", "Read", "# Patchtrail", "success"
        ),
        UsageUpdate(1200, 1_000_000, 1500, 1200, 300),
        TurnFinished("complete"),
        Error("This is a demo recoverable error.", recoverable=True),
        TurnFinished("error"),
    ]
    for event in events:
        renderer.handle(event)
        sleep(0.15)


if __name__ == "__main__":
    main()
