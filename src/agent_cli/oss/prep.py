import math
import os
import re
import shutil
import subprocess
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path

from agent_cli.oss.contribution import CICommand, ContributionAnalyzer
from agent_cli.oss.github import github_repository, parse_issue_reference
from agent_cli.oss.issues import IssueFinder
from agent_cli.oss.repo_map import RepositoryMapper
from agent_cli.process import run_process


MAX_PLAN_CANDIDATES = 10
MAX_PREP_COMMANDS = 12
MAX_COMMAND_OUTPUT_CHARS = 20_000
MAX_ISSUE_BODY_CHARS = 8_000
COMMAND_TIMEOUT_SECONDS = 300
_CHECK_ONLY = re.compile(
    r"--check(?:-only)?(?![\w-])|--diff(?![\w-])|--list-different|--dry-run"
)
_REWRITES_BY_DEFAULT = re.compile(
    r"^(?:black|isort|ruff\s+format|cargo\s+fmt|pre-commit\s+run)\b"
)
_REWRITES_WITH_FLAG = re.compile(
    r"\s(?:--fix|--write|--in-place)(?![\w-])|^(?:gofmt|prettier)\b.*\s-w\b"
    r"|^(?:yapf|autopep8)\b.*\s-\w*i"
)
_CONVENTIONAL_PREFIX = re.compile(
    r"^(?:feat|fix|docs|style|refactor|test|chore|build|ci|perf)(?:\([^)]+\))?!?:",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class RelevantFile:
    path: str
    reason: str
    matches: list[str]
    score: float = 0.0
    summary: str = ""


@dataclass(frozen=True)
class PlanDraft:
    issue: str
    branch: str
    relevant_files: list[RelevantFile]
    approach: list[str]
    reproduction: list[str]
    test_strategy: list[str]
    checklist: list[str]
    test_first_summary: str = "No likely tests found; inspect candidate files and confirm expected behavior."
    requested_contents: dict[str, str] | None = None
    retrieval_budget_tokens: int = 4000
    ask_for_more: bool = True

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True)
class CommandRun:
    category: str
    command: str
    status: str  # "passed", "failed", or "skipped"
    exit_code: int | None = None
    output: str = ""
    note: str = ""


@dataclass(frozen=True)
class ChangedFile:
    path: str
    added: int | None
    removed: int | None


@dataclass(frozen=True)
class PRPreparation:
    branch: str
    commit_message: str
    pr_template: str
    pr_draft: str
    commands: list[CommandRun]
    checklist: list[str]
    changed_files: list[ChangedFile]

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


class OSSPreparation:
    def __init__(
        self,
        project_root: Path,
        *,
        can_read: Callable[[Path], bool] | None = None,
        command_problem: Callable[[str], str | None] | None = None,
        is_cancelled: Callable[[], bool] | None = None,
    ) -> None:
        self.project_root = project_root.resolve()
        self.can_read = can_read or (lambda _path: True)
        self.command_problem = command_problem or (lambda _command: None)
        self.is_cancelled = is_cancelled or (lambda: False)

    def plan(self, issue: str, requested_files: list[str] | None = None) -> PlanDraft:
        issue = issue.strip()
        if not issue:
            raise ValueError("Issue text or number is required.")
        issue = self._resolve_issue(issue)
        branch = self._branch_name(issue)
        switched = self._create_branch(branch)
        if switched is not None:
            raise RuntimeError(switched)

        mapper = RepositoryMapper(self.project_root)
        repo_map = mapper.map()
        keywords = self._keywords(issue)
        relevant: list[RelevantFile] = []
        matched_keywords: dict[str, set[str]] = {}
        document_frequency: Counter[str] = Counter()
        for module in repo_map.modules:
            path = self.project_root / module.path
            matches: list[str] = []
            if not self.can_read(path):
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeError):
                continue
            lower = text.casefold()
            symbol_text = " ".join(symbol.name for symbol in module.symbols)
            searchable = f"{module.path} {symbol_text} {lower}".casefold()
            found_keywords = [word for word in keywords if word in searchable]
            matched_keywords[module.path] = set(found_keywords)
            document_frequency.update(found_keywords)
            for keyword in found_keywords:
                line = next(
                    (
                        line.strip()[:160]
                        for line in text.splitlines()
                        if keyword in line.casefold()
                    ),
                    "",
                )
                if line and line not in matches:
                    matches.append(line)
            symbol_text = " ".join(symbol.name for symbol in module.symbols)
            score = 0.0
            for keyword in found_keywords:
                idf = math.log((len(repo_map.modules) + 1) / (document_frequency[keyword] + 1)) + 1.0
                score += idf * (
                    2.0 if keyword in module.path.casefold()
                    else 1.7 if keyword in symbol_text.casefold()
                    else 1.0
                )
            if found_keywords:
                relevant.append(RelevantFile(module.path, "Issue terms weighted by repository rarity", matches[:3],
                    score,
                    ("Symbols: " + ", ".join(s.name for s in module.symbols[:8]))
                    if module.symbols else "Source file"))

        modules_by_path = {module.path: module for module in repo_map.modules}
        reranked: list[RelevantFile] = []
        for item in relevant:
            module = modules_by_path[item.path]
            score = 0.0
            for keyword in matched_keywords.get(item.path, set()):
                idf = math.log(
                    (len(repo_map.modules) + 1)
                    / (document_frequency[keyword] + 1)
                ) + 1.0
                score += idf * (
                    2.0 if keyword in item.path.casefold()
                    else 1.7 if keyword in " ".join(
                        symbol.name for symbol in module.symbols
                    ).casefold()
                    else 1.0
                )
            reranked.append(
                RelevantFile(item.path, item.reason, item.matches, score, item.summary)
            )
        relevant = reranked

        def normalized_stem(path: str) -> str:
            stem = Path(path).stem.casefold()
            for prefix in ("test_", "test-", "test"):
                if stem.startswith(prefix):
                    stem = stem[len(prefix):]
                    break
            return stem

        def is_test_path(path: str) -> bool:
            normalized = path.replace("\\", "/").casefold()
            name = Path(normalized).name
            return "/tests/" in f"/{normalized}/" or name.startswith("test_") or name.startswith("test-")

        direct_evidence_paths = {item.path for item in relevant}
        direct_source_paths = {
            item.path for item in relevant if not is_test_path(item.path)
        }

        # Tests are indexed separately because the source map intentionally omits them.
        tests: dict[str, str] = {}
        for path in self.project_root.rglob("*"):
            if not path.is_file() or path.is_symlink() or any(
                part in {".git", ".agent", ".venv", "node_modules", "vendor", "dist", "build"}
                for part in path.relative_to(self.project_root).parts
            ):
                continue
            rel = path.relative_to(self.project_root).as_posix()
            if not is_test_path(rel) or not self.can_read(path):
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeError):
                continue
            tests[rel] = text
            test_stem = normalized_stem(rel)
            generic_stems = {"", "__init__", "conftest", "main", "test", "tests"}
            linked = [
                source for source in direct_source_paths
                if normalized_stem(source) not in generic_stems
                and normalized_stem(source) == test_stem
            ]
            linked += [
                source for source in direct_source_paths
                if Path(source).stem.casefold() not in generic_stems
                and ("/" + source.replace("\\", "/") in text
                     or source.replace("/", ".").replace(".py", "") in text)
            ]
            linked = list(dict.fromkeys(linked))
            issue_hits = sum(1 for word in keywords if word in text.casefold())
            if linked or issue_hits:
                relevant.append(RelevantFile(rel, "Likely regression test for " + ", ".join(dict.fromkeys(linked[:3])) if linked else "Issue terms appear in test", [],
                    4.0 * len(set(linked)) + 1.25 * issue_hits, "Test file; inspect before implementation."))

        # Add co-change and import-neighbor evidence from Git history and the repo map.
        try:
            raw = subprocess.run(["git", "log", "-n200", "--format=COMMIT", "--name-only"], cwd=self.project_root,
                check=True, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10).stdout
        except (OSError, subprocess.SubprocessError):
            raw = ""
        groups: list[list[str]] = []
        for block in raw.split("COMMIT"):
            paths = [line.strip() for line in block.splitlines() if line.strip()]
            if paths: groups.append(paths)
        direct = direct_evidence_paths
        coupled: Counter[str] = Counter()
        for group in groups:
            if direct.intersection(group): coupled.update(set(group) - direct)
        module_paths = {item.path for item in repo_map.modules}
        for item in repo_map.modules:
            neighbors = [other for other in module_paths if other != item.path and
                         any(Path(other).stem.casefold() in imp.casefold() for imp in item.imports)]
            if set(neighbors) & direct and item.path not in direct:
                relevant.append(RelevantFile(item.path, "Import neighbor of a direct match", [], 2.0, "Imported by a directly relevant module."))
        present = {item.path for item in relevant}
        for path, count in coupled.most_common(30):
            if path in present or not (self.project_root / path).is_file(): continue
            relevant.append(RelevantFile(path, "Often changes with directly relevant files", [], min(5.0, 2.0 * count), "Co-change history candidate."))
        # Recent changes are a small tie-break signal.
        try:
            recent = subprocess.run(["git", "log", "-n30", "--format=", "--name-only"], cwd=self.project_root,
                check=True, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10).stdout.splitlines()
        except (OSError, subprocess.SubprocessError): recent = []
        recent_counts = Counter(line.strip() for line in recent if line.strip())
        relevant = [RelevantFile(x.path, x.reason, x.matches, x.score + min(0.5, recent_counts[x.path] / 20), x.summary) for x in relevant]
        unique: dict[str, RelevantFile] = {}
        for item in relevant:
            if item.path not in unique or item.score > unique[item.path].score:
                unique[item.path] = item
        relevant = list(unique.values())
        relevant.sort(key=lambda item: (-item.score, item.path))
        relevant = relevant[:MAX_PLAN_CANDIDATES]

        requested_contents: dict[str, str] = {}
        remaining_chars = 16000  # approx. 4k tokens, fixed per retrieval step
        requested_order = sorted(
            dict.fromkeys(requested_files or []),
            key=lambda value: (0 if is_test_path(value) else 1, value),
        )
        for requested in requested_order:
            path = Path(requested)
            if path.is_absolute() or ".." in path.parts: continue
            full = (self.project_root / path).resolve()
            if self.project_root not in full.parents or not full.is_file(): continue
            if not self.can_read(full):
                requested_contents[path.as_posix()] = "[withheld by a permission rule]"
                continue
            try: content = full.read_text(encoding="utf-8")
            except (OSError, UnicodeError): continue
            take = min(len(content), remaining_chars)
            if take <= 0: break
            requested_contents[path.as_posix()] = content[:take]
            remaining_chars -= take

        approach = [
            "Read and reproduce the issue before changing code.",
            "Update the smallest set of relevant files and preserve public behavior.",
            "Add or update a focused regression test before finalizing.",
        ]
        reproduction = [
            "Capture the reported input and actual/expected behavior.",
            "Run the focused test or command that reproduces the issue.",
        ]
        test_strategy = [
            "Run the project CI test command.",
            "Run formatting and lint commands from the contribution checklist.",
            "Review the final diff against the issue and CONTRIBUTING guidance.",
        ]
        checklist = [
            "Understand the issue and add a focused regression test.",
            "Make the smallest implementation change.",
            "Run tests and linters.",
            "Fill the PR template.",
            "Review the diff and disclose AI-assisted changes if required.",
        ]
        return PlanDraft(
            issue=issue,
            branch=branch,
            relevant_files=relevant,
            approach=approach,
            reproduction=reproduction,
            test_strategy=test_strategy,
            checklist=checklist,
            test_first_summary=(
                "Likely tests: " + ", ".join([item.path for item in relevant if item.path in tests][:5]) +
                ". Read these first to establish intended behavior."
                if any(item.path in tests for item in relevant)
                else "No likely tests found; inspect candidate files and confirm expected behavior."
            ),
            requested_contents=requested_contents,
        )

    def _resolve_issue(self, issue: str) -> str:
        """Replace an issue number or link with the issue's title and text."""
        reference = parse_issue_reference(issue)
        if reference is None:
            return issue
        repository = (
            (reference.owner, reference.repository)
            if reference.owner and reference.repository
            else github_repository(self.project_root)
        )
        advice = "Paste the issue title and description instead."
        if repository is None:
            raise RuntimeError(
                f"Cannot look up issue #{reference.number}: no GitHub `upstream` or "
                f"`origin` remote was found. Use owner/repo#{reference.number}. {advice}"
            )
        try:
            title, body = IssueFinder(self.project_root).fetch_issue(
                *repository, reference.number
            )
        except RuntimeError as exc:
            raise RuntimeError(
                f"Cannot fetch {'/'.join(repository)}#{reference.number}: {exc} {advice}"
            ) from exc
        return (
            f"Issue #{reference.number}: {title}\n{body[:MAX_ISSUE_BODY_CHARS]}"
        ).strip()

    def _planned_commands(self) -> list[tuple[CICommand, str | None]]:
        """CI commands in run order, each with the reason to skip it, if any."""
        unique: dict[str, CICommand] = {}
        for item in ContributionAnalyzer(self.project_root).analyze().ci_commands:
            unique.setdefault(item.command, item)
        planned: list[tuple[CICommand, str | None]] = []
        runnable = 0
        for item in unique.values():
            reason = self._skip_reason(item.command)
            if reason is None:
                runnable += 1
                if runnable > MAX_PREP_COMMANDS:
                    reason = f"only the first {MAX_PREP_COMMANDS} commands are run"
            planned.append((item, reason))
        return planned

    def _skip_reason(self, command: str) -> str | None:
        if "${{" in command:
            return "uses GitHub Actions values that exist only in CI"
        for fragment in re.split(r"&&|\|\||[;|]", command):
            text = ContributionAnalyzer._strip_command_wrappers(fragment.strip())
            rewrites = _REWRITES_WITH_FLAG.search(text) or (
                _REWRITES_BY_DEFAULT.match(text) and not _CHECK_ONLY.search(text)
            )
            if rewrites:
                return "may rewrite files; run it yourself"
        return self.command_problem(command)

    def describe_commands(self) -> str:
        """List exactly what pr_prep will run, for the permission prompt."""
        planned = self._planned_commands()
        run = [item for item, reason in planned if reason is None]
        skipped = [(item, reason) for item, reason in planned if reason is not None]
        lines = ["Will run:"] if run else ["No commands will be run."]
        lines += [f"  {item.command}  ({item.path})" for item in run]
        if skipped:
            lines.append("Will skip:")
            lines += [f"  {item.command}  ({reason})" for item, reason in skipped]
        return "\n".join(lines)

    def pr_prep(self) -> PRPreparation:
        checklist = ContributionAnalyzer(self.project_root).analyze()
        branch = self._git_output(["git", "branch", "--show-current"]) or "detached-head"
        before = self._working_tree_state()
        command_runs: list[CommandRun] = []
        for item, reason in self._planned_commands():
            if reason is None and self.is_cancelled():
                reason = "interrupted by the user"
            if reason is not None:
                command_runs.append(
                    CommandRun(item.category, item.command, "skipped", note=reason)
                )
                continue
            exit_code, output = self._run_command(item.command)
            command_runs.append(
                CommandRun(
                    category=item.category,
                    command=item.command,
                    status="passed" if exit_code == 0 else "failed",
                    exit_code=exit_code,
                    output=output,
                )
            )
        tree_changed = self._working_tree_state() != before

        changes = self._changed_files()
        counts = Counter(run.status for run in command_runs)
        final_checklist = [
            f"Commands: {counts['passed']} passed, {counts['failed']} failed, "
            f"{counts['skipped']} skipped.",
            "Confirm the diff contains only the intended changes.",
            "Replace the TODO in the PR draft with why the change is needed.",
            "Edit the draft commit message to describe the change.",
            "No push, fork, PR creation, or comment was performed.",
        ]
        if checklist.ai_policy.warning:
            final_checklist.insert(1, f"Review the AI policy: {checklist.ai_policy.summary}")
        if tree_changed:
            final_checklist.insert(
                1, "Warning: running the commands changed files; check `git status`."
            )
        if not changes:
            final_checklist.insert(1, "Warning: no changes were found on this branch.")
        template = self._pull_request_template()
        return PRPreparation(
            branch=branch,
            commit_message=self._commit_message(
                checklist.commit_style.examples, branch, changes
            ),
            pr_template=template,
            pr_draft=self._fill_pr_template(template, branch, changes, command_runs),
            commands=command_runs,
            checklist=final_checklist,
            changed_files=changes,
        )

    def _working_tree_state(self) -> tuple[str, str]:
        return (
            self._git_output(["git", "status", "--porcelain"]),
            self._git_output(["git", "diff", "HEAD"]),
        )

    def _changed_files(self) -> list[ChangedFile]:
        """Files changed since the branch left the default branch."""
        base = self._merge_base() or "HEAD"
        changes: list[ChangedFile] = []
        for line in self._git_output(
            ["git", "diff", "--numstat", "--no-renames", base]
        ).splitlines():
            added, removed, path = line.split("\t", 2)
            changes.append(
                ChangedFile(
                    path,
                    int(added) if added.isdigit() else None,
                    int(removed) if removed.isdigit() else None,
                )
            )
        untracked = self._git_output(
            ["git", "ls-files", "--others", "--exclude-standard"]
        )
        changes += [ChangedFile(path, None, None) for path in untracked.splitlines()]
        return changes

    def _merge_base(self) -> str:
        default = self._git_output(
            ["git", "symbolic-ref", "--short", "refs/remotes/origin/HEAD"]
        )
        for candidate in (default, "origin/main", "origin/master", "main", "master"):
            if candidate and (
                base := self._git_output(["git", "merge-base", "HEAD", candidate])
            ):
                return base
        return ""

    def _create_branch(self, branch: str) -> str | None:
        current = self._git_output(["git", "branch", "--show-current"])
        if current == branch:
            return None
        try:
            result = subprocess.run(
                ["git", "switch", "-c", branch],
                cwd=self.project_root,
                check=False,
                capture_output=True,
                text=True, encoding="utf-8", errors="replace",
                timeout=10,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return f"Could not create local branch {branch}: {exc}"
        if result.returncode != 0 and self._git_output(
            ["git", "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"]
        ):
            # The issue was planned before: return to its branch.
            result = subprocess.run(
                ["git", "switch", branch],
                cwd=self.project_root,
                check=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
            )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            return (
                f"Could not create or switch to local branch {branch}: "
                f"{detail or 'git switch failed'}"
            )
        return None

    def _git_output(self, command: list[str]) -> str:
        try:
            result = subprocess.run(
                command,
                cwd=self.project_root,
                check=True,
                capture_output=True,
                text=True, encoding="utf-8", errors="replace",
                timeout=5,
            )
            return result.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return ""

    @staticmethod
    def _branch_name(issue: str) -> str:
        number = re.search(r"#(\d+)", issue)
        title = issue.splitlines()[0]
        if number:
            title = re.sub(rf"(?:\bissue\s*)?#{number[1]}\b:?", " ", title, flags=re.I)
        slug = re.sub(r"[^a-z0-9]+", "-", title.casefold()).strip("-")
        if len(slug) > 48:
            slug = slug[:49].rpartition("-")[0] or slug[:48]
        prefix = f"issue-{number.group(1)}" if number else "oss"
        return f"{prefix}-{slug}" if slug else prefix

    @staticmethod
    def _keywords(issue: str) -> list[str]:
        words = re.findall(r"[A-Za-z][A-Za-z0-9_-]{3,}", issue)
        ignored = {
            "this",
            "that",
            "with",
            "from",
            "when",
            "where",
            "which",
            "issue",
            "problem",
            "please",
        }
        unique: list[str] = []
        for word in words:
            lower = word.casefold()
            if lower not in ignored and lower not in unique:
                unique.append(lower)
        return unique[:12]

    def _run_command(self, command: str) -> tuple[int, str]:
        bash = self._find_bash()
        if bash is not None:
            invocation = [bash, "-c", command]
        elif os.name == "nt":
            powershell = shutil.which("pwsh") or shutil.which("powershell.exe")
            if powershell is None:
                return 127, "No compatible command shell is available."
            invocation = [
                powershell,
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                command,
            ]
        else:
            return 127, "Bash executable is unavailable."
        try:
            result = run_process(
                invocation,
                cwd=self.project_root,
                timeout=COMMAND_TIMEOUT_SECONDS,
                is_cancelled=self.is_cancelled,
            )
        except OSError as exc:
            return 127, f"Could not run command: {exc}"
        output = "\n".join(
            f"{name}:\n{text}"
            for name, text in (("stdout", result.stdout), ("stderr", result.stderr))
            if text
        )
        if len(output) > MAX_COMMAND_OUTPUT_CHARS:
            output = "[earlier output omitted]\n" + output[-MAX_COMMAND_OUTPUT_CHARS:]
        if result.stopped == "timeout":
            return 124, f"timed out after {COMMAND_TIMEOUT_SECONDS} seconds\n{output}"
        if result.stopped is not None:
            return 130, f"stopped ({result.stopped})\n{output}"
        return result.returncode, output or "(no output)"

    @staticmethod
    def _find_bash() -> str | None:
        candidates = [shutil.which("bash"), "C:/Git/bin/bash.exe"]
        git = shutil.which("git")
        if git:
            git_command_dir = Path(git).resolve().parent
            candidates.append(str(git_command_dir.parent / "bin" / "bash.exe"))
        program_files = os.environ.get("ProgramFiles")
        if program_files:
            candidates.append(str(Path(program_files) / "Git" / "bin" / "bash.exe"))
        system32 = (Path(os.environ.get("SystemRoot", "C:/Windows")) / "System32").resolve()
        for candidate in candidates:
            if not candidate or not Path(candidate).is_file():
                continue
            resolved = Path(candidate).resolve()
            if os.name == "nt" and resolved.parent == system32:
                # Windows system32 bash.exe launches WSL, which may use a
                # different Python environment than the current project.
                continue
            return str(resolved)
        return None

    @staticmethod
    def _commit_message(
        examples: list[str], branch: str, changes: list[ChangedFile]
    ) -> str:
        """Draft a subject from the issue branch, or else the changed files."""
        paths = [item.path for item in changes]
        planned = re.match(r"^(?:issue-\d+|oss)-(.+)$", branch)
        if planned and not planned[1].isdigit():
            subject = planned[1].replace("-", " ")
        elif len(paths) == 1:
            subject = f"update {paths[0]}"
        elif paths:
            folder = os.path.commonpath(paths).replace("\\", "/")
            subject = f"update {len(paths)} files" + (f" in {folder}" if folder else "")
        else:
            subject = "describe your change"
        conventional = sum(bool(_CONVENTIONAL_PREFIX.match(item)) for item in examples)
        if not conventional or conventional * 2 < len(examples):
            return subject[0].upper() + subject[1:]

        def only(matches: Callable[[str], object]) -> bool:
            return bool(paths) and all(matches(path) for path in paths)

        kind = "fix"
        if only(lambda path: re.search(r"(?:^|/)tests?/|(?:^|/)test_", path)):
            kind = "test"
        elif only(lambda path: re.search(r"^docs/|\.(?:md|rst)$", path)):
            kind = "docs"
        elif only(lambda path: path.startswith(".github/")):
            kind = "ci"
        return f"{kind}: {subject}"

    def _pull_request_template(self) -> str:
        candidates = [
            self.project_root / ".github" / "PULL_REQUEST_TEMPLATE.md",
            self.project_root / ".github" / "pull_request_template.md",
        ]
        for candidate in candidates:
            if candidate.is_file():
                try:
                    return candidate.read_text(encoding="utf-8")
                except (OSError, UnicodeError):
                    continue
        for directory in (
            self.project_root / ".github" / "PULL_REQUEST_TEMPLATE",
            self.project_root / ".github" / "pull_request_template",
        ):
            if directory.is_dir():
                for candidate in sorted(directory.glob("*")):
                    if candidate.is_file():
                        try:
                            return candidate.read_text(encoding="utf-8")
                        except (OSError, UnicodeError):
                            continue
        return "## Summary\n\n## Testing\n\n## Checklist\n\n"

    @staticmethod
    def _fill_pr_template(
        template: str,
        branch: str,
        changes: list[ChangedFile],
        commands: list[CommandRun],
    ) -> str:
        """Add facts under the template's headings; checkboxes stay for the author."""
        summary = ["TODO: explain what changed and why.", ""]
        if issue := re.match(r"^issue-(\d+)", branch):
            summary += [f"Related issue: #{issue[1]}", ""]
        summary.append("Changed files:" if changes else "No changed files were found.")
        for item in changes[:30]:
            detail = (
                "new or binary"
                if item.added is None
                else f"+{item.added} -{item.removed}"
            )
            summary.append(f"- `{item.path}` ({detail})")
        if len(changes) > 30:
            summary.append(f"- and {len(changes) - 30} more")

        testing = [
            f"- `{run.command}`: "
            + {
                "passed": "passed",
                "failed": f"failed (exit code {run.exit_code})",
            }.get(run.status, f"not run ({run.note})")
            for run in commands
        ] or ["No CI commands were found to run."]

        sections = [
            ("Summary", re.compile(r"summary|description|what|changes|overview", re.I), summary),
            ("Testing", re.compile(r"\btest|verif", re.I), testing),
        ]
        lines: list[str] = []
        for line in template.splitlines():
            lines.append(line)
            heading = re.match(r"^#{1,6}\s+(.+)", line)
            if heading is None:
                continue
            for section in sections:
                if section[1].search(heading[1]):
                    lines += ["", *section[2]]
                    sections.remove(section)
                    break
        for title, _pattern, body in sections:
            lines += ["", f"## {title}", "", *body]
        return "\n".join(lines).strip() + "\n"
