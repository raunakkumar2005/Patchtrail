import sys
from collections.abc import Iterator, Sequence
from pathlib import Path

import pytest

from agent_cli.agent import CodingAgent
from agent_cli.main import main
from agent_cli.prompt import PromptAssemblyError, build_system_prompt
from agent_cli.sessions import SessionStore, SessionStoreError
from agent_cli.types import LLMEvent, Message, ToolSpec


class ReplyLLM:
    def stream(
        self, messages: Sequence[Message], tools: Sequence[ToolSpec]
    ) -> Iterator[LLMEvent]:
        yield LLMEvent(kind="text_delta", text="Saved reply.")


def test_session_jsonl_round_trip_and_agent_persistence(tmp_path: Path) -> None:
    store = SessionStore(tmp_path)
    session_id = store.create()
    agent = CodingAgent(
        ReplyLLM(),
        project_root=tmp_path,
        system_prompt="Test system prompt.",
        session_store=store,
        session_id=session_id,
    )

    agent.run_turn("Remember this request.")

    saved = store.load(session_id)
    session_file = store.directory / f"{session_id}.jsonl"
    assert saved == agent.messages
    assert len(session_file.read_text(encoding="utf-8").splitlines()) == len(saved)
    assert saved[0].content == "Test system prompt."
    assert saved[-2] == Message(role="user", content="Remember this request.")
    assert saved[-1] == Message(role="assistant", content="Saved reply.")


def test_session_listing_includes_recent_activity_and_user_preview(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path)
    session_id = store.create()
    store.save(
        session_id,
        [
            Message(role="system", content="system"),
            Message(role="user", content="Summarize this project."),
        ],
    )

    info = store.list_sessions()[0]

    assert info.session_id == session_id
    assert info.message_count == 2
    assert info.preview == "Summarize this project."


def test_malformed_session_is_reported_with_line_number(tmp_path: Path) -> None:
    store = SessionStore(tmp_path)
    session_id = store.create()
    path = store.directory / f"{session_id}.jsonl"
    path.write_text('{"role":"system","content":"ok"}\n{bad json}\n', encoding="utf-8")

    with pytest.raises(SessionStoreError, match="line 2"):
        store.load(session_id)


def test_session_ids_cannot_escape_storage_directory(tmp_path: Path) -> None:
    store = SessionStore(tmp_path)

    with pytest.raises(SessionStoreError, match="Invalid session ID"):
        store.load("..\\outside")


def test_project_notes_are_included_in_named_prompt_sections(tmp_path: Path) -> None:
    (tmp_path / "AGENT.md").write_text(
        "Use pytest and keep modules small.", encoding="utf-8"
    )

    prompt = build_system_prompt(tmp_path)

    assert "## Base instructions" in prompt
    assert "## Environment" in prompt
    assert f"Project root: {tmp_path.resolve()}" in prompt
    assert "## Project notes (AGENT.md)" in prompt
    assert "Use pytest and keep modules small." in prompt


def test_project_notes_symlink_cannot_escape_root(tmp_path: Path) -> None:
    external_notes = tmp_path.parent / f"{tmp_path.name}-outside-AGENT.md"
    external_notes.write_text("outside instructions", encoding="utf-8")
    try:
        (tmp_path / "AGENT.md").symlink_to(external_notes)
    except OSError:
        external_notes.unlink(missing_ok=True)
        pytest.skip("Symlink creation is not available in this environment.")
    try:
        with pytest.raises(PromptAssemblyError, match="outside the project root"):
            build_system_prompt(tmp_path)
    finally:
        external_notes.unlink(missing_ok=True)


def test_list_sessions_does_not_require_a_gemini_api_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        sys,
        "argv",
        ["agent-cli", "--project-root", str(tmp_path), "--list-sessions"],
    )
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    main()

    assert "No saved sessions" in capsys.readouterr().out
