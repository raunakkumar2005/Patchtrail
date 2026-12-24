import threading
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from prompt_toolkit.application import create_app_session
from prompt_toolkit.completion import CompleteEvent
from prompt_toolkit.document import Document
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from rich.console import Console

from agent_cli.events import (
    PermissionDecision,
    PermissionRequest,
    TextDelta,
    ToolCallFinished,
    ToolCallStarted,
    TurnFinished,
    TurnStarted,
    UsageUpdate,
)
from agent_cli.gemini import MissingKeyClient
from agent_cli.main import main
from agent_cli.permissions import PermissionManager
from agent_cli.tools import ToolRegistry
from agent_cli.ui.app import (
    PlainTerminalUI,
    RichTerminalUI,
    _InterruptKeyWatcher,
    _open_feedback,
    create_terminal_ui,
)
from agent_cli.ui.input import CommandCompleter, PromptInput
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
    assert "5 lines | /expand call-1" in rendered
    assert rendered.index("Hello") < rendered.index("Read README.md")
    assert "Write: output.txt" in rendered
    assert "+line 0" in rendered and "+line 19" in rendered
    assert "Working" not in rendered and "Thinking" not in rendered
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
        CommandCompleter().get_completions(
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


def rich_renderer(width: int = 80, **options) -> tuple[RichEventRenderer, Console]:
    console = Console(file=StringIO(), record=True, width=width, force_terminal=False)
    return RichEventRenderer(console, THEMES["dark"], unicode=False, **options), console


def test_turn_output_keeps_the_order_things_happened() -> None:
    renderer, console = rich_renderer()
    renderer.handle(TurnStarted("demo"))
    renderer.handle(TextDelta("First I look."))
    renderer.handle(ToolCallStarted("1-1", "Read", {"path": "a.py"}))
    renderer.handle(ToolCallFinished("1-1", "Read", "one\ntwo", "success"))
    renderer.handle(TextDelta("Then I explain."))
    renderer.handle(UsageUpdate(500, 1_000_000, 1200, 1000, 200))
    renderer.handle(TurnFinished("complete"))
    text = console.export_text()

    order = ["First I look.", "Read a.py", "Then I explain.", "1,200 tokens"]
    assert [text.index(item) for item in order] == sorted(map(text.index, order))
    assert "<1% of context used" in text


def test_denied_and_failed_tools_say_what_happened(tmp_path: Path) -> None:
    renderer, console = rich_renderer(project_root=tmp_path)
    renderer.handle(TurnStarted("demo"))
    renderer.handle(
        PermissionRequest("p", "Write", str(tmp_path / "notes.txt"), "--- a\n+++ b\n+hi")
    )
    renderer.handle(ToolCallFinished("1-1", "Write", "Denied by user: x", "denied"))
    output = "exit code: 1\n" + "\n".join(f"row {n}" for n in range(30))
    renderer.handle(ToolCallFinished("1-2", "Bash", output, "error"))
    renderer.handle(TurnFinished("complete"))
    text = console.export_text()

    assert "Write: notes.txt" in text and str(tmp_path) not in text
    assert "You did not allow this." in text
    assert "row 29" in text and "row 2\n" not in text


def test_long_approvals_are_marked_when_shortened() -> None:
    renderer, console = rich_renderer()
    diff = "\n".join(f"+line {number}" for number in range(230))
    renderer.handle(PermissionRequest("p", "Write", "a.txt", diff))
    text = console.export_text()

    assert "+line 199" in text and "30 more diff lines not shown" in text
    assert "allow once" in text


def test_issues_can_be_shown_again() -> None:
    renderer, console = rich_renderer()
    renderer.show_ranked_issues()
    assert "Run /oss issues" in console.export_text()
    payload = {
        "owner": "o", "repository": "r", "rate_limit_remaining": 4999,
        "issues": [{
            "number": 7, "title": "Fix [it] " + "in a long title " * 9, "score": {"total": 61},
            "claim_status": "open_pr", "url": "https://github.com/o/r/issues/7",
            "claim_evidence": [{"kind": "cross_referenced_pr_open", "number": 9,
                                "url": "https://github.com/o/r/pull/9"}],
        }],
    }
    renderer.show_ranked_issues(payload)
    console.export_text()
    renderer.show_ranked_issues()
    text = console.export_text()

    for expected in ("#7", "Fix [it]", "61", "open PR #9", "/oss plan o/r#7", "4,999"):
        assert expected in text
    row = next(line for line in text.splitlines() if "Fix [it]" in line)
    assert "#7" in row and "61" in row and "open PR #9" in row

    # The same number in a fork must not look like a local pull request.
    payload["issues"][0]["claim_evidence"][0]["url"] = "https://github.com/x/r/pull/9"
    renderer.show_ranked_issues(payload)
    text = console.export_text()
    assert "PR in another repo" in text and "#9" not in text
    assert "GITHUB_TOKEN" not in text

    renderer.show_ranked_issues({**payload, "rate_limit_remaining": 12})
    assert "Set GITHUB_TOKEN" in console.export_text()


@pytest.mark.parametrize(
    ("typed", "expected"),
    [
        ("/oss p", ["plan ", "pr-prep"]), ("/theme l", ["light"]), ("/o", ["/oss "]),
        ("read /h", []), ("hello", []), ("/oss plan fix", []),
    ],
)
def test_completion_covers_subcommands_only_in_commands(typed, expected) -> None:
    found = CommandCompleter().get_completions(Document(typed), CompleteEvent())
    assert [item.text for item in found] == expected


@pytest.mark.parametrize(
    ("keys", "expected"),
    [("hello\r", "hello"), ("one\ntwo\r", "one\ntwo"), ("one\x1b\rtwo\r", "one\ntwo")],
)
def test_enter_sends_and_other_keys_add_lines(tmp_path: Path, keys, expected) -> None:
    with create_pipe_input() as pipe, create_app_session(pipe, DummyOutput()):
        prompt = PromptInput(
            tmp_path / "history", bottom_toolbar=lambda: "",
            prompt_style=THEMES["dark"].prompt_style(),
        )
        pipe.send_text(keys)
        assert prompt.read_user_message() == expected


def run_plain(tmp_path: Path, monkeypatch, capsys, *lines: str) -> str:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr("sys.argv", ["patchtrail", "--project-root", str(tmp_path)])
    answers = iter([*lines, "/exit"])
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(answers))
    main()
    captured = capsys.readouterr()
    return captured.out + captured.err


def test_repository_commands_work_without_a_key(tmp_path, monkeypatch, capsys) -> None:
    (tmp_path / "app.py").write_text("def start(): pass\n", encoding="utf-8")
    output = run_plain(tmp_path, monkeypatch, capsys, "/oss map")
    assert "app.py" in output and "aistudio.google.com" not in output


@pytest.mark.parametrize("line", ["what is this?", "/oss summarize"])
def test_missing_key_is_explained_only_when_needed(
    tmp_path, monkeypatch, capsys, line
) -> None:
    output = run_plain(tmp_path, monkeypatch, capsys, line)
    assert "aistudio.google.com" in output
    assert "Permission required" not in output and "Error" not in output


def test_rich_ui_without_a_key_does_not_start_a_turn(tmp_path, monkeypatch) -> None:
    renderer, console = rich_renderer(width=100)
    ui = object.__new__(RichTerminalUI)
    ui.renderer, ui.console, ui.project_root = renderer, console, tmp_path
    ui.branch = ""
    ui._exit_requested = threading.Event()
    lines = iter(["what is this?", None])
    ui.user_input = SimpleNamespace(read_user_message=lambda: next(lines))
    ui.run(SimpleNamespace(llm=MissingKeyClient(), messages=[]), "session")
    text = console.export_text()
    assert "These work right away" in text and "no Gemini key" in text
    assert "need a Gemini API key" in text and "Goodbye." in text


@pytest.mark.parametrize("opens", [True, False])
def test_feedback_shows_a_link_with_only_version_details(monkeypatch, opens) -> None:
    opened = []
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setattr(
        "agent_cli.ui.app.webbrowser.open", lambda url: opened.append(url) or opens
    )
    output = StringIO()
    _open_feedback(PlainEventRenderer(output=output))
    query = parse_qs(urlsplit(opened[0]).query)
    assert set(query) == {"template", "version", "setup"}
    assert (Path(".github/ISSUE_TEMPLATE") / query["template"][0]).is_file()
    assert opened[0] in output.getvalue()
    assert ("Opened" in output.getvalue()) is opens
