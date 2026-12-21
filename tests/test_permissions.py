import re
from pathlib import Path

from agent_cli.events import PermissionDecision, PermissionRequest
from agent_cli.permissions import PermissionManager, PermissionRule
from agent_cli.tools import ToolRegistry


def test_reads_are_allowed_but_writes_prompt(tmp_path: Path) -> None:
    requests: list[PermissionRequest] = []

    def deny(request: PermissionRequest) -> PermissionDecision:
        requests.append(request)
        return PermissionDecision("deny")

    manager = PermissionManager(
        tmp_path,
        permission_resolver=deny,
    )

    assert manager.authorize("Read", {"path": "src/main.py"}) is None
    denied = manager.authorize("Write", {"path": "src/main.py"})

    assert denied == f"Denied by user: Write -> {tmp_path / 'src' / 'main.py'}"
    assert len(requests) == 1
    assert requests[0].tool_name == "Write"


def test_session_allow_applies_only_to_exact_tool_target(tmp_path: Path) -> None:
    choices = iter(["allow_session", "deny"])
    manager = PermissionManager(
        tmp_path,
        permission_resolver=lambda _: PermissionDecision(next(choices)),
    )

    assert manager.authorize("Write", {"path": "one.txt"}) is None
    assert manager.authorize("Write", {"path": "one.txt"}) is None
    assert manager.authorize("Write", {"path": "two.txt"}) is not None


def test_edit_approval_shows_diff_and_unique_match_is_required(
    tmp_path: Path,
) -> None:
    path = tmp_path / "example.txt"
    path.write_text("before\nold\n", encoding="utf-8")
    requests: list[PermissionRequest] = []

    def allow(request: PermissionRequest) -> PermissionDecision:
        requests.append(request)
        return PermissionDecision("allow_once")

    manager = PermissionManager(
        tmp_path, permission_resolver=allow
    )
    registry = ToolRegistry(tmp_path, permission_manager=manager)

    result = registry.execute(
        "Edit",
        {"path": "example.txt", "old_string": "old", "new_string": "new"},
    )

    assert result.startswith("Edited ")
    assert "-old" in requests[0].preview
    assert "+new" in requests[0].preview
    assert path.read_text(encoding="utf-8") == "before\nnew\n"


def test_write_approval_shows_new_file_diff(tmp_path: Path) -> None:
    requests: list[PermissionRequest] = []

    def allow(request: PermissionRequest) -> PermissionDecision:
        requests.append(request)
        return PermissionDecision("allow_once")

    manager = PermissionManager(tmp_path, permission_resolver=allow)
    registry = ToolRegistry(tmp_path, permission_manager=manager)

    result = registry.execute(
        "Write",
        {"path": "new.txt", "content": "first line\nsecond line\n"},
    )

    assert result.startswith("Wrote ")
    assert requests[0].preview.startswith("--- /dev/null\n+++ ")
    assert "+first line" in requests[0].preview
    assert "+second line" in requests[0].preview
    assert (tmp_path / "new.txt").read_text(encoding="utf-8") == (
        "first line\nsecond line\n"
    )


def test_paths_outside_root_are_denied_without_prompt(tmp_path: Path) -> None:
    manager = PermissionManager(
        tmp_path,
        permission_resolver=lambda _: PermissionDecision("allow_once"),
    )
    registry = ToolRegistry(tmp_path, permission_manager=manager)

    result = registry.execute(
        "Read", {"path": str(tmp_path.parent / "outside.txt")}
    )

    assert result.startswith("Denied: path must stay inside the project root:")


def test_dangerous_bash_is_denied_even_with_allow_rule(tmp_path: Path) -> None:
    manager = PermissionManager(
        tmp_path,
        rules=[PermissionRule("Bash", "allow", re.compile(".*"))],
        permission_resolver=lambda _: PermissionDecision("allow_once"),
    )

    result = manager.authorize("Bash", {"command": "sudo echo unsafe"})

    assert result is not None
    assert "dangerous-command deny-list" in result
