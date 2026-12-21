COMMAND_META = {
    "/help": "Show terminal UI commands",
    "/clear": "Clear visible terminal output",
    "/expand": "Expand a tool result: /expand <call-id>",
    "/plan": "Manage the local plan: /plan add|done|list",
    "/tree": "Show a bounded repository tree",
    "/issues": "Show the ranked-issues table widget",
    "/theme": "Select a saved theme: /theme <name>",
    "/oss": "Open-source tools: /oss analyze|map|history|issues|summarize|plan|pr-prep",
    "/exit": "Exit the agent",
    "/quit": "Exit the agent",
}

HELP_MARKDOWN = """\
# Terminal commands

- `/help` — show this help.
- `/clear` — clear visible terminal output.
- `/expand <call-id>` — display a full tool result.
- `/plan add <task>` — add a local checklist item.
- `/plan done <id>` — mark a plan item complete.
- `/plan list` — show the checklist.
- `/tree` — display a bounded project tree.
- `/issues` — display the ranked-issues table widget.
- `/theme <dark|light|high-contrast|colorblind-safe>` — save and apply a theme.
- `/oss analyze` — inspect contribution guidance, CI commands, and commit style.
- `/oss map` — show the repository module map and reading order.
- `/oss history [<count>]` — show hotspots, ownership, and coupled files.
- `/oss issues <owner/repo>` — rank beginner-friendly open issues.
- `/oss summarize [<count>]` — summarize modules with the model, with cache and progress.
- `/oss plan <issue>` — create a local branch and draft an implementation plan.
- `/oss pr-prep` — run checklist commands and draft commit/PR text without publishing.
- `/exit` or `/quit` — exit.

Enter inserts a newline in multiline input; **Esc, then Enter** submits it.
During a model turn, **Esc** or **Ctrl+C** interrupts. During permission
requests, press `y`, `a`, or `n`.
"""
