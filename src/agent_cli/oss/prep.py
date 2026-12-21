import difflib
import json
import re
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path

from agent_cli.oss.contribution import ContributionAnalyzer
from agent_cli.oss.repo_map import RepositoryMapper


@dataclass(frozen=True)
class RelevantFile:
    path: str
    reason: str
    matches: list[str]


@dataclass(frozen=True)
class PlanDraft:
    issue: str
    branch: str
    relevant_files: list[RelevantFile]
    approach: list[str]
    reproduction: list[str]
    test_strategy: list[str]
    checklist: list[str]

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True)
class CommandRun:
    category: str
    command: str
    exit_code: int
    output: str


@dataclass(frozen=True)
class PRPreparation:
    branch: str
    commit_message: str
    pr_template: str
    pr_draft: str
    commands: list[CommandRun]
    checklist: list[str]

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


class OSSPreparation:
    def __init__(self, project_root: Path) -> None:
        self.project_root = project_root.resolve()

    def plan(self, issue: str) -> PlanDraft:
        issue = issue.strip()
        if not issue:
            raise ValueError("Issue text or number is required.")
        branch = self._branch_name(issue)
        switched = self._create_branch(branch)
        if switched is not None:
            raise RuntimeError(switched)

        mapper = RepositoryMapper(self.project_root)
        repo_map = mapper.map()
        keywords = self._keywords(issue)
        relevant: list[RelevantFile] = []
        for module in repo_map.modules:
            path = self.project_root / module.path
            matches: list[str] = []
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeError):
                continue
            lower = text.casefold()
            for keyword in keywords:
                if keyword in lower:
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
            if matches:
                relevant.append(
                    RelevantFile(
                        path=module.path,
                        reason="Keyword match between the issue and source text",
                        matches=matches[:5],
                    )
                )
        relevant.sort(key=lambda item: (-len(item.matches), item.path))
        relevant = relevant[:20]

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
        )

    def pr_prep(self) -> PRPreparation:
        analyzer = ContributionAnalyzer(self.project_root)
        checklist = analyzer.analyze()
        branch = self._git_output(["git", "branch", "--show-current"]) or "detached-head"

        command_runs: list[CommandRun] = []
        selected_commands = list(checklist.ci_commands)[:12]
        for item in selected_commands:
            result = self._run_command(item.command)
            command_runs.append(
                CommandRun(
                    category=item.category,
                    command=item.command,
                    exit_code=result[0],
                    output=result[1],
                )
            )

        commit_message = self._commit_message(checklist.commit_style.examples)
        template = self._pull_request_template()
        pr_draft = self._fill_pr_template(template)
        final_checklist = [
            "Diff contains only the intended changes.",
            "Contribution and AI policy guidance was reviewed.",
            "Tests, lint, and format commands were run or explicitly marked unavailable.",
            "Commit message follows the detected project style.",
            "No push, fork, PR creation, or comment was performed.",
        ]
        return PRPreparation(
            branch=branch,
            commit_message=commit_message,
            pr_template=template,
            pr_draft=pr_draft,
            commands=command_runs,
            checklist=final_checklist,
        )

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
                text=True,
                timeout=10,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return f"Could not create local branch {branch}: {exc}"
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            return (
                f"Could not create local branch {branch}: "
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
                text=True,
                timeout=5,
            )
            return result.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return ""

    @staticmethod
    def _branch_name(issue: str) -> str:
        number = re.search(r"#(\d+)", issue)
        slug = re.sub(r"[^a-z0-9]+", "-", issue.casefold()).strip("-")
        slug = slug[:48].strip("-")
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
        if bash is None:
            return 127, "Bash executable is unavailable."
        try:
            result = subprocess.run(
                [bash, "-lc", command],
                cwd=self.project_root,
                check=False,
                capture_output=True,
                text=True,
                timeout=300,
            )
            output = "\n".join(
                part
                for part in (
                    f"stdout:\n{result.stdout}" if result.stdout else "",
                    f"stderr:\n{result.stderr}" if result.stderr else "",
                )
                if part
            )
            return result.returncode, output or "(no output)"
        except subprocess.TimeoutExpired as exc:
            stdout = exc.stdout or ""
            stderr = exc.stderr or ""
            return 124, (
                f"timed out after 300 seconds\n"
                f"stdout:\n{stdout}\n"
                f"stderr:\n{stderr}"
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return 127, f"Could not run command: {exc}"

    @staticmethod
    def _find_bash() -> str | None:
        import shutil

        for name in ("bash", "C:/Git/bin/bash.exe"):
            found = shutil.which(name)
            if found:
                return found
        return None

    def _commit_message(self, examples: list[str]) -> str:
        for subject in examples:
            prefix = re.match(
                r"^(feat|fix|docs|style|refactor|test|chore|build|ci|perf)(?:\([^)]+\))?",
                subject,
                re.IGNORECASE,
            )
            if prefix:
                kind = prefix.group(1).casefold()
                return f"{kind}: update implementation"
        return "Update implementation"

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

    def _fill_pr_template(self, template: str) -> str:
        draft = template
        replacements = {
            "## Summary": "## Summary\n\nPrepare a concise summary for human review.",
            "## Testing": "## Testing\n\nList the commands run by OSSPRPrep.",
            "## Checklist": "## Checklist\n\n- [ ] Reviewed contribution guidance\n- [ ] Added or updated tests",
        }
        for heading, replacement in replacements.items():
            if heading in draft:
                draft = draft.replace(heading, replacement, 1)
        return draft
