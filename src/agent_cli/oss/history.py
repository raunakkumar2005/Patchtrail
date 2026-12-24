import subprocess
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Iterable


@dataclass(frozen=True)
class FileHistory:
    path: str
    commits: int
    insertions: int
    deletions: int
    churn: int
    score: float


@dataclass(frozen=True)
class DirectoryOwnership:
    directory: str
    authors: dict[str, int]


@dataclass(frozen=True)
class CoupledFilePair:
    left: str
    right: str
    commits: int


@dataclass(frozen=True)
class HistoryReport:
    repository: str
    commits_sampled: int
    hotspots: list[FileHistory]
    ownership: list[DirectoryOwnership]
    typical_commit_size: dict[str, float]
    coupled_files: list[CoupledFilePair]
    warnings: list[str]

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


class HistoryMiner:
    def __init__(self, project_root: Path, sample_size: int = 200) -> None:
        self.project_root = project_root.resolve()
        self.sample_size = max(1, sample_size)

    def analyze(self) -> HistoryReport:
        commits = self._git(
            [
                "git", "log", f"-n{self.sample_size}", "--format=COMMIT\t%H\t%an",
                "--name-only",
            ]
        )
        commit_files: dict[str, list[str]] = {}
        commit_authors: dict[str, str] = {}
        current: str | None = None
        for line in commits.splitlines():
            if line.startswith("COMMIT\t"):
                parts = line.split("\t", 2)
                current = parts[1]
                commit_files.setdefault(current, [])
                if len(parts) == 3:
                    commit_authors[current] = parts[2]
            elif current and line.strip():
                commit_files[current].append(line.strip())

        numstat = self._git(
            ["git", "log", f"-n{self.sample_size}", "--numstat", "--format=COMMIT\t%H"]
        )
        insertions: Counter[str] = Counter()
        deletions: Counter[str] = Counter()
        commit_sizes: list[int] = []
        commit_line_sizes: dict[str, int] = defaultdict(int)
        current_commit: str | None = None
        for line in numstat.splitlines():
            if line.startswith("COMMIT\t"):
                current_commit = line.split("\t", 1)[1]
                continue
            if "\t" not in line:
                continue
            added, removed, *rest = line.split("\t")
            if rest:
                path = rest[-1]
                if added.isdigit():
                    insertions[path] += int(added)
                    if current_commit:
                        commit_line_sizes[current_commit] += int(added)
                if removed.isdigit():
                    deletions[path] += int(removed)
                    if current_commit:
                        commit_line_sizes[current_commit] += int(removed)
        file_counts = Counter(
            path
            for files in commit_files.values()
            for path in set(files)
        )

        hotspots = [
            self._file_history(path, file_counts[path], insertions[path], deletions[path])
            for path in file_counts
        ]
        hotspots.sort(key=lambda item: (-item.score, item.path))

        coupled = self._coupled_pairs(commit_files.values())
        ownership = self._ownership(commit_files, commit_authors)
        sizes = [len(files) for files in commit_files.values()]
        typical = self._median(sizes)
        line_median = self._median(list(commit_line_sizes.values()))
        warnings = []
        if hotspots and hotspots[0].churn >= 500:
            warnings.append(
                f"{hotspots[0].path} has unusually high churn ({hotspots[0].churn} changed lines)."
            )
        if not commit_files:
            warnings.append("No readable git history was found.")

        return HistoryReport(
            repository=self.project_root.name or str(self.project_root),
            commits_sampled=len(commit_files),
            hotspots=hotspots[:20],
            ownership=ownership[:15],
            typical_commit_size={
                "median_files": typical,
                "median_changed_lines": line_median,
            },
            coupled_files=coupled,
            warnings=warnings,
        )

    def _git(self, command: list[str]) -> str:
        try:
            result = subprocess.run(
                command,
                cwd=self.project_root,
                check=True,
                capture_output=True,
                text=True, encoding="utf-8", errors="replace",
                timeout=20,
            )
            return result.stdout
        except (OSError, subprocess.SubprocessError):
            return ""

    @staticmethod
    def _file_history(
        path: str, commits: int, insertions: int, deletions: int
    ) -> FileHistory:
        churn = insertions + deletions
        score = commits * 2.0 + churn / 100.0
        return FileHistory(
            path=path,
            commits=commits,
            insertions=insertions,
            deletions=deletions,
            churn=churn,
            score=round(score, 2),
        )

    @staticmethod
    def _coupled_pairs(commit_groups: Iterable[list[str]]) -> list[CoupledFilePair]:
        counts: Counter[tuple[str, str]] = Counter()
        for files in commit_groups:
            unique = sorted(set(files))
            for index, left in enumerate(unique):
                for right in unique[index + 1:index + 11]:
                    counts[(left, right)] += 1
        return [
            CoupledFilePair(left, right, commits)
            for (left, right), commits in sorted(
                counts.items(),
                key=lambda item: (-item[1], item[0]),
            )[:20]
        ]

    def _ownership(
        self,
        commit_files: dict[str, list[str]],
        commit_authors: dict[str, str],
    ) -> list[DirectoryOwnership]:
        directory_authors: dict[str, Counter[str]] = defaultdict(Counter)
        for commit, files in commit_files.items():
            author = commit_authors.get(commit, "unknown")
            directories = {
                path.rsplit("/", 1)[0] if "/" in path else "."
                for path in files
            }
            for directory in directories:
                directory_authors[directory][author] += 1
        return [
            DirectoryOwnership(directory, dict(authors.most_common()))
            for directory, authors in sorted(directory_authors.items())
        ]

    @staticmethod
    def _median(values: list[int]) -> float:
        if not values:
            return 0.0
        ordered = sorted(values)
        middle = len(ordered) // 2
        if len(ordered) % 2:
            return float(ordered[middle])
        return (ordered[middle - 1] + ordered[middle]) / 2.0
