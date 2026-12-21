import re
import shutil
import subprocess
from itertools import islice
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

import httpx

from agent_cli.permissions import PermissionManager
from agent_cli.types import ToolSpec


DEFAULT_MAX_OUTPUT_CHARS = 12_000
TRUNCATION_MARKER = "\n[truncated]"


def _strip_line_ending(line: str) -> str:
    return line.rstrip("\r\n")


class ToolInputError(ValueError):
    """Raised when a model supplied invalid arguments for a tool."""


@dataclass(frozen=True)
class Tool:
    spec: ToolSpec
    run: Callable[[dict[str, object]], str]


@dataclass(frozen=True)
class ToolExecution:
    result: str
    outcome: Literal["success", "error", "denied"]


def truncate_output(text: str, limit: int) -> str:
    if limit < len(TRUNCATION_MARKER):
        raise ValueError("Output limit must fit the truncation marker.")
    if len(text) <= limit:
        return text
    return text[: limit - len(TRUNCATION_MARKER)] + TRUNCATION_MARKER


class ToolRegistry:
    def __init__(
        self,
        project_root: Path,
        *,
        max_output_chars: int = DEFAULT_MAX_OUTPUT_CHARS,
        bash_timeout: float = 15.0,
        web_timeout: float = 15.0,
        max_web_bytes: int = 1_000_000,
        permission_manager: PermissionManager | None = None,
    ) -> None:
        if max_output_chars < len(TRUNCATION_MARKER):
            raise ValueError("max_output_chars is too small.")
        if bash_timeout <= 0 or web_timeout <= 0 or max_web_bytes <= 0:
            raise ValueError("Tool timeouts and WebFetch byte limit must be positive.")
        self.project_root = project_root.resolve()
        self.max_output_chars = max_output_chars
        self.bash_timeout = bash_timeout
        self.web_timeout = web_timeout
        self.max_web_bytes = max_web_bytes
        self.permission_manager = permission_manager
        self._tools: dict[str, Tool] = {}
        self.register(
            "get_time",
            "Return the current local time as an ISO 8601 string.",
            {"type": "object", "properties": {}, "required": []},
            self._get_time,
        )
        self.register(
            "Read",
            "Read a project file with 1-based line offset and line limit.",
            {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "offset": {"type": "integer", "minimum": 1},
                    "limit": {"type": "integer", "minimum": 1},
                },
                "required": ["path"],
            },
            self._read,
        )
        self.register(
            "Write",
            "Write complete text content to a project file.",
            {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["path", "content"],
            },
            self._write,
        )
        self.register(
            "Edit",
            "Replace one unique exact text match in a project file.",
            {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "old_string": {"type": "string"},
                    "new_string": {"type": "string"},
                },
                "required": ["path", "old_string", "new_string"],
            },
            self._edit,
        )
        self.register(
            "Glob",
            "List project files matching a glob pattern.",
            {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string"},
                    "path": {"type": "string"},
                },
                "required": ["pattern"],
            },
            self._glob,
        )
        self.register(
            "Grep",
            "Search project text files with a regular expression.",
            {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string"},
                    "path": {"type": "string"},
                    "glob": {"type": "string"},
                    "case_sensitive": {"type": "boolean"},
                },
                "required": ["pattern"],
            },
            self._grep,
        )
        self.register(
            "Bash",
            "Run a Bash command in the project root with a timeout.",
            {
                "type": "object",
                "properties": {"command": {"type": "string"}},
                "required": ["command"],
            },
            self._bash,
        )
        self.register(
            "WebFetch",
            "Fetch a public HTTP(S) URL and return its text response body.",
            {
                "type": "object",
                "properties": {"url": {"type": "string"}},
                "required": ["url"],
            },
            self._web_fetch,
        )

    def register(
        self,
        name: str,
        description: str,
        parameters: dict[str, object],
        function: Callable[[dict[str, object]], str],
    ) -> None:
        if name in self._tools:
            raise ValueError(f"Tool {name!r} is already registered.")
        self._tools[name] = Tool(
            spec=ToolSpec(name=name, description=description, parameters=parameters),
            run=function,
        )

    @property
    def tools(self) -> Mapping[str, Tool]:
        return self._tools

    def specs(self) -> list[ToolSpec]:
        return [tool.spec for tool in self._tools.values()]

    def execute(self, name: str, arguments: object) -> str:
        return self.execute_with_status(name, arguments).result

    def execute_with_status(self, name: str, arguments: object) -> ToolExecution:
        tool = self._tools.get(name)
        if tool is None:
            return ToolExecution(f"Error: unknown tool {name!r}.", "error")
        if not isinstance(arguments, dict):
            return ToolExecution(
                "Error: tool arguments must be a JSON object.", "error"
            )
        if self.permission_manager is not None:
            preview = ""
            if name == "Write":
                try:
                    path_text = self._string_argument(arguments, "path")
                    content = self._present_string_argument(arguments, "content")
                    path = self._resolve_path(path_text)
                except ToolInputError as exc:
                    return ToolExecution(f"Error: {exc}", "error")
                preview, preview_error = self.permission_manager.write_preview(
                    path, content
                )
                if preview_error:
                    return ToolExecution(preview_error, "error")
            if name == "Edit":
                try:
                    path_text = self._string_argument(arguments, "path")
                    old_string = self._string_argument(arguments, "old_string")
                    new_string = self._present_string_argument(
                        arguments, "new_string"
                    )
                    path = self._resolve_path(path_text)
                except ToolInputError as exc:
                    return ToolExecution(f"Error: {exc}", "error")
                preview, preview_error = self.permission_manager.edit_preview(
                    path, old_string, new_string
                )
                if preview_error:
                    outcome = "denied" if preview_error.startswith("Denied:") else "error"
                    return ToolExecution(preview_error, outcome)
            denied = self.permission_manager.authorize(name, arguments, preview)
            if denied:
                return ToolExecution(denied, "denied")
        try:
            result = tool.run(arguments)
            outcome: Literal["success", "error", "denied"] = "success"
        except ToolInputError as exc:
            result = f"Error: {exc}"
            outcome = "error"
        except (OSError, UnicodeError, httpx.HTTPError) as exc:
            result = f"Error running {name}: {exc}"
            outcome = "error"
        if name == "Bash" and result.startswith("exit code: "):
            exit_code = result.splitlines()[0].removeprefix("exit code: ")
            if exit_code != "0":
                outcome = "error"
        return ToolExecution(
            truncate_output(result, self.max_output_chars), outcome
        )

    @staticmethod
    def _get_time(arguments: dict[str, object]) -> str:
        if arguments:
            raise ToolInputError("get_time takes no arguments.")
        return datetime.now().astimezone().isoformat(timespec="seconds")

    @staticmethod
    def _string_argument(
        arguments: dict[str, object],
        name: str,
        *,
        required: bool = True,
        default: str = "",
    ) -> str:
        value = arguments.get(name, default)
        if not isinstance(value, str):
            raise ToolInputError(f"'{name}' must be a string.")
        if required and not value:
            raise ToolInputError(f"'{name}' cannot be empty.")
        return value

    @staticmethod
    def _integer_argument(
        arguments: dict[str, object], name: str, default: int
    ) -> int:
        value = arguments.get(name, default)
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ToolInputError(f"'{name}' must be a positive integer.")
        return value

    @staticmethod
    def _present_string_argument(
        arguments: dict[str, object], name: str
    ) -> str:
        if name not in arguments or not isinstance(arguments[name], str):
            raise ToolInputError(f"'{name}' must be provided as a string.")
        return arguments[name]

    def _resolve_path(self, value: str, *, base: Path | None = None) -> Path:
        candidate = Path(value)
        if not candidate.is_absolute():
            candidate = (base or self.project_root) / candidate
        resolved = candidate.resolve()
        if not resolved.is_relative_to(self.project_root):
            raise ToolInputError("path must stay inside the project root.")
        return resolved

    def _read(self, arguments: dict[str, object]) -> str:
        path_text = self._string_argument(arguments, "path")
        offset = self._integer_argument(arguments, "offset", 1)
        limit = self._integer_argument(arguments, "limit", 2000)
        path = self._resolve_path(path_text)
        with path.open(encoding="utf-8") as file:
            selected = islice(file, offset - 1, offset - 1 + limit)
            return "\n".join(
                f"{line_number}: {_strip_line_ending(line)}"
                for line_number, line in enumerate(selected, start=offset)
            )

    def _write(self, arguments: dict[str, object]) -> str:
        path_text = self._string_argument(arguments, "path")
        content = self._present_string_argument(arguments, "content")
        path = self._resolve_path(path_text)
        path.write_text(content, encoding="utf-8")
        return f"Wrote {len(content)} characters to {path.relative_to(self.project_root)}."

    def _edit(self, arguments: dict[str, object]) -> str:
        path_text = self._string_argument(arguments, "path")
        old_string = self._string_argument(arguments, "old_string")
        new_string = self._present_string_argument(arguments, "new_string")
        path = self._resolve_path(path_text)
        original = path.read_text(encoding="utf-8")
        matches = original.count(old_string)
        if matches != 1:
            raise ToolInputError(
                f"old_string must match exactly once; found {matches} matches."
            )
        path.write_text(original.replace(old_string, new_string, 1), encoding="utf-8")
        return f"Edited {path.relative_to(self.project_root)}."

    def _glob(self, arguments: dict[str, object]) -> str:
        pattern = self._string_argument(arguments, "pattern")
        path_text = self._string_argument(
            arguments, "path", required=False, default="."
        )
        base = self._resolve_path(path_text)
        try:
            matches = sorted(
                item.relative_to(self.project_root).as_posix()
                for item in base.glob(pattern)
                if item.is_file()
                and not self._contains_ignored_directory(
                    item.relative_to(self.project_root)
                )
                and item.resolve().is_relative_to(self.project_root)
            )
        except (NotImplementedError, ValueError) as exc:
            raise ToolInputError(f"invalid glob pattern: {exc}") from exc
        return "\n".join(matches) if matches else "No files matched."

    def _grep(self, arguments: dict[str, object]) -> str:
        pattern_text = self._string_argument(arguments, "pattern")
        path_text = self._string_argument(
            arguments, "path", required=False, default="."
        )
        glob_pattern = self._string_argument(
            arguments, "glob", required=False, default="**/*"
        )
        case_sensitive = arguments.get("case_sensitive", True)
        if not isinstance(case_sensitive, bool):
            raise ToolInputError("'case_sensitive' must be a boolean.")
        try:
            expression = re.compile(
                pattern_text, 0 if case_sensitive else re.IGNORECASE
            )
        except re.error as exc:
            raise ToolInputError(f"invalid regular expression: {exc}") from exc
        base = self._resolve_path(path_text)
        if base.is_file():
            candidates = [base]
        else:
            try:
                candidates = sorted(base.glob(glob_pattern))
            except (NotImplementedError, ValueError) as exc:
                raise ToolInputError(f"invalid glob pattern: {exc}") from exc

        results: list[str] = []
        for path in candidates:
            if (
                not path.is_file()
                or self._contains_ignored_directory(
                    path.relative_to(self.project_root)
                )
                or not path.resolve().is_relative_to(self.project_root)
            ):
                continue
            try:
                with path.open(encoding="utf-8", errors="replace") as file:
                    for line_number, line in enumerate(file, start=1):
                        if expression.search(line):
                            relative = path.relative_to(self.project_root).as_posix()
                            results.append(
                                f"{relative}:{line_number}:"
                                f"{_strip_line_ending(line)}"
                            )
            except OSError as exc:
                results.append(f"Error reading {path}: {exc}")
        return "\n".join(results) if results else "No matches found."

    def _bash(self, arguments: dict[str, object]) -> str:
        command = self._string_argument(arguments, "command")
        bash = shutil.which("bash")
        if bash is None:
            raise ToolInputError(
                "Bash executable was not found. Install Bash (for example Git Bash) "
                "and ensure bash.exe is on PATH."
            )
        try:
            completed = subprocess.run(
                [bash, "-lc", command],
                cwd=self.project_root,
                capture_output=True,
                text=True,
                timeout=self.bash_timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            stdout = exc.stdout or ""
            stderr = exc.stderr or ""
            if isinstance(stdout, bytes):
                stdout = stdout.decode(errors="replace")
            if isinstance(stderr, bytes):
                stderr = stderr.decode(errors="replace")
            return (
                f"Command timed out after {self.bash_timeout:g} seconds.\n"
                f"stdout:\n{stdout}\nstderr:\n{stderr}"
            )
        output = f"stdout:\n{completed.stdout}\nstderr:\n{completed.stderr}"
        return f"exit code: {completed.returncode}\n{output}"

    def _web_fetch(self, arguments: dict[str, object]) -> str:
        url = self._string_argument(arguments, "url")
        try:
            parsed = urlparse(url)
            _ = parsed.port
        except ValueError as exc:
            raise ToolInputError(f"invalid URL: {exc}") from exc
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ToolInputError("url must be an absolute HTTP or HTTPS URL.")
        if parsed.username or parsed.password:
            raise ToolInputError("URLs containing embedded credentials are not allowed.")
        with httpx.Client(
            timeout=self.web_timeout, follow_redirects=False
        ) as client:
            try:
                response_context = client.stream("GET", url)
            except httpx.InvalidURL as exc:
                raise ToolInputError(f"invalid URL: {exc}") from exc
            with response_context as response:
                if 300 <= response.status_code < 400:
                    raise ToolInputError(
                        f"WebFetch does not follow redirects (HTTP {response.status_code})."
                    )
                response.raise_for_status()
                chunks: list[bytes] = []
                total_bytes = 0
                for chunk in response.iter_bytes():
                    total_bytes += len(chunk)
                    if total_bytes > self.max_web_bytes:
                        raise ToolInputError(
                            f"response exceeded {self.max_web_bytes} bytes."
                        )
                    chunks.append(chunk)
                content_type = response.headers.get("content-type", "unknown")
                body = b"".join(chunks).decode(
                    response.encoding or "utf-8", errors="replace"
                )
                return f"HTTP {response.status_code} ({content_type})\n{body}"

    @staticmethod
    def _contains_ignored_directory(path: Path) -> bool:
        ignored = {".git", ".venv", "venv", "node_modules", "__pycache__"}
        return any(part in ignored for part in path.parts)
