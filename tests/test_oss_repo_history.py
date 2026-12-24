import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import httpx

from agent_cli.oss.history import HistoryMiner
from agent_cli.oss.issues import IssueFinder
from agent_cli.oss.repo_map import RepositoryMapper
from agent_cli.oss.parsers import parse_symbols
from agent_cli.oss.tools import register_repo_tools
from agent_cli.permissions import PermissionManager
from agent_cli.tools import ToolRegistry


def test_repo_map_extracts_python_symbols_imports_and_cache(
    tmp_path: Path, monkeypatch
) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "main.py").write_text(
        "import os\nfrom pkg import helper\n\n"
        "class Runner:\n    pass\n\n"
        "def main():\n    return helper()\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "worker.ts").write_text(
        "import { task } from './task';\n"
        "export async function runWork() {}\n"
        "export class Worker {}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "agent_cli.oss.repo_map.subprocess.run",
        lambda command, **kwargs: SimpleNamespace(
            stdout="a" * 40,
        ),
    )

    repo_map = RepositoryMapper(tmp_path).map()

    main = next(item for item in repo_map.modules if item.path == "src/main.py")
    assert {item.name for item in main.symbols} >= {"Runner", "main"}
    assert {"os", "pkg"} <= set(main.imports)
    assert "main.py" in str(repo_map.reading_order)
    assert repo_map.import_counts["pkg"] == 1
    assert (tmp_path / ".agent" / "repo-map.json").is_file()


def test_repo_map_cache_tracks_uncommitted_source_content(tmp_path: Path) -> None:
    source = tmp_path / "src" / "module.py"
    source.parent.mkdir(parents=True)
    source.write_text("def before_edit():\n    pass\n", encoding="utf-8")

    mapper = RepositoryMapper(tmp_path)
    first = mapper.map().modules[0]
    source.write_text("def after_edit():\n    pass\n", encoding="utf-8")
    second = mapper.map().modules[0]

    content = source.read_bytes()
    expected_blob = f"blob {len(content)}\0".encode("ascii") + content
    expected_hash = hashlib.sha1(expected_blob).hexdigest()
    assert first.blob_hash != second.blob_hash
    assert second.blob_hash == expected_hash
    assert "after_edit" in {symbol.name for symbol in second.symbols}


def test_history_miner_reports_hotspots_ownership_and_coupling(
    tmp_path: Path, monkeypatch
) -> None:
    outputs = iter(
        [
            "COMMIT\tabc\tAda\nsrc/a.py\nsrc/b.py\n"
            "COMMIT\tdef\tLinus\nsrc/a.py\n",
            "COMMIT\tabc\n3\t1\tsrc/a.py\n"
            "COMMIT\tdef\n1\t1\tsrc/b.py\n",
        ]
    )

    def fake_run(command, **kwargs):
        return SimpleNamespace(stdout=next(outputs))

    monkeypatch.setattr("agent_cli.oss.history.subprocess.run", fake_run)

    report = HistoryMiner(tmp_path, sample_size=10).analyze()

    assert report.commits_sampled == 2
    assert report.hotspots
    assert report.hotspots[0].path == "src/a.py"
    assert report.typical_commit_size["median_files"] == 1.5
    assert report.coupled_files
    assert report.coupled_files[0].left == "src/a.py"


def test_issue_finder_filters_scores_and_displays_rate_headers(
    tmp_path: Path, monkeypatch
) -> None:
    payload = [
        {
            "number": 12,
            "title": "Add a small documentation example",
            "html_url": "https://github.com/acme/widget/issues/12",
            "labels": [{"name": "good first issue"}],
            "assignees": [],
            "comments": 3,
            "updated_at": "2026-12-18T10:00:00Z",
            "body": "Steps to reproduce:\n```python\nprint('demo')\n```\nExpected: example.",
        },
        {
            "number": 13,
            "title": "Assigned issue",
            "html_url": "https://github.com/acme/widget/issues/13",
            "labels": [{"name": "help wanted"}],
            "assignees": [{"login": "someone"}],
            "comments": 0,
            "updated_at": "2026-12-18T10:00:00Z",
            "body": "",
        },
        {
            "number": 14,
            "title": "Needs discussion",
            "html_url": "https://github.com/acme/widget/issues/14",
            "labels": [{"name": "help wanted"}, {"name": "needs discussion"}],
            "assignees": [],
            "comments": 1,
            "updated_at": "2026-12-18T10:00:00Z",
            "body": "",
        },
        {
            "number": 15,
            "title": "Pull request",
            "html_url": "https://github.com/acme/widget/pull/15",
            "pull_request": {"url": "..."},
            "labels": [{"name": "good first issue"}],
            "assignees": [],
            "comments": 0,
            "updated_at": "2026-12-18T10:00:00Z",
            "body": "",
        },
    ]

    def fake_get(url, *, params, **kwargs):
        if url.endswith("/labels"):
            body = [{"name": "good first issue"}, {"name": "bug"}]
        elif url.endswith("/timeline"):
            body = []
        else:
            assert params["labels"] == "good first issue"
            body = payload
        return httpx.Response(
            200,
            json=body,
            headers={
                "etag": '"test-etag"',
                "x-ratelimit-remaining": "57",
                "x-ratelimit-reset": "1797850000",
            },
            request=httpx.Request("GET", url),
        )

    monkeypatch.setattr("agent_cli.oss.issues.httpx.get", fake_get)
    result = IssueFinder(tmp_path).search("acme", "widget")

    assert [issue.number for issue in result.issues] == [12]
    assert result.issues[0].score.total > 0
    assert result.issues[0].claim_status == "unclaimed"
    assert result.rate_limit_remaining == 57
    assert result.from_cache is False
    assert (tmp_path / ".agent" / "github-issues.json").is_file()


def test_cross_referenced_public_github_timeline_fixture_is_parsed() -> None:
    fixture_path = (
        Path(__file__).parent
        / "fixtures"
        / "github_flask_6146_timeline.json"
    )
    events = json.loads(fixture_path.read_text(encoding="utf-8"))
    evidence = IssueFinder._claim_evidence(events)

    cross_refs = [
        item for item in evidence
        if item.kind == "cross_referenced_pr_closed"
    ]
    weak_comments = [
        item for item in evidence
        if item.kind == "take_comment"
    ]
    assert cross_refs
    assert cross_refs[0].number == 6150
    assert cross_refs[0].url.endswith("/pull/6150")
    assert cross_refs[0].strength == "strong"
    assert weak_comments
    assert weak_comments[0].strength == "weak"
    assert weak_comments[0].snippet


def test_repo_history_issue_tools_are_registered_read_only(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(
        "agent_cli.oss.repo_map.subprocess.run",
        lambda command, **kwargs: SimpleNamespace(stdout=""),
    )
    monkeypatch.setattr(
        "agent_cli.oss.history.subprocess.run",
        lambda command, **kwargs: SimpleNamespace(stdout=""),
    )
    registry = ToolRegistry(
        tmp_path,
        permission_manager=PermissionManager(tmp_path),
    )
    register_repo_tools(registry, project_root=tmp_path)

    assert {"OSSMap", "OSSHistory", "OSSIssues"} <= set(registry.tools)
    assert registry.tools["OSSMap"].spec.parameters["required"] == []
    assert registry.execute_with_status("OSSMap", {}).outcome == "success"
    assert registry.execute_with_status("OSSHistory", {}).outcome == "success"


def test_repo_map_tool_keeps_large_repository_response_bounded(
    tmp_path: Path, monkeypatch
) -> None:
    source = tmp_path / "src"
    source.mkdir()
    for index in range(60):
        (source / f"module_{index}.py").write_text(
            f"def handler_{index}():\n    return {index}\n",
            encoding="utf-8",
        )
    monkeypatch.setattr(
        "agent_cli.oss.repo_map.subprocess.run",
        lambda command, **kwargs: SimpleNamespace(stdout="a" * 40),
    )
    registry = ToolRegistry(tmp_path)
    register_repo_tools(registry, project_root=tmp_path)

    execution = registry.execute_with_status("OSSMap", {})
    payload = json.loads(execution.result)

    assert execution.outcome == "success"
    assert len(execution.result) < registry.max_output_chars
    assert payload["indexed_module_count"] == 60
    assert len(payload["modules"]) == 30
    assert payload["modules_omitted"] == 30
    assert payload["next_offset"] == 30

    second_page = registry.execute_with_status(
        "OSSMap",
        {"offset": 30, "limit": 30},
    )
    second_payload = json.loads(second_page.result)
    first_paths = {item["path"] for item in payload["modules"]}
    second_paths = {item["path"] for item in second_payload["modules"]}
    assert second_payload["offset"] == 30
    assert second_payload["next_offset"] is None
    assert first_paths.isdisjoint(second_paths)


def test_repo_map_file_limit_is_deterministic_and_reported(tmp_path: Path) -> None:
    source = tmp_path / "src"
    source.mkdir()
    for index in range(2_005):
        (source / f"module_{index:04}.py").write_text("", encoding="utf-8")

    mapper = RepositoryMapper(tmp_path)
    selected = mapper._source_files()

    assert len(selected) == 2_000
    assert selected[0].name == "module_0000.py"
    assert selected[-1].name == "module_1999.py"
    assert mapper.files_not_indexed == 5


def test_tree_sitter_golden_python_javascript_and_typescript() -> None:
    fixture_dir = Path(__file__).parent / "fixtures"

    python_symbols, python_imports = parse_symbols(
        fixture_dir / "golden_python.py"
    )
    javascript_symbols, javascript_imports = parse_symbols(
        fixture_dir / "golden_javascript.js"
    )
    typescript_symbols, typescript_imports = parse_symbols(
        fixture_dir / "golden_typescript.ts"
    )

    assert {item.name for item in python_symbols} >= {"Runner", "main"}
    assert {"os", "pkg"} <= set(python_imports)
    assert {item.name for item in javascript_symbols} >= {"runWork", "Worker"}
    assert "./task" in javascript_imports
    assert {item.name for item in typescript_symbols} >= {
        "WorkerOptions",
        "WorkerTask",
        "createWorker",
    }
    assert "./task" in typescript_imports
