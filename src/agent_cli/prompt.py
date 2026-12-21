import platform
import sys
from pathlib import Path


BASE_INSTRUCTIONS = (
    "You are a helpful coding assistant. Use get_time only when the user asks "
    "for the current time. Otherwise answer directly."
)


class PromptAssemblyError(RuntimeError):
    """Raised when project instructions cannot be loaded safely."""


def build_system_prompt(project_root: Path) -> str:
    root = project_root.resolve()
    sections = [
        ("Base instructions", BASE_INSTRUCTIONS),
        (
            "Environment",
            "\n".join(
                [
                    f"Project root: {root}",
                    f"Operating system: {platform.platform()}",
                    f"Python: {sys.version.split()[0]}",
                ]
            ),
        ),
    ]

    notes_path = root / "AGENT.md"
    try:
        if notes_path.exists() or notes_path.is_symlink():
            resolved_notes = notes_path.resolve()
            if not resolved_notes.is_relative_to(root):
                raise PromptAssemblyError(
                    f"Project notes file resolves outside the project root: {notes_path}"
                )
            notes = resolved_notes.read_text(encoding="utf-8").strip()
            sections.append(
                (
                    "Project notes (AGENT.md)",
                    notes if notes else "(file is empty)",
                )
            )
        else:
            sections.append(("Project notes (AGENT.md)", "(not present)"))
    except (OSError, UnicodeError) as exc:
        raise PromptAssemblyError(
            f"Cannot read project notes file {notes_path}: {exc}"
        ) from exc

    return "\n\n".join(f"## {title}\n{content}" for title, content in sections)
