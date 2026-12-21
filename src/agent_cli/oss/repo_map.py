import json
import re
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path

from agent_cli.oss.parsers import ParsedSymbol, parse_symbols


EXTENSIONS = {".py", ".js", ".jsx", ".ts", ".tsx"}
IGNORED = {".git", ".agent", ".venv", "node_modules", "dist", "build", "vendor"}


RepoSymbol = ParsedSymbol


@dataclass(frozen=True)
class RepoModule:
    path: str
    blob_hash: str
    symbols: list[RepoSymbol]
    imports: list[str]
    entry_point: bool


@dataclass(frozen=True)
class RepoMap:
    repository: str
    modules: list[RepoModule]
    import_counts: dict[str, int]
    reading_order: list[str]

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


class RepositoryMapper:
    def __init__(self, project_root: Path) -> None:
        self.project_root = project_root.resolve()
        self.cache_path = self.project_root / ".agent" / "repo-map.json"

    def map(self) -> RepoMap:
        old_cache = self._read_cache()
        modules: list[RepoModule] = []
        import_counts: dict[str, int] = {}

        for path in self._source_files():
            relative = path.relative_to(self.project_root).as_posix()
            blob_hash = self._blob_hash(relative)
            cached = old_cache.get(relative) if isinstance(old_cache, dict) else None
            if (
                isinstance(cached, dict)
                and cached.get("blob_hash") == blob_hash
                and isinstance(cached.get("symbols"), list)
                and isinstance(cached.get("imports"), list)
            ):
                symbols = [
                    RepoSymbol(**item)
                    for item in cached["symbols"]
                    if isinstance(item, dict)
                ]
                imports = [item for item in cached["imports"] if isinstance(item, str)]
            else:
                symbols, imports = self._parse(path)
            modules.append(
                RepoModule(
                    path=relative,
                    blob_hash=blob_hash,
                    symbols=symbols,
                    imports=imports,
                    entry_point=self._is_entry_point(relative, path),
                )
            )
            for imported in imports:
                import_counts[imported] = import_counts.get(imported, 0) + 1

        modules.sort(key=lambda item: item.path)
        reading_order = self._reading_order(modules)
        result = RepoMap(
            repository=self.project_root.name or str(self.project_root),
            modules=modules,
            import_counts=dict(sorted(import_counts.items(), key=lambda item: (-item[1], item[0]))),
            reading_order=reading_order,
        )
        self._write_cache(modules)
        return result

    def _source_files(self) -> list[Path]:
        found: list[Path] = []
        for path in self.project_root.rglob("*"):
            if not path.is_file() or path.is_symlink():
                continue
            if path.suffix.lower() not in EXTENSIONS:
                continue
            if any(part in IGNORED for part in path.relative_to(self.project_root).parts):
                continue
            found.append(path)
            if len(found) >= 2_000:
                break
        return found

    def _blob_hash(self, relative: str) -> str:
        try:
            result = subprocess.run(
                ["git", "rev-parse", f"HEAD:{relative}"],
                cwd=self.project_root,
                check=True,
                capture_output=True,
                text=True,
                timeout=5,
            )
            return result.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            try:
                return __import__("hashlib").sha1(
                    (self.project_root / relative).read_bytes()
                ).hexdigest()
            except OSError:
                return "unknown"

    def _parse(self, path: Path) -> tuple[list[RepoSymbol], list[str]]:
        return parse_symbols(path)

    @staticmethod
    def _is_entry_point(relative: str, path: Path) -> bool:
        name = path.name.casefold()
        return (
            name in {"main.py", "app.py", "__main__.py", "index.js", "index.ts", "index.tsx"}
            or re.match(r"^(?:src/)?(?:main|app)\.[^.]+$", relative.casefold()) is not None
        )

    def _reading_order(self, modules: list[RepoModule]) -> list[str]:
        entries = [item.path for item in modules if item.entry_point]
        if not entries:
            root = [
                item.path
                for item in modules
                if "/" not in item.path
            ]
            entries = root[:3]
        remaining = [item.path for item in modules if item.path not in entries]
        return (entries + sorted(remaining))[:50]

    def _read_cache(self) -> dict[str, object]:
        try:
            data = json.loads(self.cache_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                modules = data.get("modules")
                if isinstance(modules, dict):
                    return modules
        except (OSError, json.JSONDecodeError):
            pass
        return {}

    def _write_cache(self, modules: list[RepoModule]) -> None:
        try:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {"modules": {item.path: asdict(item) for item in modules}}
            temporary = self.cache_path.with_suffix(".tmp")
            temporary.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
            temporary.replace(self.cache_path)
        except OSError:
            pass
