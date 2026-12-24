import os
from pathlib import Path
from types import SimpleNamespace

from agent_cli.oss.prep import OSSPreparation
from agent_cli.oss.tools import register_prep_tools
from agent_cli.permissions import PermissionManager
from agent_cli.process import ProcessResult
from agent_cli.tools import ToolRegistry


def test_plan_finds_relevant_files_and_creates_local_branch(
    tmp_path: Path, monkeypatch
) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "parser.py").write_text(
        "def parse_cloudflare_issue():\n"
        "    return 'cloudflare platform issue'\n",
        encoding="utf-8",
    )
    invocations = []

    def fake_run(command, **kwargs):
        invocations.append(command)
        if command[:3] == ["git", "branch", "--show-current"]:
            return SimpleNamespace(stdout="", stderr="", returncode=0)
        if command[:3] == ["git", "switch", "-c"]:
            return SimpleNamespace(stdout="", stderr="", returncode=0)
        if command[:2] == ["git", "rev-parse"]:
            return SimpleNamespace(stdout="abc123\n", stderr="", returncode=0)
        if command[:2] == ["git", "log"]:
            return SimpleNamespace(stdout="", stderr="", returncode=0)
        if command[:2] == ["git", "switch"]:
            return SimpleNamespace(stdout="", stderr="", returncode=0)
        raise AssertionError(f"Unexpected command: {command}")

    monkeypatch.setattr("agent_cli.oss.prep.subprocess.run", fake_run)
    prep = OSSPreparation(tmp_path)

    draft = prep.plan("Cloudflare hosting issue #42")

    assert draft.branch.startswith("issue-42-")
    assert ["git", "switch", "-c", draft.branch] in invocations
    assert draft.relevant_files
    assert draft.relevant_files[0].path == "src/parser.py"
    assert draft.reproduction
    assert draft.test_strategy


def test_plan_limits_candidate_metadata_to_ten_files(
    tmp_path: Path, monkeypatch
) -> None:
    from types import SimpleNamespace

    modules = []
    for index in range(15):
        relative = f"src/module_{index}.py"
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("def decompression_handler(): pass\n", encoding="utf-8")
        modules.append(
            SimpleNamespace(
                path=relative,
                symbols=[SimpleNamespace(name="decompression_handler")],
                imports=[],
            )
        )
    monkeypatch.setattr(OSSPreparation, "_create_branch", lambda *_args: None)
    monkeypatch.setattr(
        "agent_cli.oss.prep.RepositoryMapper.map",
        lambda _mapper: SimpleNamespace(modules=modules),
    )

    draft = OSSPreparation(tmp_path).plan("decompression handler issue")

    assert len(draft.relevant_files) == 10


def test_pr_prep_runs_only_checklist_commands_and_drafts_text(
    tmp_path: Path, monkeypatch
) -> None:
    (tmp_path / ".github" / "workflows").mkdir(parents=True)
    (tmp_path / ".github" / "workflows" / "checks.yml").write_text(
        "jobs:\n"
        "  checks:\n"
        "    steps:\n"
        "      - name: Test\n"
        "        run: pytest -q\n",
        encoding="utf-8",
    )
    (tmp_path / ".github" / "PULL_REQUEST_TEMPLATE.md").write_text(
        "## Summary\n\n## Testing\n\n## Checklist\n",
        encoding="utf-8",
    )
    invocations = []

    def fake_run(command, **kwargs):
        invocations.append(command)
        if command[:2] == ["git", "branch"]:
            return SimpleNamespace(stdout="oss/test\n", stderr="", returncode=0)
        if command[:3] == ["git", "log", "-n"]:
            return SimpleNamespace(stdout="fix: close sample issue\n", stderr="", returncode=0)
        assert command[0] == "git", f"Unexpected command: {command}"
        return SimpleNamespace(stdout="", stderr="", returncode=0)

    monkeypatch.setattr("agent_cli.oss.prep.subprocess.run", fake_run)
    monkeypatch.setattr(
        "agent_cli.oss.prep.run_process",
        lambda command, **kwargs: ProcessResult(0, "1 passed", ""),
    )
    monkeypatch.setattr(
        "agent_cli.oss.prep.OSSPreparation._find_bash",
        lambda *_args: "bash",
    )
    prep = OSSPreparation(tmp_path)

    draft = prep.pr_prep()

    assert draft.branch == "oss/test"
    assert draft.commit_message.startswith("fix:")
    assert draft.commands
    assert draft.commands[0].command == "pytest -q"
    assert "## Summary" in draft.pr_draft
    assert "No push" in " ".join(draft.checklist)


def test_find_bash_skips_windows_system32_wsl_shim(
    tmp_path: Path, monkeypatch
) -> None:
    if os.name != "nt":
        return
    windows = tmp_path / "Windows"
    wsl_bash = windows / "System32" / "bash.exe"
    git_bash = tmp_path / "Git" / "bin" / "bash.exe"
    git_command = tmp_path / "Git" / "cmd" / "git.exe"
    for path in (wsl_bash, git_bash, git_command):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"")
    monkeypatch.setenv("SystemRoot", str(windows))

    def fake_which(name: str) -> str | None:
        if name == "bash":
            return str(wsl_bash)
        if name == "git":
            return str(git_command)
        return None

    monkeypatch.setattr("agent_cli.oss.prep.shutil.which", fake_which)

    assert OSSPreparation._find_bash() == str(git_bash.resolve())


def test_prep_tools_are_registered_and_permission_checked(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(
        "agent_cli.oss.repo_map.subprocess.run",
        lambda command, **kwargs: SimpleNamespace(stdout="abc123\n"),
    )
    monkeypatch.setattr(
        "agent_cli.oss.prep.subprocess.run",
        lambda command, **kwargs: SimpleNamespace(
            stdout="main",
            stderr="",
            returncode=0,
        ),
    )
    registry = ToolRegistry(
        tmp_path,
        permission_manager=PermissionManager(tmp_path),
    )
    register_prep_tools(registry, project_root=tmp_path)

    assert {"OSSPlan", "OSSPRPrep"} <= set(registry.tools)
    plan = registry.execute_with_status(
        "OSSPlan",
        {"issue": "Fix parser bug"},
    )
    assert plan.outcome == "denied"
    assert "no permission handler" in plan.result


def test_plan_tool_rejects_unexpected_arguments(
    tmp_path: Path, monkeypatch
) -> None:
    def unexpected_plan(self, issue):
        raise AssertionError("Plan should reject extra arguments before running.")

    monkeypatch.setattr(OSSPreparation, "plan", unexpected_plan)
    registry = ToolRegistry(tmp_path)
    register_prep_tools(registry, project_root=tmp_path)

    result = registry.execute_with_status(
        "OSSPlan",
        {"issue": "Fix parser bug", "unexpected": True},
    )

    assert result.result.startswith("Error: OSSPlan requires issue text.")
