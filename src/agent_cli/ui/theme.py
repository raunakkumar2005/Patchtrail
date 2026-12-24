import json
import os
import uuid
from dataclasses import dataclass
from pathlib import Path

from prompt_toolkit.styles import Style as PromptStyle
from rich.theme import Theme


@dataclass(frozen=True)
class ThemePalette:
    name: str
    success: str
    error: str
    warning: str
    muted: str
    accent: str
    info: str
    pending: str
    syntax_theme: str
    prompt_success: str
    prompt_error: str
    prompt_warning: str
    prompt_muted: str
    prompt_accent: str
    prompt_info: str
    prompt_menu: str = "bg:#262626 #d0d0d0"
    prompt_menu_current: str = "bg:#005f87 #ffffff bold"

    def rich_theme(self) -> Theme:
        return Theme(
            {
                "agent.success": self.success,
                "agent.error": self.error,
                "agent.warning": self.warning,
                "agent.muted": self.muted,
                "agent.accent": self.accent,
                "agent.info": self.info,
                "agent.pending": self.pending,
            }
        )

    def prompt_style(self) -> PromptStyle:
        return PromptStyle.from_dict(
            {
                # The defaults swap text and background, which hid the text.
                "bottom-toolbar": f"noreverse {self.prompt_muted}",
                "bottom-toolbar.context-warning": self.prompt_warning,
                "bottom-toolbar.context-critical": self.prompt_error,
                "completion-menu": self.prompt_menu,
                "completion-menu.completion": self.prompt_menu,
                "completion-menu.completion.current": (
                    f"noreverse {self.prompt_menu_current}"
                ),
                "completion-menu.meta.completion": self.prompt_menu,
                "completion-menu.meta.completion.current": self.prompt_menu_current,
                "prompt": self.prompt_accent,
            }
        )


THEMES: dict[str, ThemePalette] = {
    "dark": ThemePalette(
        "dark",
        "green",
        "bright_red",
        "yellow",
        "dim",
        "bright_cyan",
        "cyan",
        "bright_yellow",
        "monokai",
        "#55cc77",
        "#ff5555",
        "#ffcc44",
        "#888888",
        "#55ddee",
        "#66aaff",
    ),
    "light": ThemePalette(
        "light",
        "dark_green",
        "red",
        "dark_orange",
        "grey50",
        "dark_blue",
        "blue",
        "dark_orange",
        "friendly",
        "#176b2c",
        "#a40000",
        "#8a4b00",
        "#666666",
        "#174ea6",
        "#185abc",
        "bg:#e8e8e8 #222222",
        "bg:#174ea6 #ffffff bold",
    ),
    "high-contrast": ThemePalette(
        "high-contrast",
        "bold white on dark_green",
        "bold white on dark_red",
        "bold black on bright_yellow",
        "white",
        "bold black on bright_cyan",
        "bold white on dark_blue",
        "bold black on bright_yellow",
        "monokai",
        "bold fg:#ffffff bg:#006600",
        "bold fg:#ffffff bg:#aa0000",
        "bold fg:#000000 bg:#ffff00",
        "#ffffff",
        "bold fg:#000000 bg:#00ffff",
        "bold fg:#ffffff bg:#0033aa",
        "bg:#000000 #ffffff",
        "bg:#ffff00 #000000 bold",
    ),
    "colorblind-safe": ThemePalette(
        "colorblind-safe",
        "bright_blue",
        "bright_yellow",
        "bright_magenta",
        "dim",
        "bright_cyan",
        "bright_blue",
        "bright_magenta",
        "monokai",
        "#3b82f6",
        "#f59e0b",
        "#d946ef",
        "#888888",
        "#06b6d4",
        "#2563eb",
    ),
}


class UIConfigStore:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or Path.home() / ".learning-agent" / "config.json"

    def load_theme(self) -> ThemePalette:
        if not self.path.exists():
            return THEMES["dark"]
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"Cannot load UI config {self.path}: {exc}") from exc
        if not isinstance(data, dict):
            raise ValueError(f"UI config {self.path} must contain a JSON object.")
        name = data.get("theme", "dark")
        if not isinstance(name, str) or name not in THEMES:
            choices = ", ".join(THEMES)
            raise ValueError(f"Unknown UI theme {name!r}; choose from {choices}.")
        return THEMES[name]

    def save_theme(self, theme_name: str) -> ThemePalette:
        if theme_name not in THEMES:
            choices = ", ".join(THEMES)
            raise ValueError(f"Unknown UI theme {theme_name!r}; choose from {choices}.")
        data: dict[str, object] = {}
        if self.path.exists():
            try:
                loaded = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError) as exc:
                raise ValueError(f"Cannot load UI config {self.path}: {exc}") from exc
            if not isinstance(loaded, dict):
                raise ValueError(f"UI config {self.path} must contain a JSON object.")
            data = loaded
        data["theme"] = theme_name
        temporary_path = self.path.with_name(f".{self.path.name}.{uuid.uuid4().hex}.tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary_path.write_text(
                json.dumps(data, indent=2) + os.linesep,
                encoding="utf-8",
            )
            temporary_path.replace(self.path)
        except OSError as exc:
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError as cleanup_error:
                raise ValueError(
                    f"Cannot save UI config {self.path}: {exc}; "
                    f"temporary cleanup failed: {cleanup_error}"
                ) from exc
            raise ValueError(f"Cannot save UI config {self.path}: {exc}") from exc
        return THEMES[theme_name]
