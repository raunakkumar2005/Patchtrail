"""Helpers for project files and the tool's private `.agent` directory."""

import os
import subprocess
from pathlib import Path

IGNORED_DIRECTORIES = frozenset(
    {
        ".agent", ".git", ".hg", ".svn", ".tox", ".venv", "__pycache__", "build",
        "dist", "node_modules", "vendor", "venv",
    }
)


def ensure_agent_directory(project_root: Path) -> Path:
    """Create `.agent` with its own ignore file so Git never picks it up."""
    directory = project_root / ".agent"
    directory.mkdir(parents=True, exist_ok=True)
    ignore = directory / ".gitignore"
    if not ignore.exists():
        ignore.write_text(
            "# Local transcripts and caches; do not commit.\n*\n",
            encoding="utf-8",
            newline="\n",
        )
    return directory


def read_text_exact(path: Path) -> str:
    """Read UTF-8 text without translating its line endings."""
    return path.read_bytes().decode("utf-8")


def write_text_exact(path: Path, text: str) -> None:
    path.write_bytes(text.encode("utf-8"))


def uses_crlf(text: str) -> bool:
    crlf = text.count("\r\n")
    return crlf > text.count("\n") - crlf


def to_crlf(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\n", "\r\n")


def replace_exact(original: str, old: str, new: str) -> tuple[str, int]:
    """Replace one unique match, keeping the file's line-ending style.

    Returns the updated text and the match count; the text is unchanged unless
    there is exactly one match.
    """
    matches = original.count(old)
    if matches == 0 and "\n" in old and "\r\n" in original:
        old = to_crlf(old)
        matches = original.count(old)
    if matches != 1:
        return original, matches
    if uses_crlf(original):
        new = to_crlf(new)
    return original.replace(old, new, 1), 1


def project_files(project_root: Path) -> list[str]:
    """List project files as sorted forward-slash paths.

    Uses Git so ignored files are left out and dependency folders are never
    walked; falls back to a pruned walk outside a repository.
    """
    try:
        output = subprocess.run(
            ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            cwd=project_root, check=True, capture_output=True, timeout=60,
        ).stdout
        names = {os.fsdecode(name) for name in output.split(b"\0") if name}
    except (OSError, subprocess.SubprocessError):
        names = set()
        for current, directories, files in os.walk(project_root):
            directories[:] = [d for d in directories if d not in IGNORED_DIRECTORIES]
            folder = Path(current).relative_to(project_root)
            names.update((folder / name).as_posix() for name in files)
    return sorted(
        name
        for name in names
        if not IGNORED_DIRECTORIES.intersection(name.split("/")[:-1])
        and not (project_root / name).is_symlink()
        and (project_root / name).is_file()
    )
