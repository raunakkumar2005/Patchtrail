import platform
import re
from urllib.parse import urlencode

from agent_cli import __version__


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


FEEDBACK_FORM = "https://github.com/raunakkumar2005/Patchtrail/issues/new"


def feedback_url() -> str:
    """Link to the feedback form with only version details filled in."""
    setup = f"{platform.system()} {platform.release()}, Python {platform.python_version()}"
    query = {"template": "feedback.yml", "version": __version__, "setup": setup}
    return f"{FEEDBACK_FORM}?{urlencode(query)}"


COMMAND_META = {
    "/help": "Show every command",
    "/oss": "Open-source tools: find an issue, plan a fix, prepare a PR",
    "/plan": "Keep a checklist: /plan add, done, or list",
    "/expand": "Show the full output of a tool, the latest by default",
    "/issues": "Show the last list of issues again",
    "/tree": "Show the project's folders and files",
    "/theme": "Change colors",
    "/clear": "Clear the screen",
    "/feedback": "Tell the maintainer what worked and what did not",
    "/exit": "Save the session and exit",
}

# Completed in this order after the command. A trailing space means the command
# needs something typed after it.
SUBCOMMAND_META = {
    "/oss": {
        "issues ": "owner/repo - find beginner-friendly issues",
        "analyze": "See how this project takes contributions",
        "map": "See which files to read first",
        "history": "See which files change most, and together",
        "plan ": "Issue number, link, or text - find the files it is about",
        "summarize": "Explain the code with Gemini (uses your quota)",
        "pr-prep": "Run the project's checks and draft a pull request",
    },
    "/plan": {
        "add ": "Add a task",
        "done ": "Mark a task finished, by number",
        "list": "Show the checklist",
    },
    "/theme": {
        "dark": "", "light": "", "high-contrast": "", "colorblind-safe": "",
    },
}

# What each tool is called where the user sees it, and what it is doing.
COMMAND_NAMES = {
    "OSSAnalyze": "/oss analyze",
    "OSSMap": "/oss map",
    "OSSHistory": "/oss history",
    "OSSIssues": "/oss issues",
    "OSSSummarize": "/oss summarize",
    "OSSPlan": "/oss plan",
    "OSSPRPrep": "/oss pr-prep",
}
COMMAND_ACTIVITY = {
    "OSSAnalyze": "Reading contribution guidelines",
    "OSSMap": "Indexing source files",
    "OSSHistory": "Reading Git history",
    "OSSIssues": "Looking for issues on GitHub",
    "OSSSummarize": "Summarizing files",
    "OSSPlan": "Finding related files",
    "OSSPRPrep": "Running the project's checks",
}
# Commands that stop part-way when the user presses Esc.
STOPPABLE_COMMANDS = {"OSSSummarize", "OSSPRPrep"}

HELP_MARKDOWN = """\
**Contribute to open source**

- `/oss issues owner/repo` finds beginner-friendly issues.
- `/oss analyze` shows how this project takes contributions.
- `/oss map` shows which files to read first.
- `/oss history [count]` shows which files change most, and together.
- `/oss plan <issue>` creates a local branch and finds the files an issue is
  about. Give it a number, `owner/repo#number`, a link, or the issue's text.
- `/oss summarize [count]` explains the code with Gemini and uses your quota.
- `/oss pr-prep` runs the project's checks and drafts a pull request. It never
  publishes anything.

**While you work**

- `/plan add <task>`, `/plan done <number>`, `/plan list` keep a checklist.
- `/expand [id]` shows the full output of a tool, the latest by default.
- `/issues` shows the last list of issues again.
- `/tree` shows the project's folders and files.
- `/theme <name>` changes colors: `dark`, `light`, `high-contrast`, or
  `colorblind-safe`.
- `/feedback` opens a short form on GitHub. Nothing is sent until you submit it.
- `/clear` clears the screen. `/exit` saves the session and exits.

**Keys**

- **Enter** sends. **Ctrl+J** or **Alt+Enter** adds a line.
- **Esc** or **Ctrl+C** stops a reply. **Ctrl+D** exits.
- **Up** and **Down** bring back earlier messages. **Tab** completes commands.
- When asked for permission: `y` allows once, `a` allows the same action for the
  rest of the session, `n` says no.
"""
