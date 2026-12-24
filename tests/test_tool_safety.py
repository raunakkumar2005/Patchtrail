"""Regression tests for file fidelity, permission coverage, and bounded tools."""

import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from agent_cli.events import PermissionDecision
from agent_cli.permissions import PermissionManager, PermissionRule
from agent_cli.tools import ToolRegistry, _is_public_address, bound_result


def _registry(root: Path, *rules: PermissionRule, choice="allow_once", seen=None, **kw):
    def resolve(request):
        if seen is not None:
            seen.append(request)
        return PermissionDecision(choice)

    manager = PermissionManager(root, rules=list(rules), permission_resolver=resolve)
    return ToolRegistry(root, permission_manager=manager, **kw)


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_edit_and_write_keep_line_endings(tmp_path: Path, newline: str) -> None:
    path = tmp_path / "a.py"
    path.write_bytes(newline.join(["one", "two", "three", ""]).encode())
    registry = _registry(tmp_path)

    result = registry.execute(
        "Edit",
        {"path": "a.py", "old_string": "one\ntwo", "new_string": "ONE\nextra\ntwo"},
    )

    assert result.startswith("Edited")
    expected = newline.join(["ONE", "extra", "two", "three", ""]).encode()
    assert path.read_bytes() == expected

    registry.execute("Write", {"path": "a.py", "content": "x\ny\n"})
    assert path.read_bytes() == newline.join(["x", "y", ""]).encode()


def test_write_creates_parent_folders_with_exact_content(tmp_path: Path) -> None:
    result = _registry(tmp_path).execute(
        "Write", {"path": "new/deep/a.py", "content": "x\n"}
    )
    assert result.startswith("Wrote")
    assert (tmp_path / "new/deep/a.py").read_bytes() == b"x\n"


def test_edit_of_non_utf8_file_reports_an_error(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_bytes(b"caf\xe9\n")
    execution = _registry(tmp_path).execute_with_status(
        "Edit", {"path": "a.py", "old_string": "c", "new_string": "d"}
    )
    assert execution.outcome == "error"
    assert (tmp_path / "a.py").read_bytes() == b"caf\xe9\n"


def test_unexpected_tool_failure_becomes_a_tool_error(tmp_path: Path) -> None:
    registry = ToolRegistry(tmp_path)

    def broken(_arguments):
        raise RuntimeError("GitHub returned HTTP 404")

    registry.register("Broken", "", {}, broken)
    execution = registry.execute_with_status("Broken", {})
    assert execution.outcome == "error"
    assert "HTTP 404" in execution.result


@pytest.mark.parametrize("tool", ["Read", "*"])
@pytest.mark.parametrize("decision", ["deny", "ask"])
def test_grep_skips_files_that_read_rules_protect(
    tmp_path: Path, tool: str, decision: str
) -> None:
    (tmp_path / ".env").write_text("SECRET=abc\n")
    (tmp_path / "app.py").write_text("SECRET = load()\n")
    rule = PermissionRule(tool, decision, re.compile(r"\.env$"))
    registry = _registry(tmp_path, rule)

    for arguments in ({"pattern": "SECRET"}, {"pattern": "SECRET", "path": ".env"}):
        result = registry.execute("Grep", arguments)
        assert "abc" not in result
        assert "skipped by permission rules" in result or result.startswith("Denied")
    assert "app.py:1" in registry.execute("Grep", {"pattern": "SECRET"})


def test_path_rules_match_forward_slashes_on_every_platform(tmp_path: Path) -> None:
    (tmp_path / "secrets").mkdir()
    (tmp_path / "secrets" / "key.txt").write_text("abc\n")
    rule = PermissionRule("Read", "deny", re.compile("secrets/"))
    assert _registry(tmp_path, rule).execute(
        "Read", {"path": "secrets/key.txt"}
    ).startswith("Denied")


def test_ask_rule_on_a_read_tool_prompts(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("abc\n")
    seen: list = []
    rule = PermissionRule("Read", "ask")
    registry = _registry(tmp_path, rule, choice="deny", seen=seen)
    assert registry.execute_with_status("Read", {"path": "a.txt"}).outcome == "denied"
    assert len(seen) == 1


def test_grep_stops_a_pathological_pattern(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("a" * 60 + "!\n")
    started = time.monotonic()
    result = ToolRegistry(tmp_path, grep_timeout=1).execute(
        "Grep", {"pattern": r"(a+)+$"}
    )
    assert "search stopped after 1 seconds" in result
    assert time.monotonic() - started < 8


def test_grep_limits_matches_and_ignores_dependencies(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("hit\n" * 700)
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "b.txt").write_text("hit\n")
    result = ToolRegistry(tmp_path, max_output_chars=50_000).execute(
        "Grep", {"pattern": "hit"}
    )
    assert "[stopped after 500 matches]" in result
    assert "node_modules" not in result


@pytest.mark.parametrize(
    "address",
    ["127.0.0.1", "10.0.0.1", "192.168.1.1", "169.254.169.254", "100.64.0.1",
     "0.0.0.0", "224.0.0.1", "::1", "fe80::1%eth0", "fd00::1", "::ffff:127.0.0.1",
     "64:ff9b::7f00:1", "2002:7f00:1::"],
)
def test_internal_addresses_are_not_public(address: str) -> None:
    assert not _is_public_address(address)


def test_public_addresses_are_public() -> None:
    assert _is_public_address("8.8.8.8")
    assert _is_public_address("2606:4700:4700::1111")


@pytest.fixture
def local_server():
    hosts: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            hosts.append(self.headers["Host"])
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"hello")

        def log_message(self, *args) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_port, hosts
    server.shutdown()
    server.server_close()


def test_webfetch_refuses_internal_hosts(tmp_path: Path, local_server) -> None:
    port, hosts = local_server
    registry = ToolRegistry(tmp_path)
    for host in ("127.0.0.1", "localhost"):
        result = registry.execute("WebFetch", {"url": f"http://{host}:{port}/"})
        assert "private or internal address" in result
    assert hosts == []


def test_webfetch_connects_to_the_checked_address(
    tmp_path: Path, local_server, monkeypatch
) -> None:
    port, hosts = local_server
    monkeypatch.setattr(
        ToolRegistry, "_public_addresses", staticmethod(lambda _host: ["127.0.0.1"])
    )
    result = ToolRegistry(tmp_path).execute(
        "WebFetch", {"url": f"http://example.test:{port}/page"}
    )
    assert result.endswith("hello")
    assert hosts == [f"example.test:{port}"]


def test_long_json_results_stay_valid_for_the_model() -> None:
    payload = {"commands": [{"output": "x" * 5_000}] * 12, "branch": "issue-1"}
    bounded = bound_result(json.dumps(payload), 4_000)
    assert len(bounded) <= 4_000
    assert json.loads(bounded)["branch"] == "issue-1"
    assert "_truncated" in json.loads(bounded)
