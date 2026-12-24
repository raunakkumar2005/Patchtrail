import json
import sys
import threading
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import TextIO

from rich import box
from rich.console import Console, ConsoleOptions, Group, RenderableType, RenderResult
from rich.live import Live
from rich.markdown import Markdown
from rich.padding import Padding
from rich.panel import Panel
from rich.segment import Segment
from rich.spinner import Spinner
from rich.style import Style
from rich.table import Table
from rich.text import Text

from agent_cli.events import (
    AgentEvent,
    Error,
    PermissionRequest,
    TextDelta,
    ToolCallFinished,
    ToolCallStarted,
    TurnFinished,
    TurnStarted,
    UsageUpdate,
)
from agent_cli.oss.contribution import (
    ContributionChecklist,
    checklist_to_dict,
)
from agent_cli.oss.retrieval import TERMS_REASON
from agent_cli.sessions import SessionInfo
from agent_cli.ui.commands import COMMAND_NAMES
from agent_cli.ui.theme import ThemePalette
from agent_cli.ui.widgets.plan import PlanWidget
from agent_cli.ui.widgets.repo_tree import RepositoryTreeWidget

MAX_DIFF_LINES = 200
MAX_ISSUES_SHOWN = 10


def context_percent(usage: UsageUpdate) -> str:
    if not usage.context_limit:
        return "0%"
    ratio = min(1.0, usage.context_tokens / usage.context_limit)
    return "<1%" if 0 < ratio < 0.01 else f"{ratio:.0%}"


def _command_status(item: Mapping[str, object]) -> str:
    status = str(item.get("status"))
    if status == "failed":
        return f"failed, exit {item.get('exit_code')}"
    return f"skipped: {item.get('note')}" if status == "skipped" else status


def _output_tail(item: Mapping[str, object], lines: int = 20) -> str:
    return "\n".join(str(item.get("output", "")).splitlines()[-lines:])


class ToolCallView:
    def __init__(
        self,
        call_id: str,
        tool_name: str,
        arguments: object,
        result: str = "",
        outcome: str = "pending",
    ) -> None:
        self.call_id = call_id
        self.tool_name = tool_name
        self.arguments = arguments
        self.result = result
        self.outcome = outcome


class PlainEventRenderer:
    def __init__(
        self,
        *,
        output: TextIO | None = None,
        error_output: TextIO | None = None,
    ) -> None:
        self.output = output if output is not None else sys.stdout
        self.error_output = error_output if error_output is not None else sys.stderr

    def handle(self, event: AgentEvent) -> None:
        if isinstance(event, TextDelta):
            print(event.text, end="", file=self.output, flush=True)
        elif isinstance(event, ToolCallStarted):
            print(
                f"[tool pending] {event.tool_name}",
                file=self.error_output,
                flush=True,
            )
        elif isinstance(event, ToolCallFinished):
            print(
                f"[tool {event.outcome}] {event.tool_name}: {event.result}",
                file=self.error_output,
                flush=True,
            )
        elif isinstance(event, PermissionRequest):
            print(
                f"\nPermission required: {event.tool_name} -> {event.resource}",
                file=self.error_output,
            )
            if event.preview:
                print(event.preview, file=self.error_output)
        elif isinstance(event, UsageUpdate):
            percentage = (
                event.context_tokens / event.context_limit * 100
                if event.context_limit
                else 0
            )
            print(
                f"[context ~{event.context_tokens:,}/{event.context_limit:,} "
                f"tokens ({percentage:.1f}%) | turn ~{event.turn_tokens:,} "
                f"(prompt ~{event.prompt_tokens:,}, response "
                f"~{event.response_tokens:,})]",
                file=self.error_output,
                flush=True,
            )
        elif isinstance(event, Error):
            print(f"\nError: {event.message}", file=self.error_output, flush=True)
        elif isinstance(event, TurnFinished):
            if event.outcome == "complete":
                print(file=self.output)

    @contextmanager
    def working(self, label: str, *, can_stop: bool = False) -> Iterator[None]:
        print(f"{label}...", file=self.error_output, flush=True)
        yield

    def show_message(self, message: str) -> None:
        print(message, file=self.output, flush=True)

    def show_welcome(self, session_id: str) -> None:
        print(
            f"Patchtrail | session {session_id} "
            "(type /exit to quit; use --resume to continue later)",
            file=self.output,
        )

    def show_sessions(
        self, project_root: str, sessions: list[SessionInfo]
    ) -> None:
        if not sessions:
            print("No saved sessions.", file=self.output)
            return
        print(f"Sessions in {project_root}:", file=self.output)
        for session in sessions:
            updated = session.updated_at.astimezone().strftime("%Y-%m-%d %H:%M")
            print(
                f"{session.session_id}  {updated}  "
                f"{session.message_count} messages  {session.preview}",
                file=self.output,
            )

    def show_system_prompt(self, prompt: str) -> None:
        print("\n--- Assembled system prompt ---", file=self.output)
        print(prompt, file=self.output)
        print("--- End system prompt ---", file=self.output)

    def show_contribution_checklist(
        self, checklist: ContributionChecklist
    ) -> None:
        print(checklist.summary, file=self.output)
        if checklist.ai_policy.warning:
            print(
                f"WARNING: {checklist.ai_policy.summary}",
                file=self.error_output,
            )
        print(
            json.dumps(checklist_to_dict(checklist), indent=2, ensure_ascii=False),
            file=self.output,
        )

    def show_repo_map(self, payload: dict[str, object]) -> None:
        repository = payload.get("repository", "")
        modules = payload.get("modules", [])
        order = payload.get("reading_order", [])
        print(f"Repository map: {repository}", file=self.output)
        print("Start here:", file=self.output)
        if isinstance(order, list):
            for path in order[:20]:
                print(f"- {path}", file=self.output)
        print(f"Indexed modules: {len(modules) if isinstance(modules, list) else 0}", file=self.output)
        print(json.dumps(payload, indent=2, ensure_ascii=False), file=self.output)

    def show_history(self, payload: dict[str, object]) -> None:
        print(
            f"History: {payload.get('repository', '')} "
            f"({payload.get('commits_sampled', 0)} commits)",
            file=self.output,
        )
        hotspots = payload.get("hotspots", [])
        if isinstance(hotspots, list):
            for item in hotspots[:20]:
                if isinstance(item, dict):
                    print(
                        f"{item.get('path')}: {item.get('commits')} commits, "
                        f"{item.get('churn')} churn",
                        file=self.output,
                    )
        warnings = payload.get("warnings", [])
        if isinstance(warnings, list):
            for warning in warnings:
                print(f"Warning: {warning}", file=self.error_output)

    def show_summaries(self, payload: dict[str, object]) -> None:
        repository = payload.get("repository")
        if isinstance(repository, dict):
                print(
                    f"Repository summary: {repository.get('summary', '')}",
                    file=self.output,
                )
        files = payload.get("files", [])
        if isinstance(files, list):
                print(f"File summaries: {len(files)}", file=self.output)
                for item in files[:20]:
                    if isinstance(item, dict):
                        print(
                            f"{item.get('path')}: {item.get('summary', '')}",
                            file=self.output,
                        )

    def show_oss_plan(self, payload: dict[str, object]) -> None:
        print(f"Plan branch: {payload.get('branch', '')}", file=self.output)
        print("Approach:", file=self.output)
        for item in payload.get("approach", []):
            print(f"- {item}", file=self.output)
        print("Relevant files:", file=self.output)
        for item in payload.get("relevant_files", []):
            if isinstance(item, dict):
                print(
                        f"- {item.get('path')}: {item.get('reason', '')}",
                        file=self.output,
                )

    def show_pr_prep(self, payload: dict[str, object]) -> None:
        print(f"PR prep branch: {payload.get('branch', '')}", file=self.output)
        print(
            f"Commit draft: {payload.get('commit_message', '')}",
            file=self.output,
        )
        print("Commands:", file=self.output)
        for item in payload.get("commands", []):
            if isinstance(item, dict):
                print(
                    f"- [{_command_status(item)}] {item.get('command')}",
                    file=self.output,
                )
                if item.get("status") == "failed":
                    print(_output_tail(item), file=self.output)
        print("PR draft:", file=self.output)
        print(str(payload.get("pr_draft", "")), file=self.output)
        print("Checklist:", file=self.output)
        for entry in payload.get("checklist", []):
            print(f"- {entry}", file=self.output)

    def show_ranked_issues(self, payload: dict[str, object] | None = None) -> None:
        if payload is None:
            print("No ranked issue data yet.", file=self.output)
            return
        issues = payload.get("issues", [])
        if not isinstance(issues, list):
            print("No ranked issues.", file=self.output)
            return
        for issue in issues:
            if not isinstance(issue, dict):
                continue
            score = issue.get("score", {})
            claim_status = issue.get("claim_status", "unknown")
            print(
                f"{issue.get('number')}: {issue.get('title')} "
                f"[{score.get('total') if isinstance(score, dict) else '-'}] "
                f"{claim_status}",
                file=self.output,
            )
        if payload.get("notice"):
            print(payload["notice"], file=self.error_output)
        if payload.get("from_cache"):
            print(
                f"Showing cache; stale={payload.get('stale')}; "
                f"rate remaining={payload.get('rate_limit_remaining')}",
                file=self.error_output,
            )

    def show_goodbye(self) -> None:
        print("Goodbye.", file=self.output)


class _Tail:
    """Show only the last lines of a renderable, so streaming text stays in view."""

    def __init__(self, renderable: RenderableType, max_lines: int) -> None:
        self.renderable = renderable
        self.max_lines = max(1, max_lines)

    def __rich_console__(
        self, console: Console, options: ConsoleOptions
    ) -> RenderResult:
        options = options.update(height=None)
        for line in console.render_lines(self.renderable, options)[-self.max_lines :]:
            yield from line
            yield Segment.line()


class RichEventRenderer:
    """Print a permanent transcript above one temporary status line.

    Finished text, tool results, and permission requests go straight to the
    terminal's scrollback in the order they happened. Only work in progress is
    drawn in the live area, which is erased when it ends.
    """

    def __init__(
        self,
        console: Console,
        palette: ThemePalette,
        *,
        unicode: bool = True,
        project_root: Path | None = None,
    ) -> None:
        self.console = console
        self.palette = palette
        self.unicode = unicode
        self.project_root = project_root
        self.console.push_theme(palette.rich_theme())
        self.live: Live | None = None
        # Every write goes through this lock. Rich's own refresh thread does not
        # wait for prints, and the two could overlap and erase finished lines.
        self._lock = threading.RLock()
        self._spinner = Spinner("dots" if unicode else "line", style="agent.accent")
        self._activity = ""
        self._can_stop = True
        self._answer = ""
        self._started_at = 0.0
        self._last_block = ""
        self._tools: dict[str, ToolCallView] = {}
        self._pending_permission: PermissionRequest | None = None
        self._usage: UsageUpdate | None = None
        self._issues: dict[str, object] | None = None
        self.plan = PlanWidget()
        self.repository_tree = RepositoryTreeWidget()

    # Turn events

    def handle(self, event: AgentEvent) -> None:
        with self._lock:
            self._handle(event)

    def _handle(self, event: AgentEvent) -> None:
        if isinstance(event, TurnStarted):
            self._tools = {}
            self._usage = None
            self._start_live("Thinking")
        elif isinstance(event, TextDelta):
            if self.live is None:
                self.console.print(Text(event.text), end="")
            else:
                self._activity = "Writing"
                self._answer += event.text
        elif isinstance(event, ToolCallStarted):
            self._commit_answer()
            view = ToolCallView(event.call_id, event.tool_name, event.arguments)
            self._tools[event.call_id] = view
            argument = self._key_argument(event.arguments)
            self._activity = f"Running {event.tool_name} {argument}".rstrip()
        elif isinstance(event, ToolCallFinished):
            self._pending_permission = None
            view = self._tools.setdefault(
                event.call_id, ToolCallView(event.call_id, event.tool_name, {})
            )
            view.result = event.result
            view.outcome = event.outcome
            self._print_tool(view)
            self._activity = "Thinking"
        elif isinstance(event, PermissionRequest):
            self._commit_answer()
            self._print_permission_request(event)
            self._pending_permission = event
            if self.live is None:
                self.console.print(self._permission_question())
        elif isinstance(event, UsageUpdate):
            self._usage = event
        elif isinstance(event, Error):
            self._commit_answer()
            self._print_error(event.message)
        elif isinstance(event, TurnFinished):
            self._commit_answer()
            self._stop_live()
            if event.outcome == "complete" and self._usage is not None:
                self._print_block("footer", self._footer(self._usage))

    def permission_answered(self) -> None:
        self._pending_permission = None

    def set_activity(self, label: str) -> None:
        self._activity = label

    @contextmanager
    def working(self, label: str, *, can_stop: bool = False) -> Iterator[None]:
        """Show a status line while a slash command runs."""
        self._start_live(label, can_stop=can_stop)
        try:
            yield
        finally:
            self._stop_live()

    def _start_live(self, activity: str, *, can_stop: bool = True) -> None:
        self._stop_live()
        self._answer = ""
        self._last_block = ""
        self._pending_permission = None
        self._activity = activity
        self._can_stop = can_stop
        self._started_at = time.monotonic()
        with self._lock:
            self.live = Live(
                console=self.console,
                get_renderable=self._render_live,
                auto_refresh=False,
                transient=True,
            )
            self.live.start(refresh=True)
        threading.Thread(
            target=self._keep_refreshing, args=(self.live,), daemon=True
        ).start()

    def _keep_refreshing(self, live: Live) -> None:
        """Animate the status line and its timer until this live area ends."""
        while True:
            time.sleep(0.1)
            with self._lock:
                if self.live is not live:
                    return
                live.refresh()

    def _stop_live(self) -> None:
        with self._lock:
            self._pending_permission = None
            live, self.live = self.live, None
            if live is not None:
                live.stop()

    def _render_live(self) -> Group:
        parts: list[RenderableType] = [Text("")]
        answer = self._answer.strip()
        if answer:
            parts.append(_Tail(self._markdown(answer), self.console.height - 5))
            parts.append(Text(""))
        if self._pending_permission is not None:
            parts.append(self._permission_question())
            return Group(*parts)
        elapsed = max(0.0, time.monotonic() - self._started_at)
        hint = f" {self._dot} Esc to stop" if self._can_stop else ""
        room = max(10, self.console.width - len(hint) - 14)
        label = self._shorten(self._activity, room)
        self._spinner.update(
            text=Text.assemble(
                (label, "agent.accent"),
                (f" {elapsed:.0f}s{hint}", "agent.muted"),
            )
        )
        parts.append(self._spinner)
        return Group(*parts)

    def _commit_answer(self) -> None:
        answer, self._answer = self._answer.strip(), ""
        if answer:
            self._print_block("text", self._markdown(answer))

    def _print_block(self, kind: str, *renderables: RenderableType) -> None:
        """Print to scrollback, with a blank line between different kinds."""
        if kind != self._last_block:
            self.console.print()
        self._last_block = kind
        for renderable in renderables:
            self.console.print(renderable)

    def _print_error(self, message: str) -> None:
        interrupted = "interrupted" in message.casefold()
        style = "agent.warning" if interrupted else "agent.error"
        icon = "!" if interrupted else self._icon("error")
        self._print_block("error", self._hanging(f"{icon} ", message, style))

    def _print_tool(self, view: ToolCallView) -> None:
        style = {
            "success": "agent.success", "error": "agent.error", "denied": "agent.warning",
        }.get(view.outcome, "agent.muted")
        lines = view.result.splitlines()
        if view.tool_name == "Bash" and lines and lines[0] == "exit code: 0":
            lines = lines[1:]
        shown: list[str] = []
        if view.outcome == "denied" and view.result.startswith("Denied by user"):
            lines = shown = ["You did not allow this."]
        elif view.tool_name == "Bash":
            # Failures are explained at the end of the output.
            shown = lines[-8:] if view.outcome == "error" else lines[-5:]
        elif view.outcome != "success":
            shown = lines[:6]
        elif len(lines) == 1:
            shown = lines
        note = ""
        if len(lines) > len(shown):
            note = f"  {len(lines)} lines {self._dot} /expand {view.call_id}"
        heading = Text(no_wrap=True, overflow=self._overflow)
        heading.append(f"{self._icon(view.outcome)} ", style=style)
        heading.append(view.tool_name, style="bold")
        room = self.console.width - len(view.tool_name) - len(note) - 6
        argument = self._shorten(self._key_argument(view.arguments), room)
        heading.append(f" {argument}" if argument else "")
        heading.append(note, style="agent.muted")
        detail = Text(
            "\n".join(self._relative(line) for line in shown),
            style=style if view.outcome != "success" else "agent.muted",
        )
        self._print_block(
            "tool", heading, *([Padding(detail, (0, 0, 0, 4))] if shown else [])
        )

    def _print_permission_request(self, request: PermissionRequest) -> None:
        """Keep everything being approved in scrollback; nothing is cut silently."""
        name = COMMAND_NAMES.get(request.tool_name, request.tool_name)
        parts: list[RenderableType] = [
            self._hanging(
                "? ", f"{name}: {self._relative(request.resource)}", "bold agent.warning"
            )
        ]
        if request.preview and request.tool_name in {"Write", "Edit"}:
            parts.append(Padding(self._diff(request.preview), (0, 0, 0, 4)))
        elif request.preview:
            parts.append(Padding(Text(request.preview), (0, 0, 0, 4)))
        self._last_block = ""
        self._print_block("tool", *parts)

    def _diff(self, preview: str) -> Text:
        lines = preview.splitlines()
        # The file name is already in the heading above.
        if len(lines) > 1 and lines[0].startswith("---") and lines[1].startswith("+++"):
            lines = lines[2:]
        text = Text()
        for line in lines[:MAX_DIFF_LINES]:
            style = {
                "+": "agent.success", "-": "agent.error", "@": "agent.muted",
            }.get(line[:1], "")
            text.append(line + "\n", style=style)
        if len(lines) > MAX_DIFF_LINES:
            text.append(
                f"{len(lines) - MAX_DIFF_LINES} more diff lines not shown\n",
                style="bold agent.warning",
            )
        text.rstrip()
        return text

    @staticmethod
    def _permission_question() -> Text:
        return Text(
            "[y] allow once  [a] always this session  [n] deny",
            style="bold agent.accent",
        )

    def _footer(self, usage: UsageUpdate) -> Text:
        ratio = usage.context_tokens / usage.context_limit if usage.context_limit else 0
        elapsed = max(0.0, time.monotonic() - self._started_at)
        parts = [
            f"{elapsed:.1f}s",
            f"{usage.turn_tokens:,} tokens",
            f"{context_percent(usage)} of context used",
        ]
        style = "agent.warning" if ratio >= 0.75 else "agent.muted"
        return Text(f" {self._dot} ".join(parts), style=style)

    # Formatting helpers

    @property
    def _dot(self) -> str:
        return "·" if self.unicode else "|"

    @property
    def _overflow(self) -> str:
        return "ellipsis" if self.unicode else "crop"

    def _icon(self, outcome: str) -> str:
        if self.unicode:
            return {"success": "✓", "error": "✗", "denied": "!"}.get(outcome, "·")
        return {"success": "OK", "error": "ERR", "denied": "NO"}.get(outcome, "-")

    def _shorten(self, text: str, limit: int) -> str:
        compact = " ".join(text.split())
        if len(compact) <= limit:
            return compact
        ellipsis = "…" if self.unicode else "..."
        return compact[: max(1, limit - len(ellipsis))] + ellipsis

    def _markdown(self, text: str) -> Markdown:
        return Markdown(text, code_theme=self.palette.syntax_theme)

    @staticmethod
    def _hanging(prefix: str, message: str, style: str) -> Table:
        """Wrap a message so later lines align under its first word."""
        grid = Table.grid()
        grid.add_column(no_wrap=True)
        grid.add_column()
        grid.add_row(Text(prefix, style=style), Text(message, style=style))
        return grid

    def _relative(self, text: str) -> str:
        """Drop the project folder from paths; it is the same on every line."""
        if self.project_root is None:
            return text
        root = str(self.project_root)
        for separator in ("\\", "/"):
            text = text.replace(root + separator, "")
        return text

    def _key_argument(self, arguments: object) -> str:
        if not isinstance(arguments, Mapping):
            return ""
        for key in ("path", "command", "url", "query", "pattern", "issue"):
            value = arguments.get(key)
            if isinstance(value, str):
                return self._relative(value)
        return ""

    def _heading(self, text: str) -> Text:
        return Text(text, style="bold agent.accent")

    def _table(self, *, title: str = "") -> Table:
        return Table(
            title=Text(title, style="bold agent.accent") if title else None,
            title_justify="left",
            box=box.SIMPLE_HEAD if self.unicode else box.ASCII2,
            header_style="bold",
            padding=(0, 1),
        )

    # Slash command output

    def expand_tool(self, call_id: str = "") -> bool:
        if not call_id and self._tools:
            call_id = next(reversed(self._tools))
        view = self._tools.get(call_id)
        if view is None:
            return False
        self.console.print(
            Panel(
                Text(view.result or "This tool returned no output."),
                title=f"{view.tool_name} {self._dot} {view.call_id}",
                border_style="agent.accent",
            )
        )
        return True

    def tool_ids(self) -> list[str]:
        return list(self._tools)

    def clear(self) -> None:
        self.console.clear()

    def show_message(self, message: str, style: str = "agent.muted") -> None:
        self.console.print(Text(message, style=style))

    def show_help(self, markdown: str) -> None:
        self.console.print()
        self.console.print(self._markdown(markdown))

    def show_plan(self) -> None:
        self.console.print(self.plan.render())

    def show_repository_tree(self, project_root: Path) -> None:
        with self.working("Reading folders"):
            tree = self.repository_tree.render(project_root)
        self.console.print(tree)

    def show_oss_plan(self, payload: dict[str, object]) -> None:
        self.console.print()
        self.console.print(self._heading(f"Plan: {payload.get('branch', '')}"))
        self.show_message("You are now on this local branch. Nothing else was changed.")
        files = [f for f in payload.get("relevant_files", []) if isinstance(f, dict)]
        self.console.print()
        if files:
            self.console.print(Text("Files to look at first", style="bold"))
        else:
            self.show_message("No files matched. Try adding the issue's full text.")
        for number, item in enumerate(files, start=1):
            reason = str(item.get("reason", ""))
            if reason == TERMS_REASON:
                reason = ""  # True of most files, so only the exceptions are shown.
            self.console.print(
                Text.assemble(
                    (f"{number:>3}. ", "agent.muted"),
                    (str(item.get("path")), "agent.info"),
                    (f"  {reason}", "agent.muted"),
                    no_wrap=True, overflow=self._overflow,
                )
            )
            for match in item.get("matches", [])[:1]:
                self.console.print(
                    Text(
                        f"     {match}", style="agent.muted",
                        no_wrap=True, overflow=self._overflow,
                    )
                )
        self.console.print()
        self.console.print(Text("Suggested steps", style="bold"))
        for step in payload.get("approach", []):
            self.console.print(self._hanging("  - ", str(step), ""))
        self.console.print()
        self.show_message(
            "Next: ask about this issue here, make your change, then run /oss pr-prep."
        )

    def show_pr_prep(self, payload: dict[str, object]) -> None:
        table = self._table(title=f"PR prep: {payload.get('branch', '')}")
        table.add_column("Check", style="agent.info")
        table.add_column("Type", style="agent.muted")
        table.add_column("Result")
        styles = {"passed": "agent.success", "failed": "agent.error"}
        for item in payload.get("commands", []):
            if not isinstance(item, dict):
                continue
            table.add_row(
                Text(str(item.get("command"))),
                str(item.get("category")),
                Text(
                    _command_status(item),
                    style=styles.get(str(item.get("status")), "agent.warning"),
                ),
            )
        self.console.print()
        self.console.print(table)
        for item in payload.get("commands", []):
            if isinstance(item, dict) and item.get("status") == "failed":
                self.console.print(
                    Panel(
                        Text(_output_tail(item)),
                        title=Text(f"Failed: {item.get('command')}"),
                        border_style="agent.error",
                    )
                )
        self.console.print(self._heading("Draft commit message"))
        self.console.print(Text(str(payload.get("commit_message", ""))))
        self.console.print()
        self.console.print(self._heading("Draft pull request"))
        self.console.print(self._markdown(str(payload.get("pr_draft", ""))))
        self.console.print()
        self.console.print(self._heading("Before you open it"))
        for entry in payload.get("checklist", []):
            self.console.print(self._hanging("  - ", str(entry), ""))

    def show_repo_map(self, payload: dict[str, object]) -> None:
        modules = [m for m in payload.get("modules", []) if isinstance(m, dict)]
        total = payload.get("indexed_module_count", len(modules))
        table = self._table(title=f"{payload.get('repository', '')}: where to start reading")
        table.add_column("#", justify="right", style="agent.muted")
        table.add_column("File", style="agent.info", no_wrap=True)
        table.add_column("Defines", style="agent.muted")
        for number, module in enumerate(modules[:15], start=1):
            symbols = module.get("symbols", [])
            table.add_row(
                str(number),
                Text(str(module.get("path"))),
                Text(", ".join(map(str, symbols)) if isinstance(symbols, list) else ""),
            )
        self.console.print()
        self.console.print(table)
        imports = payload.get("import_counts", {})
        if isinstance(imports, dict) and imports:
            names = ", ".join(f"{name} ({n})" for name, n in list(imports.items())[:8])
            self.console.print(Text(f"Most imported: {names}"))
        note = f"Showing {len(modules[:15])} of {total} source files."
        if payload.get("files_not_indexed"):
            note += f" {payload['files_not_indexed']:,} more were over the index limit."
        self.show_message(note)

    def show_history(self, payload: dict[str, object]) -> None:
        table = self._table(
            title=f"Most changed files in the last {payload.get('commits_sampled', 0)} commits"
        )
        table.add_column("File", style="agent.info", overflow="fold")
        table.add_column("Commits", justify="right")
        table.add_column("Lines changed", justify="right")
        hotspots = payload.get("hotspots", [])
        if isinstance(hotspots, list):
            for item in hotspots[:10]:
                if isinstance(item, dict):
                    table.add_row(
                        Text(str(item.get("path"))),
                        str(item.get("commits")),
                        str(item.get("churn")),
                    )
        self.console.print()
        self.console.print(table)
        coupled = payload.get("coupled_files", [])
        if isinstance(coupled, list) and coupled:
            pairs = self._table(title="Files that usually change together")
            pairs.add_column("File", style="agent.info", overflow="fold")
            pairs.add_column("Changes with", style="agent.info", overflow="fold")
            pairs.add_column("Commits", justify="right")
            for item in coupled[:10]:
                if isinstance(item, dict):
                    pairs.add_row(
                        Text(str(item.get("left"))),
                        Text(str(item.get("right"))),
                        str(item.get("commits")),
                    )
            self.console.print(pairs)
        warnings = payload.get("warnings", [])
        if isinstance(warnings, list):
            for warning in warnings:
                self.console.print(self._hanging("! ", str(warning), "agent.warning"))

    def show_summaries(self, payload: dict[str, object]) -> None:
        repository = payload.get("repository")
        self.console.print()
        if isinstance(repository, dict):
            self.console.print(self._heading("Repository summary"))
            self.console.print(Text(str(repository.get("summary", ""))))
        files = payload.get("files", [])
        if isinstance(files, list) and files:
            self.console.print()
            self.console.print(self._heading(f"Files ({len(files)})"))
            for item in files[:40]:
                if isinstance(item, dict):
                    self.console.print(Text(str(item.get("path")), style="agent.info"))
                    self.console.print(
                        Padding(Text(str(item.get("summary", ""))), (0, 0, 0, 4))
                    )
            if len(files) > 40:
                self.show_message(f"{len(files) - 40} more files were summarized.")

    def show_ranked_issues(self, payload: dict[str, object] | None = None) -> None:
        payload = payload or self._issues
        if payload is None:
            self.show_message("No issues yet. Run /oss issues owner/repo first.")
            return
        self._issues = payload
        name = f"{payload.get('owner', '')}/{payload.get('repository', '')}"
        issues = [i for i in payload.get("issues", []) if isinstance(i, dict)]
        self.console.print()
        if issues:
            detailed = self.console.width >= 120
            table = self._table(title=f"{name}: issues to start with")
            table.add_column("Issue", justify="right", style="agent.muted", no_wrap=True)
            table.add_column("Title", style="agent.info")
            table.add_column(
                "Score", justify="right", style="agent.accent", no_wrap=True
            )
            parts = ("clarity", "size", "maintainer", "freshness") if detailed else ()
            for part in parts:
                table.add_column(part.title(), justify="right", style="agent.muted")
            table.add_column("Availability", no_wrap=True)
            shown = issues[:MAX_ISSUES_SHOWN]
            # Shorten titles to one line so they never squeeze the other columns.
            availability = max(12, *(len(self._availability(i, name)) for i in shown))
            room = self.console.width - availability - (72 if detailed else 32)
            for issue in shown:
                score = issue.get("score")
                score = score if isinstance(score, dict) else {}
                url = str(issue.get("url") or "")
                table.add_row(
                    Text(f"#{issue.get('number')}", style=Style(link=url or None)),
                    Text(self._shorten(str(issue.get("title")), max(20, room))),
                    str(score.get("total", 0)),
                    *(str(score.get(part, 0)) for part in parts),
                    self._availability(issue, name),
                )
            self.console.print(table)
            if len(issues) > MAX_ISSUES_SHOWN:
                self.show_message(
                    f"Showing the best {MAX_ISSUES_SHOWN} of {len(issues)} issues."
                )
        if payload.get("notice"):
            self.console.print(
                self._hanging("! ", str(payload["notice"]), "agent.warning")
            )
        if issues:
            unclaimed = [i for i in issues if i.get("claim_status") == "unclaimed"]
            suggestion = (unclaimed or issues)[0].get("number")
            self.show_message(
                "Scores are a guide; check the issue on GitHub before you start.\n"
                f"Next: /oss plan {name}#{suggestion} in a clone of that project."
            )
        remaining = payload.get("rate_limit_remaining")
        notes = ["Saved results."] if payload.get("from_cache") else []
        if remaining is not None:
            notes.append(f"{remaining:,} GitHub requests left.")
            if remaining < 30:
                notes.append("They renew within an hour. Set GITHUB_TOKEN for a higher limit.")
        if notes:
            self.show_message(" ".join(notes))

    @staticmethod
    def _availability(issue: Mapping[str, object], repository: str) -> Text:
        status = str(issue.get("claim_status", "unknown"))
        evidence = issue.get("claim_evidence", [])
        links = [
            item
            for item in (evidence if isinstance(evidence, list) else [])
            if isinstance(item, dict) and item.get("number")
        ]
        # Forks and other projects can link here; their numbers mean nothing in
        # this repository, so they are never shown as if they were local.
        local = [
            f"#{item['number']}"
            for item in links
            if f"/{repository}/".casefold() in str(item.get("url")).casefold()
        ]
        if status == "open_pr":
            if local:
                return Text(f"open PR {local[0]}", "agent.warning")
            return Text("PR in another repo", "agent.warning")
        if status == "possibly_claimed":
            reason = f"see {local[0]}" if local else "see links" if links else "see comments"
            return Text(f"maybe taken, {reason}", "agent.warning")
        if status == "unclaimed":
            return Text("no claim found", "agent.success")
        return Text("not checked", "agent.muted")

    def show_welcome(
        self,
        session_id: str,
        model: str,
        *,
        branch: str = "",
        resumed: int = 0,
        has_key: bool = True,
    ) -> None:
        place = [self.project_root.name] if self.project_root else []
        details = f" {self._dot} ".join([*place, *([branch] if branch else []), model])
        self.console.print()
        self.console.print(
            Text.assemble(("Patchtrail", "bold agent.accent"), (f"  {details}", "agent.muted"))
        )
        if resumed:
            self.show_message(f"Continuing session {session_id} ({resumed} messages).")
        self.console.print()
        if has_key:
            self.console.print(Text("Ask a question about this project, or try:"))
        else:
            self.console.print(Text("These work right away:"))
        grid = Table.grid(padding=(0, 3))
        for command, purpose in (
            ("/oss issues owner/repo", "find beginner-friendly issues"),
            ("/oss analyze", "see how this project takes contributions"),
            ("/oss plan <issue>", "find the files an issue is about"),
            ("/help", "see every command"),
        ):
            grid.add_row(Text(f"  {command}", style="agent.info"), Text(purpose))
        self.console.print(grid)
        self.console.print()
        if not has_key:
            self.show_message(
                "To ask questions about the code too, set GEMINI_API_KEY. "
                "Free key: https://aistudio.google.com/app/apikey",
                "agent.warning",
            )
            self.console.print()
        self.show_message(
            f"Enter sends {self._dot} Ctrl+J adds a line {self._dot} "
            f"Esc stops a reply {self._dot} Ctrl+D exits"
        )

    def show_system_prompt(self, prompt: str) -> None:
        self.console.print(
            Panel(
                self._markdown(prompt),
                title="Assembled system prompt",
                border_style="agent.info",
            )
        )

    def show_contribution_checklist(
        self, checklist: ContributionChecklist
    ) -> None:
        self.console.print()
        self.console.print(self._heading(f"Contributing to {checklist.repository}"))
        policy = checklist.ai_policy
        self.console.print()
        if policy.warning:
            self.console.print(
                self._hanging(
                    "! ", f"Review AI/LLM contribution policy. {policy.summary}",
                    "bold agent.warning",
                )
            )
            for item in policy.evidence:
                self.console.print(
                    self._hanging(
                        "    ", f"{item.path}:{item.line_start}: {item.excerpt}", ""
                    )
                )
        else:
            self.show_message(policy.summary)

        self.console.print()
        self.console.print(Text("Project documents", style="bold"))
        icons = {"found": ("success", "agent.success"), "ambiguous": ("denied", "agent.warning")}
        missing = []
        for finding in checklist.documents:
            label = finding.kind.replace("_", " ").title()
            if finding.status not in icons:
                missing.append(label)
                continue
            outcome, style = icons[finding.status]
            self.console.print(
                Text.assemble(
                    (f"  {self._icon(outcome)} ", style),
                    (label, "bold"),
                    f"  {', '.join(finding.paths)}",
                )
            )
        if missing:
            self.show_message(f"  Not found: {', '.join(missing)}")

        self.console.print()
        self.console.print(Text("Checks your change must pass", style="bold"))
        for item in checklist.ci_commands:
            self.console.print(
                self._hanging(f"  {item.category:<7} ", item.command, "agent.info")
            )
        if not checklist.ci_commands:
            self.show_message("  No test, lint, or format commands were found in CI.")

        self.console.print()
        self.console.print(Text("Commit messages", style="bold"))
        for pattern in checklist.commit_style.observed_patterns:
            self.console.print(self._hanging("  - ", pattern, ""))
        for subject in checklist.commit_style.examples[:4]:
            self.console.print(self._hanging("    ", subject, "agent.muted"))

    def show_goodbye(self, resume_command: str = "") -> None:
        if resume_command:
            self.show_message("Session saved. Continue it with:")
            self.show_message(f"  {resume_command}", "agent.info")
        else:
            self.show_message("Goodbye.")

    def set_theme(self, palette: ThemePalette) -> None:
        self.console.pop_theme()
        self.palette = palette
        self.console.push_theme(palette.rich_theme())
