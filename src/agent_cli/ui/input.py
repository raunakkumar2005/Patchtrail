from collections.abc import Callable
from pathlib import Path

from prompt_toolkit.completion import WordCompleter
from prompt_toolkit.formatted_text import AnyFormattedText
from prompt_toolkit.styles import BaseStyle

from agent_cli.events import PermissionDecision
from agent_cli.ui.commands import COMMAND_META


def command_completer() -> WordCompleter:
    return WordCompleter(
        list(COMMAND_META),
        meta_dict=COMMAND_META,
        ignore_case=True,
        WORD=True,
    )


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
        from prompt_toolkit.history import FileHistory
        from prompt_toolkit.key_binding import KeyBindings

        history_path.parent.mkdir(parents=True, exist_ok=True)
        bindings = KeyBindings()

        @bindings.add("escape", "enter")
        def submit_multiline(event) -> None:
            event.current_buffer.validate_and_handle()

        self._session = PromptSession(
            multiline=True,
            wrap_lines=True,
            history=FileHistory(str(history_path)),
            completer=command_completer(),
            complete_while_typing=True,
            prompt_continuation=lambda width, line_number, is_soft_wrap: " " * min(
                width, 4
            ),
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
