"""End-to-end checks of /oss commands against real temporary Git repositories."""

import json
import re
import subprocess
import time
from io import StringIO
from pathlib import Path

import httpx
import pytest
from prompt_toolkit.input import create_pipe_input
from rich.console import Console

from agent_cli.events import PermissionDecision
from agent_cli.oss import issues
from agent_cli.oss.contribution import ContributionAnalyzer
from agent_cli.oss.github import github_repository, parse_issue_reference
from agent_cli.oss.issues import GitHubError, IssueFinder, is_beginner_label
from agent_cli.oss.prep import ChangedFile, OSSPreparation
from agent_cli.oss.tools import register_prep_tools, register_repo_tools
from agent_cli.permissions import PermissionManager, PermissionRule
from agent_cli.sessions import SessionStore
from agent_cli.tools import ToolRegistry
from agent_cli.ui.app import RichTerminalUI
from agent_cli.ui.commands import CommandUsageError, parse_oss_command
from agent_cli.ui.renderer import PlainEventRenderer, RichEventRenderer
from agent_cli.ui.theme import THEMES, UIConfigStore


def git(root: Path, *arguments: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=T", "-c", "user.email=t@example.com", *arguments],
        cwd=root, check=True, capture_output=True, text=True, encoding="utf-8",
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    (root / "decoder.py").write_text("def decode():\n    pass\n", newline="\n")
    git(root, "add", ".")
    git(root, "commit", "-qm", "init")
    return root


def workflow(root: Path, *commands: str) -> None:
    folder = root / ".github" / "workflows"
    folder.mkdir(parents=True, exist_ok=True)
    steps = "".join(f"      - run: {command}\n" for command in commands)
    (folder / "ci.yml").write_text(f"jobs:\n  a:\n    steps:\n{steps}")


def prep_registry(root: Path, seen: list, *rules, choice="allow_once") -> ToolRegistry:
    def resolve(request):
        seen.append(request)
        return PermissionDecision(choice)

    manager = PermissionManager(root, rules=list(rules), permission_resolver=resolve)
    registry = ToolRegistry(root, permission_manager=manager)
    register_prep_tools(registry, project_root=root)
    return registry


@pytest.fixture
def fake_shell(monkeypatch) -> list[str]:
    """Record CI commands, and fail the ones containing "bad"."""
    ran: list[str] = []

    def run(_self, command: str) -> tuple[int, str]:
        ran.append(command)
        return (1, "x" * 15_000 + "\nboom") if "bad" in command else (0, "ok")

    monkeypatch.setattr(OSSPreparation, "_run_command", run)
    return ran


# Slash command parsing


def test_plan_text_keeps_apostrophes_quotes_and_newlines() -> None:
    text = "Client can't decode \"gzip\"\nSecond line"
    assert parse_oss_command(f"/oss plan {text}") == ("OSSPlan", {"issue": text})


@pytest.mark.parametrize(
    "command", ["/oss", "/oss nope", "/oss map x", "/oss history x", "/oss plan",
                "/oss issues flask", "/oss issues a/b/c"],
)
def test_bad_oss_commands_explain_usage(command: str) -> None:
    with pytest.raises(CommandUsageError, match="Usage"):
        parse_oss_command(command)


def test_counted_and_issue_commands() -> None:
    assert parse_oss_command("/oss history 5") == ("OSSHistory", {"sample_size": 5})
    assert parse_oss_command("/OSS issues a/b") == (
        "OSSIssues", {"owner": "a", "repository": "b"},
    )


# Planning


def test_issue_references() -> None:
    for text in ("123", "#123"):
        reference = parse_issue_reference(text)
        assert reference and (reference.number, reference.owner) == (123, None)
    for text in ("a/b#7", "https://github.com/a/b/issues/7#issuecomment-1"):
        reference = parse_issue_reference(text)
        assert reference and (reference.owner, reference.repository) == ("a", "b")
    assert parse_issue_reference("Fix #123 in parser") is None


@pytest.mark.parametrize(
    "url", ["https://github.com/a/b.c.git", "git@github.com:a/b.c.git",
            "https://github.com/a/b.c"],
)
def test_repository_comes_from_upstream_then_origin(repo: Path, url: str) -> None:
    assert github_repository(repo) is None
    git(repo, "remote", "add", "origin", url)
    assert github_repository(repo) == ("a", "b.c")
    git(repo, "remote", "add", "upstream", "https://github.com/up/b.git")
    assert github_repository(repo) == ("up", "b")


def test_plan_by_number_fetches_issue_and_can_be_repeated(
    repo: Path, monkeypatch
) -> None:
    git(repo, "remote", "add", "origin", "https://github.com/a/b.git")
    asked = []

    def fetch(_self, owner, name, number):
        asked.append((owner, name, number))
        return "Client can't decode gzip", "The decode function fails."

    monkeypatch.setattr(IssueFinder, "fetch_issue", fetch)
    draft = OSSPreparation(repo).plan("123")

    assert asked == [("a", "b", 123)]
    assert draft.branch == "issue-123-client-can-t-decode-gzip"
    assert [item.path for item in draft.relevant_files] == ["decoder.py"]

    git(repo, "switch", "-q", "main")
    assert OSSPreparation(repo).plan("123").branch == draft.branch
    assert git(repo, "branch", "--show-current") == draft.branch


def test_failed_issue_lookup_creates_no_branch(repo: Path) -> None:
    seen: list = []
    result = prep_registry(repo, seen).execute_with_status("OSSPlan", {"issue": "123"})
    assert result.outcome == "error"
    assert "Paste the issue title" in result.result
    assert git(repo, "branch", "--show-current") == "main"


def test_plan_withholds_protected_files(repo: Path) -> None:
    (repo / "secret.py").write_text("decode = 'TOPSECRET'\n")
    rule = PermissionRule("Read", "deny", re.compile(r"secret\.py$"))
    result = prep_registry(repo, [], rule).execute(
        "OSSPlan", {"issue": "decode fails", "requested_files": ["secret.py"]}
    )
    assert "TOPSECRET" not in result
    assert "withheld by a permission rule" in result


# PR preparation


def test_pr_prep_prompt_lists_exact_commands_and_skips_unsafe_ones(
    repo: Path, fake_shell
) -> None:
    workflow(
        repo, "pytest -q", "pytest ${{ matrix.args }}", "black .", "black --check .",
        "ruff check --fix .", "mypy src",
    )
    seen: list = []
    execution = prep_registry(repo, seen).execute_with_status("OSSPRPrep", {})

    assert sorted(fake_shell) == ["black --check .", "mypy src", "pytest -q"]
    will_run, _, will_skip = seen[0].preview.partition("Will skip:")
    assert all(command in will_run for command in fake_shell)
    for skipped in ("matrix.args", "black .", "ruff check --fix"):
        assert skipped in will_skip
    statuses = {
        run["command"]: run["status"]
        for run in json.loads(execution.complete)["commands"]
    }
    assert statuses["black ."] == "skipped"
    assert statuses["pytest -q"] == "passed"


def test_session_approval_does_not_cover_new_ci_commands(
    repo: Path, fake_shell
) -> None:
    workflow(repo, "pytest -q")
    seen: list = []
    registry = prep_registry(repo, seen, choice="allow_session")
    registry.execute("OSSPRPrep", {})
    registry.execute("OSSPRPrep", {})
    assert len(seen) == 1
    workflow(repo, "pytest -q", "pytest --evil")
    registry.execute("OSSPRPrep", {})
    assert len(seen) == 2


def test_pr_prep_respects_bash_deny_rules(repo: Path, fake_shell) -> None:
    workflow(repo, "pytest -q", "mypy src")
    rule = PermissionRule("Bash", "deny", re.compile("mypy"))
    prep_registry(repo, [], rule).execute("OSSPRPrep", {})
    assert fake_shell == ["pytest -q"]


def test_pr_prep_drafts_from_real_changes_and_results(repo: Path, fake_shell) -> None:
    workflow(repo, "pytest -q", "mypy bad")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "ci")
    git(repo, "switch", "-qc", "issue-7-decode-gzip-responses")
    (repo / "decoder.py").write_text("def decode():\n    return 1\n", newline="\n")
    (repo / "new.py").write_text("x = 1\n")
    execution = prep_registry(repo, []).execute_with_status("OSSPRPrep", {})
    payload = json.loads(execution.complete)

    assert json.loads(execution.result)["branch"] == payload["branch"]
    assert payload["commit_message"] == "Decode gzip responses"
    draft = payload["pr_draft"]
    assert "Related issue: #7" in draft
    assert "`decoder.py` (+1 -1)" in draft
    assert "`new.py`" in draft
    assert "`pytest -q`: passed" in draft
    assert "`mypy bad`: failed (exit code 1)" in draft
    assert "Commands: 1 passed, 1 failed, 0 skipped." in payload["checklist"]
    assert not any(".agent" in item["path"] for item in payload["changed_files"])


def test_commit_kind_follows_changed_files() -> None:
    message = OSSPreparation._commit_message
    examples = ["feat: a", "fix(core): b"]
    assert message(examples, "x", [ChangedFile("docs/a.md", 1, 0)]).startswith("docs: ")
    assert message(examples, "x", [ChangedFile("tests/test_a.py", 1, 0)]).startswith("test: ")
    assert message(examples, "x", [ChangedFile("a.py", 1, 0)]) == "fix: update a.py"
    assert message([], "main", []) == "Describe your change"


def test_ci_line_continuations_are_joined(repo: Path) -> None:
    folder = repo / ".github" / "workflows"
    folder.mkdir(parents=True)
    (folder / "ci.yml").write_text(
        "jobs:\n  a:\n    steps:\n      - run: |\n          pytest \\\n"
        "            --cov\n          mypy src\n"
    )
    commands = ContributionAnalyzer(repo).analyze().ci_commands
    assert {item.command for item in commands} == {"pytest --cov", "mypy src"}


def test_real_command_run_reports_output(repo: Path) -> None:
    if OSSPreparation._find_bash() is None:
        pytest.skip("Bash is unavailable")
    code, output = OSSPreparation(repo)._run_command("echo caf\u00e9; exit 3")
    assert (code, output) == (3, "stdout:\ncaf\u00e9\n")


def test_agent_directory_is_ignored_by_git(repo: Path) -> None:
    SessionStore(repo).create()
    assert (repo / ".agent" / "sessions").is_dir()
    assert git(repo, "status", "--porcelain", "--untracked-files=all") == ""


# Rendering and prompts


def test_renderers_show_pr_prep_results() -> None:
    payload = {
        "branch": "issue-7", "commit_message": "Fix it", "pr_draft": "## Summary",
        "checklist": ["Commands: 0 passed, 1 failed, 1 skipped."],
        "commands": [
            {"category": "test", "command": "pytest [x]", "status": "failed",
             "exit_code": 1, "output": "boom"},
            {"category": "lint", "command": "black .", "status": "skipped",
             "note": "may rewrite files"},
        ],
    }
    plain = StringIO()
    PlainEventRenderer(output=plain).show_pr_prep(payload)
    console = Console(file=StringIO(), record=True, width=120)
    RichEventRenderer(console, THEMES["dark"], unicode=False).show_pr_prep(payload)
    for text in (plain.getvalue(), console.export_text()):
        for expected in ("pytest [x]", "failed, exit 1", "boom", "may rewrite files",
                         "Fix it", "1 skipped."):
            assert expected in text


def test_rich_slash_command_can_answer_its_permission_prompt(
    repo: Path, tmp_path: Path, monkeypatch
) -> None:
    """Without a key listener this prompt would wait forever."""
    ui = object.__new__(RichTerminalUI)
    console = Console(file=StringIO(), record=True, width=120)
    monkeypatch.setattr(RichTerminalUI, "_default_history_path", lambda _s: tmp_path / "h")
    monkeypatch.setattr("agent_cli.ui.app.Console", lambda **_kwargs: console)
    monkeypatch.setattr("agent_cli.ui.app.PromptInput", lambda *a, **k: None)
    ui.__init__(
        repo, "model", THEMES["dark"], permission_mode="test",
        config_store=UIConfigStore(tmp_path / "config.json"),
    )
    manager = PermissionManager(repo, permission_resolver=ui.request_permission)
    registry = ToolRegistry(repo, permission_manager=manager)
    register_prep_tools(registry, project_root=repo)
    ui._agent = type("Agent", (), {"tools": registry})()

    with create_pipe_input() as keys:
        monkeypatch.setattr("agent_cli.ui.app.create_input", lambda: keys)
        original = ui.renderer.handle

        def handle(event) -> None:
            original(event)
            if type(event).__name__ == "PermissionRequest":
                keys.send_text("y")

        monkeypatch.setattr(ui.renderer, "handle", handle)
        ui._run_command("/oss plan decode can't work")

    assert git(repo, "branch", "--show-current") == "oss-decode-can-t-work"
    assert "Plan: oss-decode-can-t-work" in console.export_text()


# GitHub issues


class FakeGitHub:
    def __init__(self, monkeypatch) -> None:
        self.labels = [{"name": "bug"}, {"name": "E-easy"}, {"name": "help wanted"}]
        self.issues: dict[str, list] = {}
        self.timeline_status = 200
        self.status = 200
        self.remaining = 50
        self.calls: list[str] = []
        monkeypatch.setattr(issues.httpx.Client, "get", lambda _client, url, **options: self.get(url, **options))

    @staticmethod
    def issue(number: int, label: str) -> dict:
        return {
            "number": number, "title": f"Issue {number}", "labels": [{"name": label}],
            "assignees": [], "comments": 1, "updated_at": "2026-12-01T00:00:00Z",
        }

    def get(self, url, *, params, headers, **_kwargs):
        kind = url.rsplit("/", 1)[1]
        self.calls.append(kind)
        status, body = self.status, []
        if status == 200 and kind == "labels":
            body = self.labels
        elif status == 200 and kind == "issues":
            everything = self.issues.get(params["labels"], [])
            start = (params["page"] - 1) * params["per_page"]
            body = everything[start : start + params["per_page"]]
        elif kind == "timeline":
            status = self.timeline_status if status == 200 else status
        return httpx.Response(
            status, json=body, headers={"x-ratelimit-remaining": str(self.remaining)}
        )


def test_issue_search_queries_each_label_and_paginates(tmp_path, monkeypatch) -> None:
    github = FakeGitHub(monkeypatch)
    github.issues = {
        "help wanted": [github.issue(n, "help wanted") for n in range(1, 151)],
        "E-easy": [github.issue(n, "E-easy") for n in (150, 200)],
    }
    result = IssueFinder(tmp_path, token="").search("a", "b")

    assert {item.number for item in result.issues} == {*range(1, 151), 200}
    assert github.calls.count("timeline") == 10
    assert result.issues[0].claim_status == "unclaimed"
    assert result.issues[-1].claim_status == "unknown"


def test_issue_claims_are_unknown_when_not_checked(tmp_path, monkeypatch) -> None:
    github = FakeGitHub(monkeypatch)
    github.issues = {"help wanted": [github.issue(1, "help wanted")]}
    github.timeline_status = 500
    result = IssueFinder(tmp_path, token="").search("a", "b")
    assert result.issues[0].claim_status == "unknown"

    github.remaining = 3
    github.calls.clear()
    IssueFinder(tmp_path, token="").search("a", "c")
    assert "timeline" not in github.calls


def test_issue_cache_expires_and_covers_failures(tmp_path, monkeypatch) -> None:
    github = FakeGitHub(monkeypatch)
    github.issues = {"help wanted": [github.issue(1, "help wanted")]}
    now = time.time()
    clock = [now]
    monkeypatch.setattr(issues.time, "time", lambda: clock[0])
    finder = IssueFinder(tmp_path, token="")
    finder.search("a", "b")

    github.calls.clear()
    assert finder.search("a", "b").from_cache and github.calls == []

    clock[0] = now + issues.SEARCH_CACHE_SECONDS + 1
    assert not finder.search("a", "b").from_cache
    assert "timeline" not in github.calls  # Claims are still fresh.

    clock[0] = now + issues.CLAIM_CACHE_SECONDS + 1
    github.calls.clear()
    finder.search("a", "b")
    assert "timeline" in github.calls  # Claims are not cached forever.

    clock[0] += issues.SEARCH_CACHE_SECONDS + 1
    github.status = 404
    saved = finder.search("a", "b")
    assert saved.stale and "404" in saved.notice


def test_issue_errors_and_missing_labels_are_explained(tmp_path, monkeypatch) -> None:
    github = FakeGitHub(monkeypatch)
    github.labels = [{"name": "bug"}]
    assert "no beginner-friendly" in IssueFinder(tmp_path, token="").search("a", "b").notice

    github.labels = [{"name": "help wanted"}]
    assert "No open issues" in IssueFinder(tmp_path, token="").search("a", "d").notice

    github.status, github.remaining = 403, 0
    with pytest.raises(GitHubError, match="GITHUB_TOKEN"):
        IssueFinder(tmp_path, token="").search("a", "c")
    registry = ToolRegistry(tmp_path)
    register_repo_tools(registry, project_root=tmp_path)
    execution = registry.execute_with_status(
        "OSSIssues", {"owner": "a", "repository": "c"}
    )
    assert execution.outcome == "error"


def test_beginner_label_names() -> None:
    for name in ("good first issue", "Good-First-Issue", "status: help wanted", "E-easy",
                 "first-timers-only"):
        assert is_beginner_label(name), name
    for name in ("bug", "uneasy", "wanted: maintainer"):
        assert not is_beginner_label(name), name
