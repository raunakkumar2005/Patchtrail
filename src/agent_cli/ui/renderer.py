import json
import sys
import time
from collections.abc import Mapping
from pathlib import Path
from typing import TextIO

from rich.console import Console, Group, RenderableType
from rich.live import Live
from rich.markdown import Markdown
from rich.panel import Panel
from rich.syntax import Syntax
from rich.table import Table
from rich.text import Text
from rich.spinner import Spinner
from rich.tree import Tree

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
from agent_cli.sessions import SessionInfo
from agent_cli.ui.theme import ThemePalette
from agent_cli.ui.widgets.plan import PlanWidget
from agent_cli.ui.widgets.ranked_issues import RankedIssuesWidget
from agent_cli.ui.widgets.repo_tree import RepositoryTreeWidget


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


class RichEventRenderer:
    def __init__(
        self,
        console: Console,
        palette: ThemePalette,
        *,
        unicode: bool = True,
    ) -> None:
        self.console = console
        self.palette = palette
        self.unicode = unicode
        self.console.push_theme(palette.rich_theme())
        self.live: Live | None = None
        self._answer = ""
        self._started_at = 0.0
        self._tools: dict[str, ToolCallView] = {}
        self._theme_push_depth = 1
        self._pending_permission: PermissionRequest | None = None
        self._usage: UsageUpdate | None = None
        self._errors: list[Error] = []
        self.plan = PlanWidget()
        self.repository_tree = RepositoryTreeWidget()
        self.ranked_issues = RankedIssuesWidget()

    def handle(self, event: AgentEvent) -> None:
        if isinstance(event, TurnStarted):
            self._begin_turn()
        elif isinstance(event, TextDelta):
            self._answer += event.text
            if self.live is None:
                self.console.print(Text(event.text), end="")
            else:
                self._refresh_live()
        elif isinstance(event, ToolCallStarted):
            self._tools[event.call_id] = ToolCallView(
                event.call_id, event.tool_name, event.arguments
            )
            self._refresh_or_print(self._tool_panel(self._tools[event.call_id]))
        elif isinstance(event, ToolCallFinished):
            view = self._tools.get(event.call_id)
            if view is None:
                view = ToolCallView(event.call_id, event.tool_name, {})
                self._tools[event.call_id] = view
            view.result = event.result
            view.outcome = event.outcome
            self._refresh_or_print(self._tool_panel(view))
        elif isinstance(event, PermissionRequest):
            self._pending_permission = event
            self._refresh_or_print(self._permission_panel(event))
        elif isinstance(event, UsageUpdate):
            self._usage = event
            self._refresh_or_print(self._usage_text(event))
        elif isinstance(event, Error):
            self._errors.append(event)
            self._refresh_or_print(
                Panel(
                    Text(event.message, style="agent.error"),
                    title="Error",
                    border_style="agent.error",
                )
            )
        elif isinstance(event, TurnFinished):
            self._pending_permission = None
            if self.live is not None:
                self.live.stop()
                self.live = None

    def _begin_turn(self) -> None:
        if self.live is not None:
            self.live.stop()
        self._answer = ""
        self._started_at = time.monotonic()
        self._tools = {}
        self._pending_permission = None
        self._usage = None
        self._errors = []
        self.live = Live(
            self._render_live(),
            console=self.console,
            refresh_per_second=10,
            transient=False,
            vertical_overflow="ellipsis",
        )
        self.live.start()

    def _refresh_live(self) -> None:
        if self.live is not None:
            self.live.update(self._render_live(), refresh=False)

    def _refresh_or_print(self, renderable: RenderableType) -> None:
        if self.live is not None:
            self._refresh_live()
        else:
            self.console.print(renderable)

    def _render_live(self) -> Group:
        elapsed = max(0.0, time.monotonic() - self._started_at)
        ellipsis = "…" if self.unicode else "..."
        separator = "·" if self.unicode else "-"
        status_text = f"Working{ellipsis} {elapsed:.1f}s {separator} Esc to interrupt"
        status: RenderableType = (
            Spinner(
                "dots",
                text=status_text,
                style="agent.pending",
            )
            if self.unicode
            else Text(f"* {status_text}", style="agent.pending")
        )
        parts: list[RenderableType] = [status]
        if self._pending_permission is not None:
            parts.append(self._permission_panel(self._pending_permission))
        if self._answer:
            parts.append(
                Panel(
                    Markdown(self._answer, code_theme=self.palette.syntax_theme),
                    title="Agent",
                    border_style="agent.accent",
                    padding=(0, 1),
                )
            )
        recent_tools = list(self._tools.values())[-4:]
        parts.extend(self._tool_panel(view) for view in recent_tools)
        if self._usage is not None:
            parts.append(self._usage_text(self._usage))
        parts.extend(
            Panel(
                Text(error.message, style="agent.error"),
                title="Error",
                border_style="agent.error",
            )
            for error in self._errors[-2:]
        )
        if self.plan.items:
            parts.append(Panel(self.plan.render(), title="Plan", border_style="agent.info"))
        return Group(*parts)

    def _tool_panel(self, view: ToolCallView) -> Panel:
        separator = "·" if self.unicode else "|"
        style, icon = {
            "pending": ("agent.pending", "…" if self.unicode else "..."),
            "success": ("agent.success", "✓" if self.unicode else "OK"),
            "error": ("agent.error", "✗" if self.unicode else "ERR"),
            "denied": ("agent.warning", "!" if self.unicode else "NO"),
        }.get(view.outcome, ("agent.muted", "?"))
        key_argument = self._key_argument(view.arguments, self.unicode)
        lines = view.result.splitlines()
        preview = "\n".join(lines[:4])
        if len(lines) > 4:
            marker = "…" if self.unicode else "..."
            preview += (
                f"\n{marker} +{len(lines) - 4} lines "
                f"(use /expand {view.call_id})"
            )
        description = key_argument
        if preview:
            description = f"{description}\n{preview}" if description else preview
        return Panel(
            Text(description or "Waiting for tool result.", style=style),
            title=f"{icon} {view.tool_name} {separator} {view.call_id}",
            border_style=style,
            padding=(0, 1),
        )

    def _permission_panel(self, request: PermissionRequest) -> Panel:
        arrow = "→" if self.unicode else "->"
        parts: list[RenderableType] = [
            Text(
                f"{request.tool_name} {arrow} {request.resource}",
                style="bold agent.warning",
            ),
            Text(
                "[y] allow once  [a] always this session  [n] deny",
                style="agent.accent",
            ),
        ]
        if request.preview and request.tool_name not in {"Write", "Edit"}:
            # Not a diff: this is what the user is approving, so show all of it.
            parts.append(Text(request.preview))
        elif request.preview:
            preview_lines = request.preview.splitlines()
            if len(preview_lines) > 12:
                marker = "…" if self.unicode else "..."
                preview_lines = preview_lines[:12] + [
                    f"{marker} {len(preview_lines) - 12} diff lines omitted"
                ]
            parts.append(
                Syntax(
                    "\n".join(preview_lines),
                    "diff",
                    line_numbers=True,
                    theme=self.palette.syntax_theme,
                )
            )
        return Panel(
            Group(*parts),
            title="Permission required",
            border_style="agent.warning",
        )

    def _usage_text(self, usage: UsageUpdate) -> Text:
        ratio = (
            min(1.0, usage.context_tokens / usage.context_limit)
            if usage.context_limit
            else 0.0
        )
        color = (
            "agent.error"
            if ratio >= 0.9
            else "agent.warning"
            if ratio >= 0.75
            else "agent.success"
        )
        width = 12
        filled = round(ratio * width)
        full = "█" if self.unicode else "#"
        empty = "░" if self.unicode else "-"
        separator = "·" if self.unicode else "|"
        bar = full * filled + empty * (width - filled)
        return Text(
            f"Context {bar} {usage.context_tokens:,}/{usage.context_limit:,} "
            f"({ratio:.0%}) {separator} turn {usage.turn_tokens:,} tokens",
            style=color,
        )

    @staticmethod
    def _key_argument(arguments: object, unicode: bool) -> str:
        if not isinstance(arguments, Mapping):
            return ""
        ellipsis = "…" if unicode else "..."
        for key in ("path", "command", "url", "query", "pattern"):
            value = arguments.get(key)
            if isinstance(value, str):
                compact = value.replace("\n", " ")
                return f"{key}: {compact[:72]}{ellipsis if len(compact) > 72 else ''}"
        return ""

    def expand_tool(self, call_id: str) -> bool:
        view = self._tools.get(call_id)
        if view is None:
            return False
        separator = "·" if self.unicode else "|"
        self.console.print(
            Panel(
                Text(view.result or "Tool is still running."),
                title=f"{view.tool_name} {separator} full result",
                border_style="agent.accent",
            )
        )
        return True

    def clear(self) -> None:
        self.console.clear()

    def show_help(self, markdown: str) -> None:
        self.console.print(Markdown(markdown, code_theme=self.palette.syntax_theme))

    def show_plan(self) -> None:
        self.console.print(Panel(self.plan.render(), border_style="agent.info"))

    def show_repository_tree(self, project_root: Path) -> None:
        from rich.status import Status

        spinner = "dots" if self.unicode else "line"
        ellipsis = "…" if self.unicode else "..."
        with Status(
            f"Building repository tree{ellipsis}",
            console=self.console,
            spinner=spinner,
        ):
            tree = self.repository_tree.render(project_root)
        self.console.print(tree)

    def show_oss_plan(self, payload: dict[str, object]) -> None:
        tree = Tree(
            Text(
                f"Plan: {payload.get('branch', '')}",
                style="bold agent.accent",
            )
        )
        approach = tree.add(Text("Approach", style="bold agent.info"))
        for item in payload.get("approach", []):
            approach.add(Text(str(item), style="agent.muted"))
        reproduction = tree.add(Text("Reproduction", style="bold agent.info"))
        for item in payload.get("reproduction", []):
            reproduction.add(Text(str(item), style="agent.muted"))
        tests = tree.add(Text("Test strategy", style="bold agent.info"))
        for item in payload.get("test_strategy", []):
            tests.add(Text(str(item), style="agent.muted"))
        relevant = tree.add(Text("Relevant files", style="bold agent.info"))
        for item in payload.get("relevant_files", []):
            if isinstance(item, dict):
                node = relevant.add(
                    Text(str(item.get("path")), style="agent.accent")
                )
                for match in item.get("matches", []):
                    node.add(Text(str(match), style="agent.muted"))
        self.console.print(tree)

    def show_pr_prep(self, payload: dict[str, object]) -> None:
        table = Table(title=f"PR prep | {payload.get('branch', '')}")
        table.add_column("Check", style="agent.info")
        table.add_column("Category", style="agent.muted")
        table.add_column("Status", justify="right")
        for item in payload.get("commands", []):
            if not isinstance(item, dict):
                continue
            table.add_row(
                Text(str(item.get("command"))),
                str(item.get("category")),
                Text(_command_status(item)),
            )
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
        self.console.print(
            Panel(
                Text(str(payload.get("commit_message", "")), style="agent.accent"),
                title="Draft commit message",
                border_style="agent.info",
            )
        )
        self.console.print(
            Panel(
                Markdown(
                    str(payload.get("pr_draft", "")),
                    code_theme=self.palette.syntax_theme,
                ),
                title="PR draft",
                border_style="agent.accent",
            )
        )
        checklist = "\n".join(f"- {entry}" for entry in payload.get("checklist", []))
        self.console.print(
            Panel(Text(checklist), title="Checklist", border_style="agent.info")
        )

    def show_repo_map(self, payload: dict[str, object]) -> None:
        tree = Tree(
            Text(
                f"{payload.get('repository', '')} repository map",
                style="bold agent.accent",
            )
        )
        order = payload.get("reading_order", [])
        start = tree.add(Text("Start here", style="bold agent.info"))
        if isinstance(order, list):
            for path in order[:20]:
                start.add(Text(str(path), style="agent.info"))
        modules = payload.get("modules", [])
        symbols_node = tree.add(
            Text(
                f"Indexed modules: {len(modules) if isinstance(modules, list) else 0}",
                style="bold agent.info",
            )
        )
        if isinstance(modules, list):
            for module in modules[:40]:
                if not isinstance(module, dict):
                    continue
                symbols = module.get("symbols", [])
                count = len(symbols) if isinstance(symbols, list) else 0
                symbols_node.add(
                    Text(
                        f"{module.get('path')} — {count} symbols",
                        style="agent.muted",
                    )
                )
        imports = payload.get("import_counts", {})
        if isinstance(imports, dict):
            import_node = tree.add(Text("Most imported", style="bold agent.info"))
            for name, count in list(imports.items())[:15]:
                import_node.add(Text(f"{name}: {count}", style="agent.muted"))
        self.console.print(tree)

    def show_history(self, payload: dict[str, object]) -> None:
        table = Table(
            title=(
                f"History hotspots | "
                f"{payload.get('commits_sampled', 0)} commits"
            )
        )
        table.add_column("File", style="agent.info")
        table.add_column("Commits", justify="right")
        table.add_column("Churn", justify="right", style="agent.warning")
        table.add_column("Score", justify="right", style="agent.accent")
        hotspots = payload.get("hotspots", [])
        if isinstance(hotspots, list):
            for item in hotspots[:20]:
                if not isinstance(item, dict):
                    continue
                table.add_row(
                    str(item.get("path")),
                    str(item.get("commits")),
                    str(item.get("churn")),
                    str(item.get("score")),
                )
        self.console.print(table)

        coupled = payload.get("coupled_files", [])
        if isinstance(coupled, list) and coupled:
            coupled_table = Table(title="Files that change together")
            coupled_table.add_column("File A", style="agent.info")
            coupled_table.add_column("File B", style="agent.info")
            coupled_table.add_column("Commits", justify="right")
            for item in coupled[:20]:
                if isinstance(item, dict):
                    coupled_table.add_row(
                        str(item.get("left")),
                        str(item.get("right")),
                        str(item.get("commits")),
                    )
            self.console.print(coupled_table)
        warnings = payload.get("warnings", [])
        if isinstance(warnings, list):
            for warning in warnings:
                self.console.print(
                    f"[agent.warning]Warning: {warning}[/agent.warning]"
                )

    def show_summaries(self, payload: dict[str, object]) -> None:
        repository = payload.get("repository")
        if isinstance(repository, dict):
            self.console.print(
                Panel(
                    Text(str(repository.get("summary", "")), style="agent.info"),
                    title="Repository summary",
                    border_style="agent.accent",
                )
            )
        files = payload.get("files", [])
        if isinstance(files, list) and files:
            tree = Tree(
                Text(
                    f"Summarized files: {len(files)}",
                    style="bold agent.info",
                )
            )
            for item in files[:40]:
                if not isinstance(item, dict):
                    continue
                node = tree.add(
                    Text(
                        str(item.get("path")),
                        style="agent.accent",
                    )
                )
                node.add(
                    Text(
                        str(item.get("summary", "")),
                        style="agent.muted",
                    )
                )
            self.console.print(tree)

    def show_ranked_issues(self, payload: dict[str, object] | None = None) -> None:
        if payload is None:
            self.console.print(self.ranked_issues.render())
            return
        table = Table(
            title=(
                f"{payload.get('owner', '')}/{payload.get('repository', '')} "
                "ranked issues"
            )
        )
        table.add_column("#", justify="right", style="agent.muted")
        table.add_column("Issue", style="agent.info")
        table.add_column("Total", justify="right", style="agent.accent")
        table.add_column("Clarity", justify="right")
        table.add_column("Size", justify="right")
        table.add_column("Maintainer", justify="right")
        table.add_column("Freshness", justify="right")
        table.add_column("Claim", style="agent.warning")
        table.add_column("Claim evidence", style="agent.muted")
        issues = payload.get("issues", [])
        if isinstance(issues, list):
            for issue in issues:
                if not isinstance(issue, dict):
                    continue
                score = issue.get("score")
                if not isinstance(score, dict):
                    score = {}
                evidence = issue.get("claim_evidence", [])
                evidence_text = ""
                if isinstance(evidence, list) and evidence:
                    evidence_text = "; ".join(
                        (
                            f"{item.get('kind')}"
                            f"{' #' + str(item.get('number')) if item.get('number') else ''}"
                            f"{' weak' if item.get('strength') == 'weak' else ''}"
                        )
                        for item in evidence[:2]
                        if isinstance(item, dict)
                    )
                table.add_row(
                    str(issue.get("number")),
                    str(issue.get("title")),
                    str(score.get("total", 0)),
                    str(score.get("clarity", 0)),
                    str(score.get("size", 0)),
                    str(score.get("maintainer", 0)),
                    str(score.get("freshness", 0)),
                    str(issue.get("claim_status", "unknown")),
                    evidence_text or "-",
                )
        self.console.print(table)
        if payload.get("notice"):
            self.console.print(Text(str(payload["notice"]), style="agent.warning"))
        cache_note = (
            f"Rate limit remaining: {payload.get('rate_limit_remaining')}; "
            f"reset: {payload.get('rate_limit_reset')}; "
            f"{'stale cache' if payload.get('stale') else 'live or cached'}"
        )
        self.console.print(Text(cache_note, style="agent.muted"))

    def show_welcome(self, session_id: str, model: str) -> None:
        separator = "·" if self.unicode else "|"
        title = Text("Patchtrail", style="bold agent.accent")
        details = Text(
            f"{model} {separator} session {session_id}",
            style="agent.muted",
        )
        self.console.print(
            Panel(
                Group(title, details, Text("Type /help for commands.", style="agent.info")),
                border_style="agent.accent",
                padding=(1, 2),
            )
        )

    def show_sessions(self, project_root: str, sessions: list[SessionInfo]) -> None:
        separator = "·" if self.unicode else "|"
        table = Table(title=f"Sessions {separator} {project_root}")
        table.add_column("ID", style="agent.accent")
        table.add_column("Updated", style="agent.muted")
        table.add_column("Messages", justify="right")
        table.add_column("Preview", style="agent.info")
        for session in sessions:
            updated = session.updated_at.astimezone().strftime("%Y-%m-%d %H:%M")
            table.add_row(
                session.session_id,
                updated,
                str(session.message_count),
                session.preview,
            )
        if not sessions:
            self.console.print("No saved sessions.", style="agent.muted")
        else:
            self.console.print(table)

    def show_system_prompt(self, prompt: str) -> None:
        self.console.print(
            Panel(
                Markdown(prompt, code_theme=self.palette.syntax_theme),
                title="Assembled system prompt",
                border_style="agent.info",
            )
        )

    def show_contribution_checklist(
        self, checklist: ContributionChecklist
    ) -> None:
        tree = Tree(
            Text(
                f"{checklist.repository} contribution checklist",
                style="bold agent.accent",
            )
        )
        status_markers = {
            "found": "FOUND" if not self.unicode else "✓",
            "missing": "MISSING" if not self.unicode else "!",
            "ambiguous": "REVIEW" if not self.unicode else "?",
        }
        for finding in checklist.documents:
            node = tree.add(
                Text(
                    f"[{status_markers[finding.status]}] "
                    f"{finding.kind.replace('_', ' ').title()}",
                    style=(
                        "agent.success"
                        if finding.status == "found"
                        else "agent.warning"
                        if finding.status == "ambiguous"
                        else "agent.muted"
                    ),
                )
            )
            for path in finding.paths:
                file_node = node.add(Text(path, style="agent.info"))
                for evidence in finding.evidence:
                    if evidence.path == path:
                        file_node.add(
                            Text(
                                f"{evidence.line_start}: {evidence.excerpt}",
                                style="agent.muted",
                            )
                        )

        ci_node = tree.add(Text("CI commands", style="bold agent.info"))
        for item in checklist.ci_commands:
            ci_node.add(
                Text(
                    f"{item.category}: {item.command} ({item.path})",
                    style="agent.info",
                )
            )
        commit_node = tree.add(Text("Commit style", style="bold agent.info"))
        for pattern in checklist.commit_style.observed_patterns:
            commit_node.add(Text(pattern, style="agent.muted"))
        for subject in checklist.commit_style.examples:
            commit_node.add(Text(subject, style="agent.info"))

        self.console.print(
            Panel(
                Text(checklist.summary, style="agent.info"),
                title="Contribution summary",
                border_style="agent.accent",
            )
        )
        if checklist.ai_policy.warning:
            warning_parts: list[RenderableType] = [
                Text(checklist.ai_policy.summary, style="bold agent.warning")
            ]
            warning_parts.extend(
                Text(
                    f"{item.path}:{item.line_start}: {item.excerpt}",
                    style="agent.info",
                )
                for item in checklist.ai_policy.evidence
            )
            self.console.print(
                Panel(
                    Group(*warning_parts),
                    title="Review AI/LLM contribution policy",
                    border_style="agent.warning",
                )
            )
        else:
            tree.add(
                Text(checklist.ai_policy.summary, style="agent.muted")
            )
        self.console.print(tree)
        json_text = json.dumps(
            checklist_to_dict(checklist),
            indent=2,
            ensure_ascii=False,
        )
        self.console.print(
            Panel(
                Syntax(
                    json_text,
                    "json",
                    theme=self.palette.syntax_theme,
                ),
                title="Contribution checklist JSON",
                border_style="agent.info",
            )
        )

    def show_goodbye(self) -> None:
        self.console.print("[agent.muted]Goodbye.[/agent.muted]")

    def set_theme(self, palette: ThemePalette) -> None:
        if self._theme_push_depth:
            self.console.pop_theme()
        self.palette = palette
        self.console.push_theme(palette.rich_theme())
        self._theme_push_depth = 1
