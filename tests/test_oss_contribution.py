import json
import subprocess
import threading
from contextlib import nullcontext
from io import StringIO
from pathlib import Path
from types import SimpleNamespace

from rich.console import Console

from agent_cli.events import PermissionDecision
from agent_cli.oss.contribution import (
    CONTRIBUTION_CHECKLIST_SCHEMA,
    ContributionAnalyzer,
    ContributionChecklist,
    checklist_to_dict,
)
from agent_cli.oss.tools import register_oss_tools
from agent_cli.permissions import PermissionManager
from agent_cli.tools import ToolRegistry
from agent_cli.ui.app import PlainTerminalUI, RichTerminalUI
from agent_cli.ui.renderer import PlainEventRenderer, RichEventRenderer
from agent_cli.ui.theme import THEMES


def test_analyzer_extracts_document_evidence_ci_commands_and_commit_style(
    tmp_path: Path, monkeypatch
) -> None:
    (tmp_path / "CONTRIBUTING.md").write_text(
        "# Contributing\nRun pytest -q before opening a PR.\n"
        "All contributions need a DCO sign-off.\n"
        "AI-assisted contributions must be disclosed.\n",
        encoding="utf-8",
    )
    (tmp_path / "CODE_OF_CONDUCT.md").write_text(
        "# Code of Conduct\nBe respectful.\n", encoding="utf-8"
    )
    (tmp_path / "LICENSE").write_text("MIT License\n", encoding="utf-8")
    (tmp_path / ".github" / "workflows").mkdir(parents=True)
    (tmp_path / ".github" / "PULL_REQUEST_TEMPLATE.md").write_text(
        "## Summary\n", encoding="utf-8"
    )
    (tmp_path / ".github" / "ISSUE_TEMPLATE").mkdir()
    (tmp_path / ".github" / "ISSUE_TEMPLATE" / "bug.yml").write_text(
        "name: Bug report\n", encoding="utf-8"
    )
    (tmp_path / ".github" / "CODEOWNERS").write_text("* @maintainer\n", encoding="utf-8")
    (tmp_path / ".github" / "SECURITY.md").write_text(
        "# Security policy\nReport privately.\n", encoding="utf-8"
    )
    (tmp_path / ".github" / "workflows" / "checks.yml").write_text(
        "jobs:\n"
        "  checks:\n"
        "    steps:\n"
        "      - name: Test\n"
        "        run: pytest -q\n"
        "      - name: Lint\n"
        "        run: ruff check .\n"
        "      - name: Format check\n"
        "        run: black --check .\n"
        "      - name: Test matrix\n"
        "        run: uv run --locked tox run -e ${{ matrix.tox_env }}\n"
        "      - name: Configure bot\n"
        "        run: git config user.name \"pytest bot\"\n",
        encoding="utf-8",
    )

    def fake_git(command, **kwargs):
        assert command == ["git", "log", "-n", "40", "--format=%s"]
        return SimpleNamespace(
            stdout=(
                "feat: add parser\n"
                "fix(cli): handle empty input\n"
                "docs: explain setup\n"
            )
        )

    monkeypatch.setattr("agent_cli.oss.contribution.subprocess.run", fake_git)
    checklist = ContributionAnalyzer(tmp_path).analyze()
    findings = {finding.kind: finding for finding in checklist.documents}

    assert findings["contributing"].status == "found"
    assert findings["dco_cla"].paths == ["CONTRIBUTING.md"]
    assert findings["pull_request_template"].paths == [
        ".github/PULL_REQUEST_TEMPLATE.md"
    ]
    assert findings["pull_request_template"].evidence[0].excerpt == "## Summary"
    assert findings["issue_template"].paths == [
        ".github/ISSUE_TEMPLATE/bug.yml"
    ]
    assert findings["codeowners"].status == "found"
    assert findings["license"].status == "found"
    assert findings["security"].status == "found"
    assert {(item.category, item.command) for item in checklist.ci_commands} == {
        ("test", "pytest -q"),
        ("lint", "ruff check ."),
        ("format", "black --check ."),
        ("test", "uv run --locked tox run -e ${{ matrix.tox_env }}"),
    }
    assert checklist.commit_style.sample_count == 3
    assert any("Conventional Commit" in item for item in checklist.commit_style.observed_patterns)
    assert checklist.ai_policy.status == "found"
    assert checklist.ai_policy.warning is True
    assert checklist.ai_policy.evidence[0].line_start == 3
    assert checklist.summary.startswith("Found ")
    assert checklist_to_dict(checklist)["schema_version"] == 1
    console = Console(file=StringIO(), record=True, width=100, force_terminal=False)
    renderer = RichEventRenderer(console, THEMES["dark"], unicode=False)

    renderer.show_contribution_checklist(checklist)

    rendered = console.export_text()
    assert "Review AI/LLM contribution policy" in rendered
    assert "Contribution checklist JSON" in rendered
    assert "AI-assisted" in rendered
    assert "disclosed." in rendered


def test_analyzer_marks_ambiguous_ai_mention_and_missing_git_history(
    tmp_path: Path, monkeypatch
) -> None:
    (tmp_path / "README.md").write_text(
        "This project uses an AI assistant for documentation.\n",
        encoding="utf-8",
    )

    def no_git(command, **kwargs):
        raise subprocess.CalledProcessError(
            128,
            command,
            stderr="fatal: not a git repository",
        )

    monkeypatch.setattr("agent_cli.oss.contribution.subprocess.run", no_git)
    checklist = ContributionAnalyzer(tmp_path).analyze()

    assert checklist.ai_policy.status == "ambiguous"
    assert checklist.ai_policy.warning is True
    assert checklist.ai_policy.evidence[0].path == "README.md"
    assert checklist.commit_style.sample_count == 0
    assert "not a git repository" in checklist.commit_style.observed_patterns[0]


def test_oss_tool_is_registered_and_read_only_permission_is_applied(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(
        "agent_cli.oss.contribution.subprocess.run",
        lambda command, **kwargs: SimpleNamespace(stdout=""),
    )
    registry = ToolRegistry(
        tmp_path,
        permission_manager=PermissionManager(tmp_path),
    )
    register_oss_tools(registry, ContributionAnalyzer(tmp_path))

    execution = registry.execute_with_status("OSSAnalyze", {})

    assert execution.outcome == "success"
    checklist = ContributionChecklist.from_dict(json.loads(execution.result))
    assert checklist.repository == tmp_path.name
    assert registry.tools["OSSAnalyze"].spec.parameters == {
        "type": "object",
        "properties": {},
        "required": [],
    }
    outside = registry.execute_with_status("OSSAnalyze", {"path": ".."})
    assert outside.outcome == "denied"
    assert "path must stay inside the project root" in outside.result
    assert CONTRIBUTION_CHECKLIST_SCHEMA["title"] == "ContributionChecklist"


def test_rich_oss_slash_command_runs_registered_tool(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(
        "agent_cli.oss.contribution.subprocess.run",
        lambda command, **kwargs: SimpleNamespace(stdout=""),
    )
    registry = ToolRegistry(
        tmp_path,
        permission_manager=PermissionManager(tmp_path),
    )
    register_oss_tools(registry, ContributionAnalyzer(tmp_path))
    console = Console(file=StringIO(), record=True, width=100, force_terminal=False)
    ui = object.__new__(RichTerminalUI)
    ui._agent = SimpleNamespace(tools=registry)
    ui._cancel = threading.Event()
    monkeypatch.setattr("agent_cli.ui.app._InterruptKeyWatcher", nullcontext)
    ui.console = console
    ui.renderer = RichEventRenderer(console, THEMES["dark"], unicode=False)

    should_exit = ui._run_command("/oss analyze")

    assert should_exit is False
    rendered = console.export_text()
    assert "Contribution summary" in rendered
    assert "Contribution checklist JSON" in rendered


def test_plain_oss_slash_command_runs_without_model_request(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(
        "agent_cli.oss.contribution.subprocess.run",
        lambda command, **kwargs: SimpleNamespace(stdout=""),
    )
    registry = ToolRegistry(
        tmp_path,
        permission_manager=PermissionManager(tmp_path),
    )
    register_oss_tools(registry, ContributionAnalyzer(tmp_path))

    class ScriptedInput:
        messages = iter(["/oss analyze", "/exit"])

        def read_user_message(self) -> str | None:
            return next(self.messages, None)

        def read_permission_decision(self) -> PermissionDecision:
            return PermissionDecision("deny")

    output = StringIO()
    renderer = PlainEventRenderer(output=output, error_output=StringIO())
    ui = PlainTerminalUI(renderer=renderer, user_input=ScriptedInput())
    agent = SimpleNamespace(tools=registry, run_turn=lambda _: None)

    ui.run(agent, "test-session")

    assert "Found " in output.getvalue()
    assert '"schema_version": 1' in output.getvalue()
