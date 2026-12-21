from io import StringIO
from pathlib import Path
from types import SimpleNamespace

from prompt_toolkit.completion import CompleteEvent
from prompt_toolkit.document import Document
from rich.console import Console

from agent_cli.events import (
    PermissionDecision,
    PermissionRequest,
    TextDelta,
    ToolCallFinished,
    ToolCallStarted,
    TurnFinished,
    TurnStarted,
)
from agent_cli.permissions import PermissionManager
from agent_cli.tools import ToolRegistry
from agent_cli.ui.app import (
    PlainTerminalUI,
    _InterruptKeyWatcher,
    create_terminal_ui,
)
from agent_cli.ui.input import command_completer
from agent_cli.ui.renderer import PlainEventRenderer, RichEventRenderer
from agent_cli.ui.theme import THEMES, UIConfigStore


class FakeInput:
    def read_permission_decision(self) -> PermissionDecision:
        return PermissionDecision("allow_once")


class RecordingRenderer(PlainEventRenderer):
    def __init__(self) -> None:
        self.events = []
        super().__init__(output=StringIO(), error_output=StringIO())

    def handle(self, event) -> None:
        self.events.append(event)
        super().handle(event)


def test_plain_ui_resolves_permission_request_through_typed_event(
    tmp_path: Path,
) -> None:
    renderer = RecordingRenderer()
    ui = PlainTerminalUI(renderer=renderer, user_input=FakeInput())
    manager = PermissionManager(tmp_path, permission_resolver=ui.request_permission)
    registry = ToolRegistry(tmp_path, permission_manager=manager)

    result = registry.execute("Write", {"path": "hello.txt", "content": "hello"})

    assert result.startswith("Wrote ")
    assert (tmp_path / "hello.txt").read_text(encoding="utf-8") == "hello"
    assert isinstance(renderer.events[0], PermissionRequest)
    assert renderer.events[0].tool_name == "Write"
    assert "Permission required: Write" in renderer.error_output.getvalue()


def test_renderer_subscribes_to_streaming_text_events() -> None:
    output = StringIO()
    renderer = PlainEventRenderer(output=output, error_output=StringIO())

    renderer.handle(TextDelta("streamed"))

    assert output.getvalue() == "streamed"


def test_rich_renderer_records_markdown_tools_and_permission_panel() -> None:
    console = Console(file=StringIO(), record=True, width=80, force_terminal=False)
    renderer = RichEventRenderer(console, THEMES["dark"], unicode=False)

    renderer.handle(TurnStarted("demo"))
    renderer.handle(TextDelta("**Hello**"))
    renderer.handle(ToolCallStarted("call-1", "Read", {"path": "README.md"}))
    renderer.handle(
        ToolCallFinished(
            "call-1",
            "Read",
            "one\ntwo\nthree\nfour\nfive",
            "success",
        )
    )
    renderer.handle(
        PermissionRequest(
            "permission-1",
            "Write",
            "output.txt",
            "\n".join(f"+line {number}" for number in range(20)),
        )
    )
    renderer.handle(TurnFinished("complete"))
    rendered = console.export_text()

    assert "Hello" in rendered
    assert "Read" in rendered
    assert "... +1 lines" in rendered
    assert "allow once" in rendered
    assert "... 8 diff lines omitted" in rendered
    assert rendered.index("allow once") < rendered.index("diff lines omitted")
    renderer.set_theme(THEMES["light"])
    renderer.set_theme(THEMES["dark"])


def test_ui_config_persists_theme_and_plain_factory_falls_back(
    tmp_path: Path, monkeypatch
) -> None:
    config = UIConfigStore(tmp_path / "config.json")
    assert config.save_theme("colorblind-safe") == THEMES["colorblind-safe"]
    assert UIConfigStore(config.path).load_theme() == THEMES["colorblind-safe"]

    monkeypatch.setenv("NO_COLOR", "1")
    ui = create_terminal_ui(
        tmp_path,
        "test-model",
        THEMES["dark"],
        permission_mode="test",
        config_store=config,
    )
    assert isinstance(ui, PlainTerminalUI)


def test_each_theme_builds_render_and_prompt_styles() -> None:
    for palette in THEMES.values():
        palette.prompt_style()
        console = Console(file=StringIO(), record=True, force_terminal=False)
        renderer = RichEventRenderer(console, palette, unicode=False)
        renderer.show_welcome("test-session", "test-model")
        renderer.set_theme(palette)


def test_command_completer_includes_slash_in_matching_word() -> None:
    completions = list(
        command_completer().get_completions(
            Document("/h"),
            CompleteEvent(),
        )
    )

    assert [completion.text for completion in completions] == ["/help"]


def test_interrupt_watcher_closes_input_without_context_manager(
    monkeypatch,
) -> None:
    class CloseOnlyInput:
        closed = False

        def close(self) -> None:
            self.closed = True

    class FakeApplication:
        def __init__(self, **kwargs) -> None:
            pass

        def run(self, **kwargs) -> None:
            pass

    prompt_input = CloseOnlyInput()
    monkeypatch.setattr("agent_cli.ui.app.create_input", lambda: prompt_input)
    monkeypatch.setattr("agent_cli.ui.app.Application", FakeApplication)
    ui = SimpleNamespace(
        permission_pending=False,
        cancel_turn=lambda: None,
    )
    watcher = _InterruptKeyWatcher(ui)

    watcher._run()

    assert prompt_input.closed
    assert watcher.failure is None
