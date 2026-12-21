from pathlib import Path

from rich.text import Text
from rich.tree import Tree


IGNORED_DIRECTORIES = {
    ".agent",
    ".git",
    ".venv",
    "__pycache__",
    "node_modules",
    "venv",
}


class RepositoryTreeWidget:
    def __init__(self, *, max_depth: int = 3, max_entries: int = 120) -> None:
        if max_depth < 1 or max_entries < 1:
            raise ValueError("Tree limits must be positive.")
        self.max_depth = max_depth
        self.max_entries = max_entries

    def render(self, project_root: Path) -> Tree:
        root = project_root.resolve()
        tree = Tree(Text(root.name or str(root), style="bold agent.accent"))
        remaining = self.max_entries

        def add_children(parent: Tree, directory: Path, depth: int) -> None:
            nonlocal remaining
            if depth >= self.max_depth or remaining <= 0:
                return
            try:
                entries = sorted(directory.iterdir(), key=lambda item: (item.is_file(), item.name.casefold()))
            except OSError as exc:
                parent.add(Text(f"Cannot read directory: {exc}", style="agent.error"))
                return
            for entry in entries:
                if remaining <= 0:
                    parent.add(Text("… tree entry limit reached", style="agent.muted"))
                    return
                if entry.name in IGNORED_DIRECTORIES or entry.is_symlink():
                    continue
                remaining -= 1
                child = parent.add(Text(entry.name, style="agent.info"))
                if entry.is_dir():
                    add_children(child, entry, depth + 1)

        add_children(tree, root, 0)
        return tree
