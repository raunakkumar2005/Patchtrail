"""Show the terminal UI with made-up events. Needs no API key."""

from time import sleep

from rich.console import Console

from agent_cli.events import (
    Error,
    PermissionRequest,
    TextDelta,
    ToolCallFinished,
    ToolCallStarted,
    TurnFinished,
    TurnStarted,
    UsageUpdate,
)
from agent_cli.ui.renderer import RichEventRenderer
from agent_cli.ui.theme import THEMES


def main() -> None:
    renderer = RichEventRenderer(Console(highlight=False), THEMES["dark"])
    renderer.show_welcome("demo", "demo-model")
    events = [
        TurnStarted("demo"),
        TextDelta("I'll read the **README** first."),
        ToolCallStarted("1-1", "Read", {"path": "README.md"}),
        ToolCallFinished("1-1", "Read", "# Patchtrail\n\nA coding agent", "success"),
        ToolCallStarted("2-1", "Write", {"path": "hello.py"}),
        PermissionRequest(
            "p1", "Write", "hello.py", "--- /dev/null\n+++ hello.py\n+print('hello')"
        ),
        ToolCallFinished("2-1", "Write", "Wrote 14 characters to hello.py.", "success"),
        TextDelta("Done. `hello.py` now has:\n\n```python\nprint('hello')\n```"),
        UsageUpdate(1200, 1_000_000, 1500, 1200, 300),
        Error("This is what an error looks like."),
        TurnFinished("complete"),
    ]
    for event in events:
        renderer.handle(event)
        sleep(0.8)


if __name__ == "__main__":
    main()
