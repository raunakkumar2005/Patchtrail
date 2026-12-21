import asyncio
import json
import os
import subprocess
import sys
import threading
from concurrent.futures import Future
from contextlib import closing
from pathlib import Path

from prompt_toolkit.application import Application
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.filters import Condition
from prompt_toolkit.input import create_input
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import Layout, Window
from prompt_toolkit.layout.controls import BufferControl
from prompt_toolkit.output import DummyOutput
from rich.console import Console
from rich.text import Text

from agent_cli.agent import AgentInterrupted, AgentLoopError, CodingAgent
from agent_cli.events import (
    AgentEvent,
    Error,
    EventSink,
    PermissionDecision,
    PermissionRequest,
    TurnFinished,
    TurnStarted,
    UsageUpdate,
)
from agent_cli.llm import LLMError
from agent_cli.oss.tools import ContributionToolError, run_oss_analyze
from agent_cli.sessions import SessionInfo, SessionStoreError
from agent_cli.ui.commands import HELP_MARKDOWN
from agent_cli.ui.input import PlainInput, PromptInput
from agent_cli.ui.renderer import PlainEventRenderer, RichEventRenderer
from agent_cli.ui.theme import THEMES, ThemePalette, UIConfigStore


def _show_oss_analysis(
    agent: CodingAgent,
    renderer: PlainEventRenderer | RichEventRenderer,
) -> None:
    try:
        checklist = run_oss_analyze(agent.tools)
    except ContributionToolError as exc:
        renderer.handle(Error(f"OSS analysis failed: {exc}"))
        return
    renderer.show_contribution_checklist(checklist)


def _run_oss_tool(
    agent: CodingAgent,
    renderer: PlainEventRenderer | RichEventRenderer,
    name: str,
    arguments: dict[str, object] | None = None,
) -> bool:
    execution = agent.tools.execute_with_status(name, arguments or {})
    if execution.outcome != "success":
        renderer.handle(Error(f"{name} failed: {execution.result}"))
        return False
    try:
        payload = json.loads(execution.result)
    except json.JSONDecodeError as exc:
        renderer.handle(Error(f"{name} returned invalid JSON: {exc}"))
        return False
    if name == "OSSMap":
        renderer.show_repo_map(payload)
    elif name == "OSSHistory":
        renderer.show_history(payload)
    elif name == "OSSIssues":
        renderer.show_ranked_issues(payload)
    elif name == "OSSSummarize":
        renderer.show_summaries(payload)
    elif name == "OSSPlan":
        renderer.show_oss_plan(payload)
    elif name == "OSSPRPrep":
        renderer.show_pr_prep(payload)
    return True


class PlainTerminalUI(EventSink):
    def __init__(
        self,
        *,
        renderer: PlainEventRenderer | None = None,
        user_input: PlainInput | None = None,
    ) -> None:
        self.renderer = renderer or PlainEventRenderer()
        self.user_input = user_input or PlainInput()

    def emit(self, event: AgentEvent) -> None:
        self.renderer.handle(event)

    def request_permission(
        self, request: PermissionRequest
    ) -> PermissionDecision:
        self.emit(request)
        return self.user_input.read_permission_decision()

    def is_cancelled(self) -> bool:
        return False

    def confirm_external_send(self) -> bool:
        try:
            answer = input(
                "Send repository code to the model provider for summarization? "
                "[y/n]: "
            )
        except EOFError:
            return False
        return answer.strip().casefold() in {"y", "yes"}

    def show_sessions(
        self, project_root: Path, sessions: list[SessionInfo]
    ) -> None:
        self.renderer.show_sessions(str(project_root), sessions)

    def show_system_prompt(self, prompt: str) -> None:
        self.renderer.show_system_prompt(prompt)

    def run(self, agent: CodingAgent, session_id: str) -> None:
        self.renderer.show_welcome(session_id)
        while True:
            try:
                user_text = self.user_input.read_user_message()
            except KeyboardInterrupt:
                continue
            if user_text is None or user_text.strip().lower() in {"/exit", "/quit"}:
                break
            if not user_text.strip():
                continue
            if user_text.strip().lower().startswith("/oss"):
                parts = user_text.strip().split()
                if len(parts) == 2 and parts[0].casefold() == "/oss" and parts[1].casefold() == "analyze":
                    _show_oss_analysis(agent, self.renderer)
                elif len(parts) == 2 and parts[0].casefold() == "/oss" and parts[1].casefold() == "map":
                    _run_oss_tool(agent, self.renderer, "OSSMap")
                elif len(parts) in {2, 3} and parts[0].casefold() == "/oss" and parts[1].casefold() == "history":
                    arguments = {}
                    if len(parts) == 3:
                        try:
                            arguments["sample_size"] = int(parts[2])
                        except ValueError:
                            self.emit(Error("Usage: /oss history [<count>]"))
                            continue
                    _run_oss_tool(agent, self.renderer, "OSSHistory", arguments)
                elif len(parts) == 3 and parts[0].casefold() == "/oss" and parts[1].casefold() == "issues":
                    if "/" not in parts[2]:
                        self.emit(Error("Usage: /oss issues owner/repo"))
                    else:
                        owner, repository = parts[2].split("/", 1)
                        _run_oss_tool(
                            agent,
                            self.renderer,
                            "OSSIssues",
                            {"owner": owner, "repository": repository},
                        )
                elif len(parts) in {2, 3} and parts[0].casefold() == "/oss" and parts[1].casefold() == "summarize":
                    arguments = {}
                    if len(parts) == 3:
                        try:
                            arguments["max_files"] = int(parts[2])
                        except ValueError:
                            self.emit(Error("Usage: /oss summarize [<count>]"))
                            continue
                    _run_oss_tool(agent, self.renderer, "OSSSummarize", arguments)
                elif len(parts) >= 3 and parts[0].casefold() == "/oss" and parts[1].casefold() == "plan":
                    _run_oss_tool(
                        agent,
                        self.renderer,
                        "OSSPlan",
                        {"issue": " ".join(parts[2:])},
                    )
                elif len(parts) == 2 and parts[0].casefold() == "/oss" and parts[1].casefold() == "pr-prep":
                    _run_oss_tool(agent, self.renderer, "OSSPRPrep")
                else:
                    self.emit(
                        Error(
                            "Usage: /oss analyze | map | history [count] | "
                            "issues owner/repo | plan <issue> | pr-prep"
                        )
                    )
                continue
            try:
                agent.run_turn(user_text)
            except AgentInterrupted:
                continue
            except KeyboardInterrupt:
                self.emit(Error("Turn interrupted by Ctrl+C."))
                self.emit(TurnFinished("interrupted"))
            except (AgentLoopError, LLMError, SessionStoreError):
                continue
        self.renderer.show_goodbye()


class RichTerminalUI(EventSink):
    def __init__(
        self,
        project_root: Path,
        model: str,
        palette: ThemePalette,
        *,
        permission_mode: str,
        config_store: UIConfigStore,
        history_path: Path | None = None,
    ) -> None:
        self.project_root = project_root.resolve()
        self.model = model
        self.palette = palette
        self.permission_mode = permission_mode
        self.config_store = config_store
        self.console = Console(
            force_terminal=True,
            soft_wrap=True,
            highlight=False,
        )
        self.unicode = self._supports_unicode(self.console.encoding)
        self.renderer = RichEventRenderer(
            self.console, palette, unicode=self.unicode
        )
        startup_spinner = "dots" if self.unicode else "line"
        startup_ellipsis = "…" if self.unicode else "..."
        with self.console.status(
            f"Preparing terminal context{startup_ellipsis}",
            spinner=startup_spinner,
        ):
            self.branch = self._read_git_branch(self.project_root)
        self._usage: UsageUpdate | None = None
        self._agent: CodingAgent | None = None
        self._cancel = threading.Event()
        self._exit_requested = threading.Event()
        self._permission_lock = threading.Lock()
        self._pending_permission: Future[PermissionDecision] | None = None
        self.user_input = PromptInput(
            history_path or self._default_history_path(),
            bottom_toolbar=self._toolbar,
            prompt_style=palette.prompt_style(),
        )

    def emit(self, event: AgentEvent) -> None:
        if isinstance(event, UsageUpdate):
            self._usage = event
        self.renderer.handle(event)

    def request_permission(
        self, request: PermissionRequest
    ) -> PermissionDecision:
        future: Future[PermissionDecision] = Future()
        with self._permission_lock:
            if self._pending_permission is not None:
                raise RuntimeError("A permission request is already pending.")
            self._pending_permission = future
        self.emit(request)
        try:
            return future.result()
        finally:
            with self._permission_lock:
                self._pending_permission = None

    def is_cancelled(self) -> bool:
        return self._cancel.is_set()

    def confirm_external_send(self) -> bool:
        try:
            answer = self.console.input(
                "[agent.warning]Send repository code to the model provider "
                "for summarization? [y/n]: [/agent.warning]"
            )
        except (EOFError, KeyboardInterrupt):
            return False
        return answer.strip().casefold() in {"y", "yes"}

    @property
    def permission_pending(self) -> bool:
        with self._permission_lock:
            return self._pending_permission is not None

    def resolve_permission(self, choice: str) -> None:
        decisions = {
            "allow_once": PermissionDecision("allow_once"),
            "allow_session": PermissionDecision("allow_session"),
            "deny": PermissionDecision("deny"),
        }
        decision = decisions.get(choice)
        if decision is None:
            raise ValueError(f"Unknown permission decision: {choice!r}")
        with self._permission_lock:
            pending = self._pending_permission
            if pending is not None and not pending.done():
                pending.set_result(decision)

    def cancel_turn(self) -> None:
        self._cancel.set()
        self.resolve_permission("deny")

    def request_exit(self) -> None:
        self._exit_requested.set()
        self.cancel_turn()

    def show_sessions(
        self, project_root: Path, sessions: list[SessionInfo]
    ) -> None:
        self.renderer.show_sessions(str(project_root), sessions)

    def show_system_prompt(self, prompt: str) -> None:
        self.renderer.show_system_prompt(prompt)

    def run(self, agent: CodingAgent, session_id: str) -> None:
        self._agent = agent
        self.renderer.show_welcome(session_id, self.model)
        while not self._exit_requested.is_set():
            try:
                user_text = self.user_input.read_user_message()
            except KeyboardInterrupt:
                continue
            if user_text is None or user_text.strip().lower() in {"/exit", "/quit"}:
                break
            if not user_text.strip():
                continue
            if user_text.lstrip().startswith("/"):
                if self._run_command(user_text):
                    break
                continue

            self._cancel.clear()
            try:
                with _InterruptKeyWatcher(self):
                    agent.run_turn(user_text)
            except AgentInterrupted:
                pass
            except KeyboardInterrupt:
                self.cancel_turn()
                self.emit(Error("Turn interrupted by Ctrl+C."))
                self.emit(TurnFinished("interrupted"))
            except (AgentLoopError, LLMError, SessionStoreError):
                pass
            except RuntimeError as exc:
                self.emit(Error(f"Terminal input watcher failed: {exc}", recoverable=False))
                break
        self.renderer.show_goodbye()

    def _run_command(self, command_text: str) -> bool:
        import shlex

        try:
            parts = shlex.split(command_text)
        except ValueError as exc:
            self.console.print(f"[agent.error]Invalid command: {exc}[/agent.error]")
            return False
        if not parts:
            return False
        command, *args = parts
        if command in {"/exit", "/quit"}:
            return True
        if command == "/help":
            self.renderer.show_help(HELP_MARKDOWN)
        elif command == "/clear":
            self.renderer.clear()
        elif command == "/expand":
            if not args or not self.renderer.expand_tool(args[0]):
                self.console.print(
                    "[agent.warning]Use /expand <known-call-id>.[/agent.warning]"
                )
        elif command == "/plan":
            self._plan_command(args)
        elif command == "/tree":
            self.renderer.show_repository_tree(self.project_root)
        elif command == "/issues":
            self.renderer.show_ranked_issues()
        elif command == "/theme":
            self._theme_command(args)
        elif command == "/oss":
            self._oss_command(args)
        else:
            self.console.print(
                f"[agent.error]Unknown command {command!r}; use /help.[/agent.error]"
            )
        return False

    def _oss_command(self, args: list[str]) -> None:
        if self._agent is None:
            self.console.print(
                "[agent.error]OSS tools are not available in this session.[/agent.error]"
            )
            return
        if args == ["analyze"]:
            _show_oss_analysis(self._agent, self.renderer)
            return
        if args == ["map"]:
            _run_oss_tool(self._agent, self.renderer, "OSSMap")
            return
        if len(args) in {1, 2} and args[0] == "history":
            arguments = {}
            if len(args) == 2:
                try:
                    arguments["sample_size"] = int(args[1])
                except ValueError:
                    self.console.print(
                        "[agent.warning]Usage: /oss history [<count>][/agent.warning]"
                    )
                    return
            _run_oss_tool(
                self._agent,
                self.renderer,
                "OSSHistory",
                arguments,
            )
            return
        if len(args) == 2 and args[0] == "issues" and "/" in args[1]:
            owner, repository = args[1].split("/", 1)
            _run_oss_tool(
                self._agent,
                self.renderer,
                "OSSIssues",
                {"owner": owner, "repository": repository},
            )
            return
        if len(args) in {1, 2} and args[0] == "summarize":
            arguments = {}
            if len(args) == 2:
                try:
                    arguments["max_files"] = int(args[1])
                except ValueError:
                    self.console.print(
                        "[agent.warning]Usage: /oss summarize [<count>][/agent.warning]"
                    )
                    return
            _run_oss_tool(
                self._agent,
                self.renderer,
                "OSSSummarize",
                arguments,
            )
            return
        if len(args) >= 2 and args[0] == "plan":
            _run_oss_tool(
                self._agent,
                self.renderer,
                "OSSPlan",
                {"issue": " ".join(args[1:])},
            )
            return
        if args == ["pr-prep"]:
            _run_oss_tool(
                self._agent,
                self.renderer,
                "OSSPRPrep",
            )
            return
        if args:
            self.console.print(
                "[agent.warning]Usage: /oss analyze | map | history [count] "
                "| issues owner/repo | plan <issue> | pr-prep[/agent.warning]"
            )
            return

    def _plan_command(self, args: list[str]) -> None:
        if not args or args[0] == "list":
            self.renderer.show_plan()
            return
        if args[0] == "add" and len(args) > 1:
            try:
                item = self.renderer.plan.add(" ".join(args[1:]))
            except ValueError as exc:
                self.console.print(f"[agent.error]{exc}[/agent.error]")
            else:
                self.console.print(
                    f"[agent.success]Added plan item {item.item_id}.[/agent.success]"
                )
            self.renderer.show_plan()
            return
        if args[0] == "done" and len(args) == 2:
            try:
                item = self.renderer.plan.complete(int(args[1]))
            except (ValueError, TypeError) as exc:
                self.console.print(f"[agent.error]Cannot complete item: {exc}[/agent.error]")
            else:
                self.console.print(
                    f"[agent.success]Completed plan item {item.item_id}.[/agent.success]"
                )
            self.renderer.show_plan()
            return
        self.console.print(
            "[agent.warning]Usage: /plan add <task> | /plan done <id> | /plan list[/agent.warning]"
        )

    def _theme_command(self, args: list[str]) -> None:
        if len(args) != 1:
            names = ", ".join(THEMES)
            self.console.print(f"[agent.info]Themes: {names}[/agent.info]")
            return
        try:
            palette = self.config_store.save_theme(args[0])
        except ValueError as exc:
            self.console.print(f"[agent.error]{exc}[/agent.error]")
            return
        self.palette = palette
        self.renderer.set_theme(palette)
        self.user_input.set_style(palette.prompt_style())
        self.console.print(
            f"[agent.success]Saved theme: {palette.name}[/agent.success]"
        )

    def _toolbar(self):
        from prompt_toolkit.formatted_text import FormattedText

        usage = self._usage
        if usage is None:
            context_text = "context —"
            context_style = "class:bottom-toolbar"
        else:
            ratio = min(1.0, usage.context_tokens / max(1, usage.context_limit))
            style = (
                "class:bottom-toolbar.context-critical"
                if ratio >= 0.9
                else "class:bottom-toolbar.context-warning"
                if ratio >= 0.75
                else "class:bottom-toolbar.context-good"
            )
            width = 8
            filled = round(ratio * width)
            full = "█" if self.unicode else "#"
            empty = "░" if self.unicode else "-"
            context_text = (
                f"context {full * filled}{empty * (width - filled)} "
                f"{usage.context_tokens:,}/{usage.context_limit:,}"
            )
            context_style = style
        branch = self.branch or "no-git"
        directory = self.project_root.name or str(self.project_root)
        return FormattedText(
            [
                ("class:bottom-toolbar", f" {self.model} | {directory} | {branch} | {self.permission_mode} | "),
                (context_style, context_text),
                ("class:bottom-toolbar", " | Esc interrupts while running"),
            ]
        )

    @staticmethod
    def _default_history_path() -> Path:
        return Path.home() / ".learning-agent" / "history"

    @staticmethod
    def _supports_unicode(encoding: str | None) -> bool:
        if not encoding:
            return False
        try:
            "✓…█░⠋".encode(encoding)
        except (LookupError, UnicodeEncodeError):
            return False
        return True

    @staticmethod
    def _read_git_branch(project_root: Path) -> str:
        try:
            result = subprocess.run(
                ["git", "rev-parse", "--abbrev-ref", "HEAD"],
                cwd=project_root,
                check=True,
                capture_output=True,
                text=True,
                timeout=1.5,
            )
        except (OSError, subprocess.SubprocessError):
            return ""
        branch = result.stdout.strip()
        return "" if branch == "HEAD" else branch


def create_terminal_ui(
    project_root: Path,
    model: str,
    palette: ThemePalette,
    *,
    permission_mode: str,
    config_store: UIConfigStore,
) -> PlainTerminalUI | RichTerminalUI:
    no_color = "NO_COLOR" in os.environ
    input_is_tty = getattr(sys.stdin, "isatty", lambda: False)()
    output_is_tty = getattr(sys.stdout, "isatty", lambda: False)()
    if no_color or not input_is_tty or not output_is_tty:
        return PlainTerminalUI()
    return RichTerminalUI(
        project_root,
        model,
        palette,
        permission_mode=permission_mode,
        config_store=config_store,
    )


class _InterruptKeyWatcher:
    def __init__(self, ui: RichTerminalUI) -> None:
        self.ui = ui
        self.stop_event = threading.Event()
        self.ready = threading.Event()
        self.thread: threading.Thread | None = None
        self.application: Application | None = None
        self.failure: Exception | None = None

    def __enter__(self):
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()
        if not self.ready.wait(timeout=3):
            self.stop_event.set()
            self.thread.join(timeout=1)
            raise RuntimeError("Timed out starting the terminal key listener.")
        if self.failure is not None:
            self.stop_event.set()
            self.thread.join(timeout=1)
            raise RuntimeError(str(self.failure)) from self.failure
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.stop_event.set()
        if self.thread is not None:
            self.thread.join(timeout=3)
            if self.thread.is_alive():
                raise RuntimeError("Terminal key listener did not stop cleanly.")
        if self.failure is not None and exc_type is None:
            raise RuntimeError(str(self.failure)) from self.failure

    def _run(self) -> None:
        try:
            with closing(create_input()) as prompt_input:
                bindings = KeyBindings()
                permission_active = Condition(lambda: self.ui.permission_pending)

                @bindings.add("escape")
                def interrupt(event) -> None:
                    self.ui.cancel_turn()

                @bindings.add("c-c")
                def interrupt_ctrl_c(event) -> None:
                    self.ui.cancel_turn()

                @bindings.add("c-d")
                def exit_ctrl_d(event) -> None:
                    self.ui.request_exit()

                @bindings.add("y", filter=permission_active)
                def allow_once(event) -> None:
                    self.ui.resolve_permission("allow_once")

                @bindings.add("a", filter=permission_active)
                def allow_session(event) -> None:
                    self.ui.resolve_permission("allow_session")

                @bindings.add("n", filter=permission_active)
                def deny(event) -> None:
                    self.ui.resolve_permission("deny")

                application = Application(
                    layout=Layout(Window(BufferControl(buffer=Buffer()))),
                    key_bindings=bindings,
                    input=prompt_input,
                    output=DummyOutput(),
                    full_screen=False,
                    erase_when_done=False,
                )
                self.application = application
                self.ready.set()

                def prepare() -> None:
                    application.create_background_task(self._stop_when_requested(application))

                application.run(pre_run=prepare, handle_sigint=False)
        except Exception as exc:
            self.failure = exc
            self.ui.cancel_turn()
        finally:
            self.ready.set()

    async def _stop_when_requested(self, application: Application) -> None:
        while not self.stop_event.is_set():
            await asyncio.sleep(0.05)
        if application.is_running:
            application.exit()
