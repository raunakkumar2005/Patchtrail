import re


class CommandUsageError(ValueError):
    """Raised when a slash command is not written correctly."""


OSS_USAGE = (
    "Usage: /oss analyze | map | history [count] | issues owner/repo | "
    "summarize [count] | plan <issue> | pr-prep"
)


def parse_oss_command(text: str) -> tuple[str, dict[str, object]]:
    """Turn an `/oss` command into a tool name and its arguments.

    The text is not shell-split, so issue titles may contain quotes and
    apostrophes.
    """
    match = re.fullmatch(r"/oss\s+(\S+)(?:\s+(.+))?", text.strip(), re.I | re.S)
    if match is None:
        raise CommandUsageError(OSS_USAGE)
    action, rest = match[1].casefold(), (match[2] or "").strip()
    simple = {"analyze": "OSSAnalyze", "map": "OSSMap", "pr-prep": "OSSPRPrep"}
    counted = {
        "history": ("OSSHistory", "sample_size"),
        "summarize": ("OSSSummarize", "max_files"),
    }
    if action in simple and not rest:
        return simple[action], {}
    if action in counted:
        name, argument = counted[action]
        if not rest:
            return name, {}
        if rest.isdecimal():
            return name, {argument: int(rest)}
        raise CommandUsageError(f"Usage: /oss {action} [<count>]")
    if action == "issues":
        parts = rest.split("/")
        if len(parts) != 2 or not all(parts):
            raise CommandUsageError("Usage: /oss issues owner/repo")
        return "OSSIssues", {"owner": parts[0], "repository": parts[1]}
    if action == "plan":
        if not rest:
            raise CommandUsageError(
                "Usage: /oss plan <issue number, owner/repo#number, URL, or text>"
            )
        return "OSSPlan", {"issue": rest}
    raise CommandUsageError(OSS_USAGE)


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
- `/oss plan <issue>` — create or reuse a local branch and draft a plan. Takes a
  number, `owner/repo#number`, an issue URL, or pasted text.
- `/oss pr-prep` — run checklist commands and draft commit/PR text without publishing.
- `/exit` or `/quit` — exit.

Enter inserts a newline in multiline input; **Esc, then Enter** submits it.
During a model turn, **Esc** or **Ctrl+C** interrupts. During permission
requests, press `y`, `a`, or `n`.
"""
