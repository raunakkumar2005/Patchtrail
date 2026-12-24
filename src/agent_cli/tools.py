import fnmatch
import ipaddress
import json
import os
import re
import shutil
import socket
import sys
from collections.abc import Callable, Iterator, Mapping
from itertools import islice
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

import httpx

from agent_cli.permissions import PermissionManager
from agent_cli.process import run_process
from agent_cli.types import ToolSpec
from agent_cli.workspace import (
    read_text_exact,
    replace_exact,
    to_crlf,
    uses_crlf,
    write_text_exact,
)


DEFAULT_MAX_OUTPUT_CHARS = 12_000
TRUNCATION_MARKER = "\n[truncated]"
MAX_GREP_RESULTS = 500
GREP_WORKER = Path(__file__).with_name("grep_worker.py")
IGNORED_DIRECTORIES = {
    ".agent", ".git", ".venv", "venv", "node_modules", "__pycache__",
}


def _strip_line_ending(line: str) -> str:
    return line.rstrip("\r\n")


class ToolInputError(ValueError):
    """Raised when a model supplied invalid arguments for a tool."""


@dataclass(frozen=True)
class Tool:
    spec: ToolSpec
    run: Callable[[dict[str, object]], str]
    preview: Callable[[dict[str, object]], str] | None = None


@dataclass(frozen=True)
class ToolExecution:
    """A tool result bounded for the model, plus the complete text for the UI."""

    result: str
    outcome: Literal["success", "error", "denied"]
    full_result: str = ""

    @property
    def complete(self) -> str:
        return self.full_result or self.result


def truncate_output(text: str, limit: int) -> str:
    if limit < len(TRUNCATION_MARKER):
        raise ValueError("Output limit must fit the truncation marker.")
    if len(text) <= limit:
        return text
    return text[: limit - len(TRUNCATION_MARKER)] + TRUNCATION_MARKER


def bound_result(text: str, limit: int) -> str:
    """Fit a result in the limit, keeping JSON objects valid by shortening them."""
    if len(text) <= limit:
        return text
    try:
        payload = json.loads(text)
    except ValueError:
        return truncate_output(text, limit)
    if not isinstance(payload, dict):
        return truncate_output(text, limit)
    for max_chars, max_items in (
        (6_000, 50), (3_000, 40), (1_500, 30), (800, 20), (400, 12), (200, 6), (80, 3),
    ):
        shortened = {
            "_truncated": "Long strings and lists were shortened to fit.",
            **_shorten(payload, max_chars, max_items),
        }
        rendered = json.dumps(shortened, indent=1, ensure_ascii=False)
        if len(rendered) <= limit:
            return rendered
    return truncate_output(text, limit)


def _shorten(value, max_chars: int, max_items: int):
    if isinstance(value, str) and len(value) > max_chars:
        half = max_chars // 2
        return f"{value[:half]} ...[shortened]... {value[-half:]}"
    if isinstance(value, list):
        return [_shorten(item, max_chars, max_items) for item in value[:max_items]]
    if isinstance(value, dict):
        # Objects describe records, so only unusually wide ones are cut.
        return {
            key: _shorten(item, max_chars, max_items)
            for key, item in list(value.items())[: max(20, max_items)]
        }
    return value


class ToolRegistry:
    def __init__(
        self,
        project_root: Path,
        *,
        max_output_chars: int = DEFAULT_MAX_OUTPUT_CHARS,
        bash_timeout: float = 15.0,
        web_timeout: float = 15.0,
        max_web_bytes: int = 1_000_000,
        grep_timeout: float = 15.0,
        permission_manager: PermissionManager | None = None,
    ) -> None:
        if max_output_chars < len(TRUNCATION_MARKER):
            raise ValueError("max_output_chars is too small.")
        if min(bash_timeout, web_timeout, grep_timeout, max_web_bytes) <= 0:
            raise ValueError("Tool timeouts and WebFetch byte limit must be positive.")
        self.project_root = project_root.resolve()
        self.max_output_chars = max_output_chars
        self.bash_timeout = bash_timeout
        self.web_timeout = web_timeout
        self.max_web_bytes = max_web_bytes
        self.grep_timeout = grep_timeout
        self.permission_manager = permission_manager
        self.is_cancelled: Callable[[], bool] = lambda: False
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
            "Write complete text content to a project file, creating parent folders.",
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
        *,
        preview: Callable[[dict[str, object]], str] | None = None,
    ) -> None:
        if name in self._tools:
            raise ValueError(f"Tool {name!r} is already registered.")
        self._tools[name] = Tool(
            spec=ToolSpec(name=name, description=description, parameters=parameters),
            run=function,
            preview=preview,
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
        try:
            return self._authorize_and_run(name, tool, arguments)
        except ToolInputError as exc:
            message = f"Error: {exc}"
        except Exception as exc:
            # A failing tool must never take down the session.
            detail = str(exc) or type(exc).__name__
            message = f"Error running {name}: {detail}"
        return ToolExecution(
            truncate_output(message, self.max_output_chars), "error", message
        )

    def _authorize_and_run(
        self, name: str, tool: Tool, arguments: dict[str, object]
    ) -> ToolExecution:
        if self.permission_manager is not None:
            preview = tool.preview(arguments) if tool.preview else ""
            if name == "Write":
                path = self._resolve_path(self._string_argument(arguments, "path"))
                content = self._present_string_argument(arguments, "content")
                preview, preview_error = self.permission_manager.write_preview(
                    path, content
                )
                if preview_error:
                    return ToolExecution(preview_error, "error")
            if name == "Edit":
                path = self._resolve_path(self._string_argument(arguments, "path"))
                old_string = self._string_argument(arguments, "old_string")
                new_string = self._present_string_argument(arguments, "new_string")
                preview, preview_error = self.permission_manager.edit_preview(
                    path, old_string, new_string
                )
                if preview_error:
                    return ToolExecution(preview_error, "error")
            denied = self.permission_manager.authorize(name, arguments, preview)
            if denied:
                return ToolExecution(denied, "denied")
        result = tool.run(arguments)
        outcome: Literal["success", "error", "denied"] = "success"
        if name == "Bash" and result.startswith("exit code: "):
            exit_code = result.splitlines()[0].removeprefix("exit code: ")
            if exit_code != "0":
                outcome = "error"
        elif name == "Bash":
            outcome = "error"
        return ToolExecution(
            bound_result(result, self.max_output_chars), outcome, result
        )

    def can_read(self, path: Path) -> bool:
        """Whether permission rules let a tool read this file without asking."""
        return self.permission_manager is None or self.permission_manager.can_read(
            path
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
        if path.is_file():
            try:
                if uses_crlf(read_text_exact(path)):
                    content = to_crlf(content)
            except UnicodeDecodeError:
                pass  # Replacing a non-UTF-8 file; there is no style to keep.
        path.parent.mkdir(parents=True, exist_ok=True)
        write_text_exact(path, content)
        return f"Wrote {len(content)} characters to {path.relative_to(self.project_root)}."

    def _edit(self, arguments: dict[str, object]) -> str:
        path_text = self._string_argument(arguments, "path")
        old_string = self._string_argument(arguments, "old_string")
        new_string = self._present_string_argument(arguments, "new_string")
        path = self._resolve_path(path_text)
        updated, matches = replace_exact(
            read_text_exact(path), old_string, new_string
        )
        if matches != 1:
            raise ToolInputError(
                f"old_string must match exactly once; found {matches} matches."
            )
        write_text_exact(path, updated)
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
                for item in self._matching_files(base, pattern)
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
            re.compile(pattern_text)
        except re.error as exc:
            raise ToolInputError(f"invalid regular expression: {exc}") from exc
        base = self._resolve_path(path_text)
        if base.is_file():
            candidates = [base]
        else:
            try:
                candidates = sorted(self._matching_files(base, glob_pattern))
            except (NotImplementedError, ValueError) as exc:
                raise ToolInputError(f"invalid glob pattern: {exc}") from exc

        files: list[tuple[str, str]] = []
        withheld = 0
        for path in candidates:
            relative = path.relative_to(self.project_root)
            if (
                not path.is_file()
                or self._contains_ignored_directory(relative)
                or not path.resolve().is_relative_to(self.project_root)
            ):
                continue
            if not self.can_read(path):
                withheld += 1
                continue
            files.append((relative.as_posix(), str(path)))

        request = {
            "pattern": pattern_text,
            "case_sensitive": case_sensitive,
            "max_results": MAX_GREP_RESULTS,
            "files": files,
        }
        completed = run_process(
            [sys.executable, "-I", str(GREP_WORKER)],
            cwd=self.project_root,
            timeout=self.grep_timeout,
            is_cancelled=self.is_cancelled,
            input_bytes=json.dumps(request).encode("utf-8"),
        )
        if completed.stopped is None and completed.returncode != 0:
            raise ToolInputError(f"search failed: {completed.stderr.strip()[-500:]}")
        lines = [completed.stdout.rstrip("\n")] if completed.stdout.strip() else []
        if completed.stopped == "cancelled":
            lines.append("[search interrupted; results are incomplete]")
        elif completed.stopped is not None:
            lines.append(
                f"[search stopped after {self.grep_timeout:g} seconds; results are "
                "incomplete. Use a simpler pattern or a narrower path.]"
            )
        elif not lines:
            lines.append("No matches found.")
        if withheld:
            lines.append(f"[{withheld} files skipped by permission rules]")
        return "\n".join(lines)

    @classmethod
    def _matching_files(cls, base: Path, pattern: str) -> Iterator[Path]:
        """Glob for files without walking ignored directories where possible."""
        name_pattern = pattern.removeprefix("**/")
        if name_pattern == pattern or "/" in name_pattern or "\\" in name_pattern:
            yield from base.glob(pattern)
            return
        for current, directories, names in os.walk(base):
            directories[:] = [
                name for name in directories if name not in IGNORED_DIRECTORIES
            ]
            for name in names:
                if fnmatch.fnmatch(name, name_pattern):
                    yield Path(current) / name

    def _bash(self, arguments: dict[str, object]) -> str:
        command = self._string_argument(arguments, "command")
        bash = shutil.which("bash")
        if bash is None:
            raise ToolInputError(
                "Bash executable was not found. Install Bash (for example Git Bash) "
                "and ensure bash.exe is on PATH."
            )
        completed = run_process(
            [bash, "-lc", command],
            cwd=self.project_root,
            timeout=self.bash_timeout,
            is_cancelled=self.is_cancelled,
        )
        output = f"stdout:\n{completed.stdout}\nstderr:\n{completed.stderr}"
        if completed.stopped == "timeout":
            return f"Command timed out after {self.bash_timeout:g} seconds.\n{output}"
        if completed.stopped == "cancelled":
            return f"Command interrupted by the user.\n{output}"
        if completed.stopped == "output_limit":
            return f"Command stopped because it produced too much output.\n{output}"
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
        addresses = self._public_addresses(parsed.hostname)
        last_error: httpx.ConnectError | None = None
        with httpx.Client(
            timeout=self.web_timeout, follow_redirects=False
        ) as client:
            for address in addresses:
                try:
                    return self._fetch_from(client, url, parsed.hostname, address)
                except httpx.ConnectError as exc:
                    last_error = exc
        raise ToolInputError(f"could not connect to {parsed.hostname}: {last_error}")

    @staticmethod
    def _public_addresses(hostname: str) -> list[str]:
        """Resolve a host, refusing any that maps to a non-public address."""
        try:
            infos = socket.getaddrinfo(hostname, None, type=socket.SOCK_STREAM)
        except (OSError, UnicodeError) as exc:
            raise ToolInputError(f"could not resolve {hostname}: {exc}") from exc
        addresses = list(dict.fromkeys(str(info[4][0]) for info in infos))
        for address in addresses:
            if not _is_public_address(address):
                raise ToolInputError(
                    f"{hostname} resolves to a private or internal address."
                )
        return addresses

    def _fetch_from(
        self, client: httpx.Client, url: str, hostname: str, address: str
    ) -> str:
        """Fetch from the address that was checked, so DNS cannot change it."""
        try:
            original = httpx.URL(url)
            target = original.copy_with(host=address)
        except httpx.InvalidURL as exc:
            raise ToolInputError(f"invalid URL: {exc}") from exc
        with client.stream(
            "GET",
            target,
            headers={"Host": original.netloc.decode("ascii")},
            extensions={"sni_hostname": original.raw_host.decode("ascii")},
        ) as response:
            if 300 <= response.status_code < 400:
                raise ToolInputError(
                    f"WebFetch does not follow redirects (HTTP {response.status_code} "
                    f"to {response.headers.get('location', 'unknown')})."
                )
            if response.is_error:
                raise ToolInputError(f"{hostname} returned HTTP {response.status_code}.")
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
        return any(part in IGNORED_DIRECTORIES for part in path.parts)


def _is_public_address(value: str) -> bool:
    address = ipaddress.ip_address(value.split("%", 1)[0])
    if isinstance(address, ipaddress.IPv6Address):
        # IPv6 forms that embed an IPv4 address reach that IPv4 host.
        embedded = address.ipv4_mapped or address.sixtofour
        if address in ipaddress.ip_network("64:ff9b::/96"):
            embedded = ipaddress.IPv4Address(int(address) & 0xFFFFFFFF)
        if embedded is not None:
            address = embedded
    return address.is_global and not address.is_multicast
