from pathlib import Path
from subprocess import TimeoutExpired
from types import SimpleNamespace

from agent_cli.tools import ToolRegistry


def test_registry_exposes_tool_schemas() -> None:
    registry = ToolRegistry(Path.cwd())

    specs = {spec.name: spec for spec in registry.specs()}

    assert {
        "get_time",
        "Read",
        "Write",
        "Edit",
        "Glob",
        "Grep",
        "Bash",
        "WebFetch",
    } <= specs.keys()
    assert specs["Read"].parameters["required"] == ["path"]


def test_read_uses_one_based_offset_and_line_limit(tmp_path: Path) -> None:
    (tmp_path / "notes.txt").write_text("first\nsecond\nthird\n", encoding="utf-8")
    registry = ToolRegistry(tmp_path)

    result = registry.execute("Read", {"path": "notes.txt", "offset": 2, "limit": 1})

    assert result == "2: second"


def test_edit_requires_one_unique_match(tmp_path: Path) -> None:
    source = tmp_path / "example.txt"
    source.write_text("one two one", encoding="utf-8")
    registry = ToolRegistry(tmp_path)

    error = registry.execute(
        "Edit", {"path": "example.txt", "old_string": "one", "new_string": "1"}
    )

    assert "found 2 matches" in error
    assert source.read_text(encoding="utf-8") == "one two one"

    success = registry.execute(
        "Edit",
        {"path": "example.txt", "old_string": "two", "new_string": "2"},
    )

    assert success.startswith("Edited ")
    assert source.read_text(encoding="utf-8") == "one 2 one"


def test_write_and_edit_require_schema_fields(tmp_path: Path) -> None:
    source = tmp_path / "example.txt"
    source.write_text("before", encoding="utf-8")
    registry = ToolRegistry(tmp_path)

    missing_content = registry.execute("Write", {"path": "new.txt"})
    missing_replacement = registry.execute(
        "Edit", {"path": "example.txt", "old_string": "before"}
    )

    assert "'content' must be provided as a string" in missing_content
    assert "'new_string' must be provided as a string" in missing_replacement
    assert not (tmp_path / "new.txt").exists()
    assert source.read_text(encoding="utf-8") == "before"


def test_grep_and_glob_find_matching_project_files(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("answer = 42\n", encoding="utf-8")
    (tmp_path / "src" / "readme.md").write_text("nothing here\n", encoding="utf-8")
    registry = ToolRegistry(tmp_path)

    glob_result = registry.execute("Glob", {"pattern": "**/*.py"})
    grep_result = registry.execute(
        "Grep", {"pattern": r"answer\s*=", "path": "src", "glob": "*.py"}
    )

    assert glob_result == "src/app.py"
    assert grep_result == "src/app.py:1:answer = 42"


def test_tool_results_have_explicit_truncation_marker(tmp_path: Path) -> None:
    (tmp_path / "large.txt").write_text("x" * 100, encoding="utf-8")
    registry = ToolRegistry(tmp_path, max_output_chars=32)

    result = registry.execute("Read", {"path": "large.txt"})

    assert len(result) == 32
    assert result.endswith("[truncated]")


def test_bash_captures_output_and_uses_project_working_directory(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr("agent_cli.tools.shutil.which", lambda _: "C:/Git/bin/bash.exe")
    invocations = []

    def fake_run(command, **kwargs):
        invocations.append((command, kwargs))
        return SimpleNamespace(returncode=0, stdout="hello", stderr="warning")

    monkeypatch.setattr("agent_cli.tools.subprocess.run", fake_run)
    registry = ToolRegistry(tmp_path, bash_timeout=4)

    result = registry.execute("Bash", {"command": "printf hello"})

    assert invocations[0][0] == ["C:/Git/bin/bash.exe", "-lc", "printf hello"]
    assert invocations[0][1]["cwd"] == tmp_path.resolve()
    assert invocations[0][1]["timeout"] == 4
    assert "stdout:\nhello" in result
    assert "stderr:\nwarning" in result


def test_bash_timeout_returns_partial_captured_output(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("agent_cli.tools.shutil.which", lambda _: "bash")

    def fake_run(command, **kwargs):
        raise TimeoutExpired(command, kwargs["timeout"], output="partial", stderr="stuck")

    monkeypatch.setattr("agent_cli.tools.subprocess.run", fake_run)
    registry = ToolRegistry(tmp_path, bash_timeout=2)

    result = registry.execute("Bash", {"command": "sleep 10"})

    assert "timed out after 2 seconds" in result
    assert "stdout:\npartial" in result
    assert "stderr:\nstuck" in result


def test_webfetch_rejects_non_http_urls(tmp_path: Path) -> None:
    registry = ToolRegistry(tmp_path)

    result = registry.execute("WebFetch", {"url": "file:///etc/passwd"})

    assert result == "Error: url must be an absolute HTTP or HTTPS URL."
