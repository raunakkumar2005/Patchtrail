import asyncio
import difflib
import json
import os
import shlex
import subprocess
import sys
import threading
import uuid
import webbrowser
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

from agent_cli.agent import AgentInterrupted, AgentLoopError, CodingAgent
from agent_cli.events import (
    AgentEvent,
    Error,
    EventSink,
    PermissionDecision,
    PermissionRequest,
    TurnFinished,
    UsageUpdate,
)
from agent_cli.gemini import API_KEY_HELP, MissingKeyClient
from agent_cli.llm import LLMError
from agent_cli.oss.tools import ContributionToolError, run_oss_analyze
from agent_cli.sessions import SessionInfo, SessionStoreError
from agent_cli.ui.commands import (
    COMMAND_ACTIVITY,
    COMMAND_META,
    COMMAND_NAMES,
    HELP_MARKDOWN,
    STOPPABLE_COMMANDS,
    CommandUsageError,
    feedback_url,
    parse_oss_command,
)
from agent_cli.ui.input import PlainInput, PromptInput
from agent_cli.ui.renderer import (
    PlainEventRenderer,
    RichEventRenderer,
    context_percent,
)
from agent_cli.ui.theme import THEMES, ThemePalette, UIConfigStore


def _has_key(agent: CodingAgent) -> bool:
    return not isinstance(getattr(agent, "llm", None), MissingKeyClient)


def _open_feedback(renderer: PlainEventRenderer | RichEventRenderer) -> None:
    url = feedback_url()
    # Without a desktop, webbrowser may start a text browser in this terminal.
    has_desktop = sys.platform in {"win32", "darwin"} or bool(
        os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
    )
    try:
        opened = has_desktop and webbrowser.open(url)
    except (OSError, webbrowser.Error):
        opened = False
    renderer.show_message(
        "Opened the feedback form in your browser. If you cannot see it, use this link:"
        if opened
        else "Open this link to give feedback:"
    )
    renderer.show_message(url)
    renderer.show_message(
        "It fills in your Patchtrail, system, and Python versions. "
        "Nothing is sent until you submit the form."
    )


def _show_oss_analysis(
    agent: CodingAgent,
    renderer: PlainEventRenderer | RichEventRenderer,
) -> None:
    try:
        with renderer.working(COMMAND_ACTIVITY["OSSAnalyze"]):
            checklist = run_oss_analyze(agent.tools)
    except ContributionToolError as exc:
        renderer.handle(Error(f"/oss analyze failed: {exc}"))
        return
    renderer.show_contribution_checklist(checklist)


def _run_oss_tool(
    agent: CodingAgent,
    renderer: PlainEventRenderer | RichEventRenderer,
    name: str,
    arguments: dict[str, object] | None = None,
) -> bool:
    if name == "OSSAnalyze":
        _show_oss_analysis(agent, renderer)
        return True
    if name == "OSSSummarize" and not _has_key(agent):
        renderer.show_message(API_KEY_HELP)
        return False
    command = COMMAND_NAMES[name]
    with renderer.working(COMMAND_ACTIVITY[name], can_stop=name in STOPPABLE_COMMANDS):
        execution = agent.tools.execute_with_status(name, arguments or {})
    if execution.result.startswith("Denied by user"):
        renderer.handle(Error(f"{command} was interrupted: you did not allow it."))
        return False
    if execution.outcome != "success":
        reason = execution.result.removeprefix(f"Error running {name}: ")
        renderer.handle(Error(f"{command} failed: {reason.removeprefix('Error: ')}"))
        return False
    try:
        payload = json.loads(execution.complete)
    except json.JSONDecodeError as exc:
        renderer.handle(Error(f"{command} returned invalid JSON: {exc}"))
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
            if user_text.strip().lower() == "/feedback":
                _open_feedback(self.renderer)
                continue
            if user_text.strip().lower().startswith("/oss"):
                try:
                    name, arguments = parse_oss_command(user_text)
                    _run_oss_tool(agent, self.renderer, name, arguments)
                except CommandUsageError as exc:
                    self.emit(Error(str(exc)))
                except KeyboardInterrupt:
                    self.emit(Error("Command interrupted by Ctrl+C."))
                continue
            if not _has_key(agent):
                self.renderer.show_message(API_KEY_HELP)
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
            highlight=False,
        )
        self.unicode = self._supports_unicode(self.console.encoding)
        self.renderer = RichEventRenderer(
            self.console,
            palette,
            unicode=self.unicode,
            project_root=self.project_root,
        )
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
            self.renderer.permission_answered()
            with self._permission_lock:
                self._pending_permission = None

    def is_cancelled(self) -> bool:
        return self._cancel.is_set()

    def show_progress(self, done: int, total: int) -> None:
        self.renderer.set_activity(
            f"Summarizing files {done}/{total}" if done < total else "Combining summaries"
        )

    def confirm_external_send(self) -> bool:
        decision = self.request_permission(
            PermissionRequest(
                request_id=str(uuid.uuid4()),
                tool_name="Private repository",
                resource="send source code to the model provider for summarization",
            )
        )
        return decision.choice != "deny"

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
        if not _has_key(agent):
            self.model = "no Gemini key"
        self.renderer.show_welcome(
            session_id,
            self.model,
            branch=self.branch,
            resumed=self._conversation_length(agent),
            has_key=_has_key(agent),
        )
        while not self._exit_requested.is_set():
            # A command or an approved tool may have switched branches.
            self.branch = self._read_git_branch(self.project_root)
            self.console.print()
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
            if not _has_key(agent):
                self.renderer.show_message(API_KEY_HELP, "agent.warning")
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
        self.renderer.show_goodbye(
            self._resume_command(session_id) if self._conversation_length(agent) else ""
        )

    @staticmethod
    def _conversation_length(agent: CodingAgent) -> int:
        return sum(message.role != "system" for message in agent.messages)

    def _resume_command(self, session_id: str) -> str:
        command = f"patchtrail --resume {session_id}"
        if self.project_root != Path.cwd().resolve():
            command += f' --project-root "{self.project_root}"'
        return command

    def _run_command(self, command_text: str) -> bool:
        if command_text.split(maxsplit=1)[0].casefold() == "/oss":
            self._oss_command(command_text)
            return False
        try:
            parts = shlex.split(command_text)
        except ValueError:
            # An apostrophe in ordinary text is not a quoting mistake.
            parts = command_text.split()
        if not parts:
            return False
        command, *args = parts
        command = command.casefold()
        if command in {"/exit", "/quit"}:
            return True
        if command == "/help":
            self.renderer.show_help(HELP_MARKDOWN)
        elif command == "/clear":
            self.renderer.clear()
        elif command == "/expand":
            if not self.renderer.expand_tool(*args[:1]):
                ids = ", ".join(self.renderer.tool_ids())
                self.renderer.show_message(
                    f"No such tool output. Try one of: {ids}"
                    if ids
                    else "There is no tool output to expand yet.",
                    "agent.warning",
                )
        elif command == "/plan":
            self._plan_command(args)
        elif command == "/feedback":
            _open_feedback(self.renderer)
        elif command == "/tree":
            self.renderer.show_repository_tree(self.project_root)
        elif command == "/issues":
            self.renderer.show_ranked_issues()
        elif command == "/theme":
            self._theme_command(args)
        else:
            close = difflib.get_close_matches(command.casefold(), COMMAND_META, n=1)
            hint = f"Did you mean {close[0]}?" if close else "Type /help to see them all."
            self.renderer.show_message(f"There is no {command} command. {hint}", "agent.error")
        return False

    def _oss_command(self, command_text: str) -> None:
        if self._agent is None:
            self.console.print(
                "[agent.error]OSS tools are not available in this session.[/agent.error]"
            )
            return
        try:
            name, arguments = parse_oss_command(command_text)
        except CommandUsageError as exc:
            self.renderer.show_message(str(exc), "agent.warning")
            return
        self._cancel.clear()
        try:
            # The watcher is what answers permission prompts and handles Esc.
            with _InterruptKeyWatcher(self):
                _run_oss_tool(self._agent, self.renderer, name, arguments)
        except KeyboardInterrupt:
            self.cancel_turn()
            self.emit(Error("Command interrupted by Ctrl+C."))
        except RuntimeError as exc:
            self.emit(Error(f"Terminal input watcher failed: {exc}"))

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
            self.renderer.show_message(
                f"Current theme: {self.palette.name}. Use /theme with one of: {names}",
                "agent.info",
            )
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
            f"[agent.success]Theme changed to {palette.name}.[/agent.success]"
        )

    def _toolbar(self):
        from prompt_toolkit.formatted_text import FormattedText

        separator = " · " if self.unicode else " | "
        directory = self.project_root.name or str(self.project_root)
        branch = self.branch or "no Git branch"
        if len(branch) > 40:
            branch = branch[:37] + "..."
        parts = [directory, branch, self.model]
        if self.permission_mode:
            parts.append(self.permission_mode)
        fragments = [("class:bottom-toolbar", " " + separator.join(parts))]
        usage = self._usage
        if usage is not None:
            ratio = usage.context_tokens / max(1, usage.context_limit)
            style = (
                "class:bottom-toolbar.context-critical"
                if ratio >= 0.9
                else "class:bottom-toolbar.context-warning"
                if ratio >= 0.75
                else "class:bottom-toolbar"
            )
            fragments.append(
                (style, f"{separator}{context_percent(usage)} of context used")
            )
        return FormattedText(fragments)

    @staticmethod
    def _default_history_path() -> Path:
        return Path.home() / ".learning-agent" / "history"

    @staticmethod
    def _supports_unicode(encoding: str | None) -> bool:
        if not encoding:
            return False
        try:
            "✓✗…·⠋".encode(encoding)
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
                text=True, encoding="utf-8", errors="replace",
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
                @bindings.add("Y", filter=permission_active)
                def allow_once(event) -> None:
                    self.ui.resolve_permission("allow_once")

                @bindings.add("a", filter=permission_active)
                @bindings.add("A", filter=permission_active)
                def allow_session(event) -> None:
                    self.ui.resolve_permission("allow_session")

                @bindings.add("n", filter=permission_active)
                @bindings.add("N", filter=permission_active)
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
