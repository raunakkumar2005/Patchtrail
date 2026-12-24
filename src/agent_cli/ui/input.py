from collections.abc import Callable, Iterable
from pathlib import Path

from prompt_toolkit.completion import CompleteEvent, Completer, Completion
from prompt_toolkit.document import Document
from prompt_toolkit.formatted_text import AnyFormattedText
from prompt_toolkit.styles import BaseStyle

from agent_cli.events import PermissionDecision
from agent_cli.ui.commands import COMMAND_META, SUBCOMMAND_META


class CommandCompleter(Completer):
    """Complete slash commands and their first argument, and nothing else."""

    def get_completions(
        self, document: Document, complete_event: CompleteEvent
    ) -> Iterable[Completion]:
        text = document.text_before_cursor
        if not text.startswith("/") or "\n" in text:
            return
        command, space, argument = text.partition(" ")
        if space:
            typed, options = argument, SUBCOMMAND_META.get(command.casefold(), {})
        else:
            typed = command
            options = {
                name + (" " if name in SUBCOMMAND_META else ""): description
                for name, description in COMMAND_META.items()
            }
        for option, description in options.items():
            if option.startswith(typed.casefold()) and option != typed:
                yield Completion(
                    option,
                    start_position=-len(typed),
                    display=option.strip(),
                    display_meta=description,
                )


def accept_line(buffer) -> bool:
    """Handle Enter. Return whether the line is ready to send."""
    state = buffer.complete_state
    if state is not None and state.current_completion is not None:
        needs_more = state.current_completion.text.endswith(" ")
        buffer.complete_state = None
        if needs_more:
            buffer.start_completion(select_first=False)
            return False
    return True


class PlainInput:
    def read_user_message(self) -> str | None:
        try:
            return input("\nyou> ")
        except EOFError:
            return None

    def read_permission_decision(self) -> PermissionDecision:
        while True:
            try:
                answer = input("[y] allow once  [a] always this session  [n] deny: ")
            except EOFError:
                return PermissionDecision("deny")
            choice = answer.strip().lower()
            if choice == "y":
                return PermissionDecision("allow_once")
            if choice == "a":
                return PermissionDecision("allow_session")
            if choice == "n":
                return PermissionDecision("deny")


class PromptInput:
    def __init__(
        self,
        history_path: Path,
        *,
        bottom_toolbar: Callable[[], AnyFormattedText],
        prompt_style: BaseStyle,
    ) -> None:
        from prompt_toolkit import PromptSession
        from prompt_toolkit.enums import DEFAULT_BUFFER
        from prompt_toolkit.filters import has_focus
        from prompt_toolkit.history import FileHistory
        from prompt_toolkit.key_binding import KeyBindings

        history_path.parent.mkdir(parents=True, exist_ok=True)
        bindings = KeyBindings()

        # The filter leaves Enter alone while searching history with Ctrl+R.
        @bindings.add("enter", filter=has_focus(DEFAULT_BUFFER))
        def submit(event) -> None:
            if accept_line(event.current_buffer):
                event.current_buffer.validate_and_handle()

        @bindings.add("c-j", filter=has_focus(DEFAULT_BUFFER))
        @bindings.add("escape", "enter", filter=has_focus(DEFAULT_BUFFER))
        def add_line(event) -> None:
            event.current_buffer.insert_text("\n")

        self._session = PromptSession(
            multiline=True,
            wrap_lines=True,
            history=FileHistory(str(history_path)),
            completer=CommandCompleter(),
            complete_while_typing=True,
            prompt_continuation=lambda width, _line, _wrapped: " " * width,
            reserve_space_for_menu=len(COMMAND_META) + 1,
            key_bindings=bindings,
            style=prompt_style,
        )
        self._bottom_toolbar = bottom_toolbar
        self._prompt_style = prompt_style

    def read_user_message(self) -> str | None:
        try:
            return self._session.prompt(
                "you> ",
                bottom_toolbar=self._bottom_toolbar,
                multiline=True,
                style=self._prompt_style,
            )
        except EOFError:
            return None
        except KeyboardInterrupt:
            return ""

    def set_style(self, prompt_style: BaseStyle) -> None:
        self._prompt_style = prompt_style
