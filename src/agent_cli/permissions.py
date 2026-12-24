import difflib
import json
import re
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

from agent_cli.events import PermissionDecision, PermissionRequest
from agent_cli.workspace import read_text_exact, replace_exact

Decision = Literal["allow", "ask", "deny"]
WRITE_TOOLS = {"Write", "Edit", "OSSPlan", "OSSPRPrep"}
READ_TOOLS = {
    "Read",
    "Glob",
    "Grep",
    "OSSAnalyze",
    "OSSMap",
    "OSSHistory",
    "OSSIssues",
}
# These run code, reach the network, or send source to the model provider.
ASK_TOOLS = WRITE_TOOLS | {"Bash", "WebFetch", "OSSSummarize"}
DANGEROUS_BASH_PATTERNS = (
    re.compile(r"(^|[;&|]\s*)(sudo|su|mkfs(?:\.\w+)?|shutdown|reboot|poweroff|halt)\b"),
    re.compile(r"\brm\s+-[^\s]*r[^\s]*f[^\s]*\s+(?:/|~)(?:\s|$)"),
    re.compile(r"\bdd\b[^;\n]*\bof=/dev/(?:sd[a-z]+|nvme\d+n\d+|vd[a-z]+)\b"),
    re.compile(r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;"),
)


@dataclass(frozen=True)
class PermissionRule:
    tool: str
    decision: Decision
    pattern: re.Pattern[str] | None = None

    def matches(self, tool: str, resource: str) -> bool:
        return (
            self.tool in {"*", tool}
            and (self.pattern is None or self.pattern.search(resource) is not None)
        )

    def matches_path(self, tool: str, path: Path) -> bool:
        """Match native and forward-slash spellings of a path."""
        return self.matches(tool, str(path)) or self.matches(tool, path.as_posix())


class PermissionManager:
    def __init__(
        self,
        project_root: Path,
        *,
        rules: list[PermissionRule] | None = None,
        permission_resolver: Callable[
            [PermissionRequest], PermissionDecision
        ] | None = None,
    ) -> None:
        self.project_root = project_root.resolve()
        self.rules = rules or []
        self.permission_resolver = permission_resolver
        self._session_allows: set[tuple[str, str]] = set()

    @classmethod
    def from_file(cls, project_root: Path, path: Path, **kwargs: object) -> "PermissionManager":
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except OSError as exc:
            raise ValueError(f"Cannot read permission config {path}: {exc}") from exc
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON in permission config {path}: {exc}") from exc
        if not isinstance(data, dict) or not isinstance(data.get("rules", []), list):
            raise ValueError("Permission config must be an object with a 'rules' array.")

        rules: list[PermissionRule] = []
        for index, value in enumerate(data.get("rules", [])):
            if not isinstance(value, dict):
                raise ValueError(f"Permission rule {index} must be an object.")
            tool = value.get("tool")
            decision = value.get("decision")
            pattern_text = value.get("pattern")
            if not isinstance(tool, str) or not tool:
                raise ValueError(f"Permission rule {index} needs a non-empty tool.")
            if decision not in {"allow", "ask", "deny"}:
                raise ValueError(
                    f"Permission rule {index} decision must be allow, ask, or deny."
                )
            if pattern_text is not None and not isinstance(pattern_text, str):
                raise ValueError(f"Permission rule {index} pattern must be a string.")
            try:
                pattern = re.compile(pattern_text) if pattern_text is not None else None
            except re.error as exc:
                raise ValueError(f"Permission rule {index} has invalid regex: {exc}") from exc
            rules.append(
                PermissionRule(tool, cast(Decision, decision), pattern)
            )
        return cls(project_root, rules=rules, **kwargs)

    def authorize(
        self, tool: str, arguments: Mapping[str, object], preview: str = ""
    ) -> str | None:
        resource, path_error = self._resource(tool, arguments)
        if path_error:
            return path_error
        session_key = self._session_key(tool, resource, preview)
        if session_key in self._session_allows:
            return None

        if tool == "Bash" and self._is_dangerous(resource):
            return "Denied: Bash command matches the built-in dangerous-command deny-list."

        decision = self._configured_decision(tool, resource)
        if decision == "deny":
            return f"Denied by permission rule for {tool}: {resource}"
        if decision == "allow":
            return None
        automatic = tool in READ_TOOLS or tool == "get_time"
        if automatic and decision is None:
            return None
        if not automatic and tool not in ASK_TOOLS:
            return f"Denied: no permission policy is defined for {tool}."

        return self._ask(tool, resource, preview)

    def can_read(self, path: Path) -> bool:
        """Whether bulk tools may include a file's contents.

        A file whose `Read` rule is "deny" or "ask" is left out, because search
        and analysis tools do not ask about individual files.
        """
        return self._path_decision("Read", path.resolve()) in {None, "allow"}

    def command_problem(self, command: str) -> str | None:
        """Why a command must not run even when its parent tool was approved."""
        if self._is_dangerous(command):
            return "matches the built-in dangerous-command deny-list"
        if self._configured_decision("Bash", command) == "deny":
            return "denied by a Bash permission rule"
        return None

    @staticmethod
    def _is_dangerous(command: str) -> bool:
        return any(pattern.search(command) for pattern in DANGEROUS_BASH_PATTERNS)

    @staticmethod
    def _session_key(tool: str, resource: str, preview: str) -> tuple[str, str]:
        # Approving one set of CI commands must not approve a different set.
        return tool, f"{resource}\n{preview}" if tool == "OSSPRPrep" else resource

    def _resource(
        self, tool: str, arguments: Mapping[str, object]
    ) -> tuple[str, str | None]:
        if tool == "OSSPlan":
            issue = arguments.get("issue")
            if not isinstance(issue, str) or not issue.strip():
                return "", "Denied: OSSPlan requires issue text."
            return f"create or switch to a local Git branch for: {issue.strip()[:200]}", None
        if tool == "OSSPRPrep":
            return "run this project's CI commands on this computer", None
        if tool == "OSSSummarize":
            return "send project source code to the model provider", None
        if tool in READ_TOOLS | WRITE_TOOLS:
            raw_path = arguments.get("path", ".")
            if not isinstance(raw_path, str) or not raw_path:
                return "", "Denied: file tool requires a non-empty path."
            candidate = Path(raw_path)
            if not candidate.is_absolute():
                candidate = self.project_root / candidate
            resolved = candidate.resolve()
            if not resolved.is_relative_to(self.project_root):
                return "", f"Denied: path must stay inside the project root: {raw_path}"
            return str(resolved), None
        if tool == "Bash":
            command = arguments.get("command")
            if not isinstance(command, str) or not command.strip():
                return "", "Denied: Bash requires a non-empty command."
            return command, None
        if tool == "WebFetch":
            url = arguments.get("url")
            if not isinstance(url, str) or not url:
                return "", "Denied: WebFetch requires a URL."
            return url, None
        return "", None

    def _path_decision(self, tool: str, path: Path) -> Decision | None:
        for rule in self.rules:
            if rule.matches_path(tool, path):
                return rule.decision
        return None

    def _configured_decision(self, tool: str, resource: str) -> Decision | None:
        if tool in {"Read", "Write", "Edit", "Glob", "Grep"}:
            return self._path_decision(tool, Path(resource))
        for rule in self.rules:
            if rule.matches(tool, resource):
                return rule.decision
        return None

    def _ask(self, tool: str, resource: str, preview: str) -> str | None:
        if self.permission_resolver is None:
            return "Denied: no permission handler is attached to the agent."
        request = PermissionRequest(
            request_id=str(uuid.uuid4()),
            tool_name=tool,
            resource=resource,
            preview=preview,
        )
        decision = self.permission_resolver(request)
        if decision.choice == "allow_once":
            return None
        if decision.choice == "allow_session":
            self._session_allows.add(self._session_key(tool, resource, preview))
            return None
        return f"Denied by user: {tool} -> {resource}"

    def edit_preview(
        self, path: Path, old_string: str, new_string: str
    ) -> tuple[str, str | None]:
        try:
            original = read_text_exact(path)
        except (OSError, UnicodeError) as exc:
            return "", f"Error reading Edit target: {exc}"
        updated, matches = replace_exact(original, old_string, new_string)
        if matches != 1:
            return "", f"Error: old_string must match exactly once; found {matches} matches."
        diff = difflib.unified_diff(
            original.splitlines(),
            updated.splitlines(),
            fromfile=str(path),
            tofile=str(path),
            lineterm="",
        )
        return "\n".join(diff), None

    def write_preview(self, path: Path, content: str) -> tuple[str, str | None]:
        try:
            original = path.read_text(encoding="utf-8")
            from_file = str(path)
        except FileNotFoundError:
            original = ""
            from_file = "/dev/null"
        except (OSError, UnicodeError) as exc:
            return "", f"Error reading Write target: {exc}"
        diff = difflib.unified_diff(
            original.splitlines(),
            content.splitlines(),
            fromfile=from_file,
            tofile=str(path),
            lineterm="",
        )
        return "\n".join(diff), None
