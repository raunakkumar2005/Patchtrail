"""Recognize GitHub issue references and the repository of a local checkout."""

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

_NAME = r"[A-Za-z0-9_.-]+"
_NUMBER = re.compile(r"#?(\d+)")
_SHORTHAND = re.compile(rf"({_NAME})/({_NAME})#(\d+)")
_ISSUE_URL = re.compile(
    rf"https?://(?:www\.)?github\.com/({_NAME})/({_NAME})/issues/(\d+)(?:[/?#].*)?",
    re.IGNORECASE,
)
_REMOTE = re.compile(
    rf"(?:^|[/@])github\.com[:/]({_NAME})/({_NAME}?)(?:\.git)?/?$", re.IGNORECASE
)


@dataclass(frozen=True)
class IssueReference:
    number: int
    owner: str | None = None
    repository: str | None = None


def parse_issue_reference(text: str) -> IssueReference | None:
    """Parse `123`, `#123`, `owner/repo#123`, or an issue URL; else None."""
    text = text.strip()
    if match := _NUMBER.fullmatch(text):
        return IssueReference(int(match[1]))
    if match := _SHORTHAND.fullmatch(text) or _ISSUE_URL.fullmatch(text):
        return IssueReference(int(match[3]), match[1], match[2])
    return None


def github_repository(project_root: Path) -> tuple[str, str] | None:
    """Return owner/name from the `upstream` remote, or else `origin`."""
    for remote in ("upstream", "origin"):
        try:
            result = subprocess.run(
                ["git", "remote", "get-url", remote],
                cwd=project_root,
                check=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if result.returncode != 0:
            continue
        match = _REMOTE.search(result.stdout.strip())
        if match:
            return match[1], match[2]
    return None
