import json
import os
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import cast

from agent_cli.types import Message, Role, ToolCall
from agent_cli.workspace import ensure_agent_directory


class SessionStoreError(RuntimeError):
    """Raised when a session cannot be saved, loaded, or listed."""


@dataclass(frozen=True)
class SessionInfo:
    session_id: str
    message_count: int
    updated_at: datetime
    preview: str


class SessionStore:
    def __init__(self, project_root: Path) -> None:
        self.project_root = project_root.resolve()
        self.directory = self.project_root / ".agent" / "sessions"

    def create(self) -> str:
        session_id = str(uuid.uuid4())
        self._ensure_directory_inside_project()
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise SessionStoreError(
                f"Cannot create session directory {self.directory}: {exc}"
            ) from exc
        self.save(session_id, [])
        return session_id

    @staticmethod
    def canonical_id(session_id: str) -> str:
        return SessionStore._validate_id(session_id)

    def save(self, session_id: str, messages: list[Message]) -> None:
        path = self._session_path(session_id)
        try:
            ensure_agent_directory(self.project_root)
            path.parent.mkdir(parents=True, exist_ok=True)
            lines = [
                json.dumps(self._message_to_json(message), ensure_ascii=False)
                for message in messages
            ]
        except (TypeError, ValueError) as exc:
            raise SessionStoreError(
                f"Cannot serialize session {session_id}: {exc}"
            ) from exc
        except OSError as exc:
            raise SessionStoreError(
                f"Cannot create storage for session {session_id}: {exc}"
            ) from exc

        temporary_path = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        try:
            with temporary_path.open("w", encoding="utf-8", newline="\n") as file:
                for line in lines:
                    file.write(line + "\n")
                file.flush()
                os.fsync(file.fileno())
            temporary_path.replace(path)
        except OSError as exc:
            cleanup_error = ""
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError as cleanup_exc:
                cleanup_error = f" Temporary file cleanup also failed: {cleanup_exc}"
            raise SessionStoreError(
                f"Cannot save session {session_id} to {path}: {exc}{cleanup_error}"
            ) from exc

    def load(self, session_id: str) -> list[Message]:
        path = self._session_path(session_id)
        try:
            with path.open(encoding="utf-8") as file:
                return [
                    self._parse_message(line, path, line_number)
                    for line_number, line in enumerate(file, start=1)
                    if line.strip()
                ]
        except FileNotFoundError as exc:
            raise SessionStoreError(f"Session {session_id} was not found.") from exc
        except (OSError, UnicodeError) as exc:
            raise SessionStoreError(f"Cannot read session {session_id}: {exc}") from exc

    def list_sessions(self) -> list[SessionInfo]:
        self._ensure_directory_inside_project()
        if not self.directory.exists():
            return []
        sessions: list[SessionInfo] = []
        try:
            paths = sorted(
                self.directory.glob("*.jsonl"),
                key=lambda item: item.stat().st_mtime,
                reverse=True,
            )
        except OSError as exc:
            raise SessionStoreError(
                f"Cannot list sessions in {self.directory}: {exc}"
            ) from exc

        for path in paths:
            session_id = path.stem
            self._validate_id(session_id)
            try:
                message_count = 0
                preview = "(no user messages)"
                found_user = False
                with path.open(encoding="utf-8") as file:
                    for line_number, line in enumerate(file, start=1):
                        if not line.strip():
                            continue
                        message = self._parse_message(line, path, line_number)
                        message_count += 1
                        if not found_user and message.role == "user":
                            found_user = True
                            preview = " ".join(message.content.split())
                            if len(preview) > 80:
                                preview = preview[:77] + "..."
                sessions.append(
                    SessionInfo(
                        session_id=session_id,
                        message_count=message_count,
                        updated_at=datetime.fromtimestamp(path.stat().st_mtime),
                        preview=preview,
                    )
                )
            except (OSError, UnicodeError) as exc:
                raise SessionStoreError(f"Cannot read session file {path}: {exc}") from exc
        return sessions

    def _session_path(self, session_id: str) -> Path:
        self._ensure_directory_inside_project()
        canonical_id = self._validate_id(session_id)
        path = self.directory / f"{canonical_id}.jsonl"
        if not path.resolve().is_relative_to(self.directory.resolve()):
            raise SessionStoreError("Session file path escaped the sessions directory.")
        return path

    def _ensure_directory_inside_project(self) -> None:
        try:
            resolved_directory = self.directory.resolve()
        except OSError as exc:
            raise SessionStoreError(
                f"Cannot resolve session directory {self.directory}: {exc}"
            ) from exc
        if not resolved_directory.is_relative_to(self.project_root):
            raise SessionStoreError(
                f"Session directory must stay inside the project root: {self.directory}"
            )

    @staticmethod
    def _validate_id(session_id: str) -> str:
        try:
            return str(uuid.UUID(session_id))
        except (ValueError, AttributeError) as exc:
            raise SessionStoreError(
                f"Invalid session ID {session_id!r}; expected a UUID."
            ) from exc

    @staticmethod
    def _message_to_json(message: Message) -> dict[str, object]:
        return {
            "role": message.role,
            "content": message.content,
            "name": message.name,
            "tool_calls": [
                {
                    "name": call.name,
                    "arguments": call.arguments,
                    "provider_data": call.provider_data,
                }
                for call in message.tool_calls
            ],
        }

    @classmethod
    def _parse_message(cls, line: str, path: Path, line_number: int) -> Message:
        try:
            value = json.loads(line)
        except json.JSONDecodeError as exc:
            raise SessionStoreError(
                f"Malformed JSON in {path} at line {line_number}: {exc.msg}"
            ) from exc
        if not isinstance(value, dict):
            raise SessionStoreError(
                f"Invalid message in {path} at line {line_number}: expected an object."
            )

        role = value.get("role")
        content = value.get("content")
        name = value.get("name")
        raw_calls = value.get("tool_calls", [])
        if role not in {"system", "user", "assistant", "tool"}:
            raise SessionStoreError(
                f"Invalid role in {path} at line {line_number}."
            )
        if not isinstance(content, str):
            raise SessionStoreError(
                f"Invalid content in {path} at line {line_number}."
            )
        if name is not None and not isinstance(name, str):
            raise SessionStoreError(
                f"Invalid message name in {path} at line {line_number}."
            )
        if not isinstance(raw_calls, list):
            raise SessionStoreError(
                f"Invalid tool_calls in {path} at line {line_number}."
            )

        calls: list[ToolCall] = []
        for call in raw_calls:
            if not isinstance(call, dict) or not isinstance(call.get("name"), str):
                raise SessionStoreError(
                    f"Invalid tool call in {path} at line {line_number}."
                )
            if "arguments" not in call:
                raise SessionStoreError(
                    f"Missing tool-call arguments in {path} at line {line_number}."
                )
            provider_data = call.get("provider_data")
            if provider_data is not None and not isinstance(provider_data, dict):
                raise SessionStoreError(
                    f"Invalid provider_data in {path} at line {line_number}."
                )
            calls.append(
                ToolCall(
                    name=call["name"],
                    arguments=call.get("arguments"),
                    provider_data=provider_data,
                )
            )
        return Message(
            role=cast(Role, role),
            content=content,
            name=name,
            tool_calls=tuple(calls),
        )
