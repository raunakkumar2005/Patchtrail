import os
import re
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal


DocumentKind = Literal[
    "contributing",
    "code_of_conduct",
    "pull_request_template",
    "issue_template",
    "codeowners",
    "license",
    "dco_cla",
    "security",
]
DocumentStatus = Literal["found", "missing", "ambiguous"]
PolicyStatus = Literal["found", "not_found", "ambiguous"]
CommandCategory = Literal["test", "lint", "format"]

DOCUMENT_KINDS: tuple[DocumentKind, ...] = (
    "contributing",
    "code_of_conduct",
    "pull_request_template",
    "issue_template",
    "codeowners",
    "license",
    "dco_cla",
    "security",
)

OSS_ANALYZE_PARAMETERS_SCHEMA: dict[str, object] = {
    "type": "object",
    "properties": {},
    "required": [],
}

CONTRIBUTION_CHECKLIST_SCHEMA: dict[str, object] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "ContributionChecklist",
    "type": "object",
    "additionalProperties": False,
    "required": [
        "schema_version",
        "repository",
        "documents",
        "ci_commands",
        "commit_style",
        "ai_policy",
        "summary",
    ],
    "properties": {
        "schema_version": {"const": 1},
        "repository": {"type": "string"},
        "documents": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["kind", "status", "paths", "evidence"],
                "properties": {
                    "kind": {"enum": list(DOCUMENT_KINDS)},
                    "status": {"enum": ["found", "missing", "ambiguous"]},
                    "paths": {"type": "array", "items": {"type": "string"}},
                    "evidence": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["path", "excerpt", "line_start", "line_end"],
                            "properties": {
                                "path": {"type": "string"},
                                "excerpt": {"type": "string"},
                                "line_start": {"type": "integer", "minimum": 1},
                                "line_end": {"type": "integer", "minimum": 1},
                            },
                        },
                    },
                },
            },
        },
        "ci_commands": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["path", "category", "command"],
                "properties": {
                    "path": {"type": "string"},
                    "category": {"enum": ["test", "lint", "format"]},
                    "command": {"type": "string"},
                    "job": {"type": "string"},
                    "step": {"type": "string"},
                },
            },
        },
        "commit_style": {
            "type": "object",
            "additionalProperties": False,
            "required": ["sample_count", "examples", "observed_patterns"],
            "properties": {
                "sample_count": {"type": "integer", "minimum": 0},
                "examples": {"type": "array", "items": {"type": "string"}},
                "observed_patterns": {
                    "type": "array",
                    "items": {"type": "string"},
                },
            },
        },
        "ai_policy": {
            "type": "object",
            "additionalProperties": False,
            "required": ["status", "warning", "summary", "evidence"],
            "properties": {
                "status": {"enum": ["found", "not_found", "ambiguous"]},
                "warning": {"type": "boolean"},
                "summary": {"type": "string"},
                "evidence": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["path", "excerpt", "line_start", "line_end"],
                        "properties": {
                            "path": {"type": "string"},
                            "excerpt": {"type": "string"},
                            "line_start": {"type": "integer", "minimum": 1},
                            "line_end": {"type": "integer", "minimum": 1},
                        },
                    },
                },
            },
        },
        "summary": {"type": "string"},
    },
}

_PR_TEMPLATE_NAMES = {
    "pull_request_template",
    "pull-request-template",
    "pr_template",
    "pr-template",
}
_ISSUE_TEMPLATE_NAMES = {"issue_template", "issue-template"}
_PRUNE_DIRECTORIES = {
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "build",
    "dist",
    "node_modules",
    "vendor",
    "venv",
}
_AI_TERMS = re.compile(
    r"\b(?:ai|llm|large language model|artificial intelligence|"
    r"generative ai|copilot|chatgpt|claude|gemini|code assistant)\b",
    re.IGNORECASE,
)
_POLICY_CUES = re.compile(
    r"\b(?:must|must not|shall|should|should not|required|require|"
    r"prohibit|prohibited|not allowed|disallow|disclose|disclosure|"
    r"permitted|allowed|welcome|acceptable|verify|review)\b",
    re.IGNORECASE,
)
_DCO_CLA_CUES = re.compile(
    r"\b(?:DCO|CLA|Developer Certificate of Origin|"
    r"sign[- ]off|certificate of origin|contributor license agreement)\b",
    re.IGNORECASE,
)
_CONTRIBUTION_EVIDENCE = re.compile(
    r"\b(?:test|testing|lint|format|commit|pull request|issue|branch|"
    r"sign[- ]off|DCO|CLA)\b",
    re.IGNORECASE,
)
_TEMPLATE_EVIDENCE = re.compile(
    r"^\s*(?:#{1,6}\s+|[-*]\s+\[[ xX]\]|(?:name|about)\s*:)",
    re.IGNORECASE,
)
_COMMAND_KEYS = re.compile(r"^\s*(?:-\s*)?(run|script|command)\s*:\s*(.*?)\s*$")
_STEP_NAME = re.compile(r"^\s*-\s*name\s*:\s*(.*?)\s*$", re.IGNORECASE)
_CONVENTIONAL_COMMIT = re.compile(
    r"^(?:feat|fix|docs|style|refactor|test|chore|build|ci|perf|revert)"
    r"(?:\([^)]+\))?!?:\s+\S",
    re.IGNORECASE,
)
_ISSUE_REFERENCE = re.compile(r"(?:#\d+|(?:fixes|closes|resolves)\s+#\d+)", re.I)


@dataclass(frozen=True)
class Evidence:
    path: str
    excerpt: str
    line_start: int
    line_end: int


@dataclass(frozen=True)
class DocumentFinding:
    kind: DocumentKind
    status: DocumentStatus
    paths: list[str]
    evidence: list[Evidence]


@dataclass(frozen=True)
class CICommand:
    path: str
    category: CommandCategory
    command: str
    job: str | None = None
    step: str | None = None


@dataclass(frozen=True)
class CommitStyle:
    sample_count: int
    examples: list[str]
    observed_patterns: list[str]


@dataclass(frozen=True)
class AIPolicy:
    status: PolicyStatus
    warning: bool
    summary: str
    evidence: list[Evidence]


@dataclass(frozen=True)
class ContributionChecklist:
    schema_version: Literal[1]
    repository: str
    documents: list[DocumentFinding]
    ci_commands: list[CICommand]
    commit_style: CommitStyle
    ai_policy: AIPolicy
    summary: str

    def to_dict(self) -> dict[str, object]:
        return checklist_to_dict(self)

    @classmethod
    def from_dict(cls, data: object) -> "ContributionChecklist":
        if not isinstance(data, dict):
            raise ValueError("Contribution checklist must be a JSON object.")
        try:
            documents = [
                DocumentFinding(
                    kind=item["kind"],
                    status=item["status"],
                    paths=item["paths"],
                    evidence=[Evidence(**entry) for entry in item["evidence"]],
                )
                for item in data["documents"]
            ]
            commands = [CICommand(**item) for item in data["ci_commands"]]
            commit_style = CommitStyle(**data["commit_style"])
            ai_data = data["ai_policy"]
            ai_policy = AIPolicy(
                status=ai_data["status"],
                warning=ai_data["warning"],
                summary=ai_data["summary"],
                evidence=[Evidence(**entry) for entry in ai_data["evidence"]],
            )
            checklist = cls(
                schema_version=data["schema_version"],
                repository=data["repository"],
                documents=documents,
                ci_commands=commands,
                commit_style=commit_style,
                ai_policy=ai_policy,
                summary=data["summary"],
            )
        except (KeyError, TypeError) as exc:
            raise ValueError(f"Invalid contribution checklist: {exc}") from exc
        if checklist.schema_version != 1:
            raise ValueError(
                f"Unsupported contribution checklist version: "
                f"{checklist.schema_version}"
            )
        return checklist


class ContributionAnalyzer:
    def __init__(self, project_root: Path) -> None:
        self.project_root = project_root.resolve()
        if not self.project_root.is_dir():
            raise NotADirectoryError(
                f"Project root is not a directory: {self.project_root}"
            )

    def analyze(self) -> ContributionChecklist:
        documents = [
            self._document_finding(kind, paths)
            for kind, paths in self._document_paths().items()
        ]
        ci_commands = self._ci_commands()
        commit_style = self._commit_style()
        ai_policy = self._ai_policy(documents)
        found_documents = sum(item.status == "found" for item in documents)
        summary = (
            f"Found {found_documents} of {len(documents)} contribution document "
            f"categories and {len(ci_commands)} exact CI test/lint/format "
            f"commands; sampled {commit_style.sample_count} commit subjects. "
        )
        if ai_policy.warning:
            summary += f"AI contribution policy warning: {ai_policy.summary}"
        else:
            summary += "No explicit AI/LLM contribution policy was detected."
        return ContributionChecklist(
            schema_version=1,
            repository=self.project_root.name or str(self.project_root),
            documents=documents,
            ci_commands=ci_commands,
            commit_style=commit_style,
            ai_policy=ai_policy,
            summary=summary,
        )

    def _document_paths(self) -> dict[DocumentKind, list[Path]]:
        directories = self._documentation_directories()
        files = [
            path
            for directory in directories
            for path in self._direct_files(directory)
        ]
        findings: dict[DocumentKind, list[Path]] = {
            kind: [] for kind in DOCUMENT_KINDS
        }

        def add(kind: DocumentKind, path: Path) -> None:
            if path not in findings[kind]:
                findings[kind].append(path)

        for path in files:
            name = path.name.casefold()
            stem = path.stem.casefold()
            if stem == "contributing" or name == "contributing":
                add("contributing", path)
            if stem in {"code_of_conduct", "code-of-conduct"}:
                add("code_of_conduct", path)
            if stem in _PR_TEMPLATE_NAMES:
                add("pull_request_template", path)
            if stem in _ISSUE_TEMPLATE_NAMES:
                add("issue_template", path)
            if name == "codeowners":
                add("codeowners", path)
            if stem.startswith(("license", "licence", "copying")):
                add("license", path)
            if stem.startswith("security"):
                add("security", path)
            if stem.startswith(("dco", "cla")) or (
                "developer_certificate_of_origin" in stem
            ):
                add("dco_cla", path)

        template_directories: tuple[tuple[str, DocumentKind], ...] = (
            ("pull_request_template", "pull_request_template"),
            ("pull-request-template", "pull_request_template"),
            ("issue_template", "issue_template"),
            ("issue-template", "issue_template"),
        )
        for github_directory in self._named_directories(self.project_root, ".github"):
            for directory_name, kind in template_directories:
                for template_directory in self._named_directories(
                    github_directory, directory_name
                ):
                    for path in self._direct_files(template_directory):
                        if path.suffix.casefold() in {
                            ".md",
                            ".markdown",
                            ".yml",
                            ".yaml",
                        }:
                            add(kind, path)

        for path in findings["contributing"]:
            text = self._read_text(path)
            if any(_DCO_CLA_CUES.search(line) for line in text.splitlines()):
                add("dco_cla", path)

        for kind in findings:
            findings[kind].sort(key=lambda path: self._relative(path).casefold())
        return findings

    def _documentation_directories(self) -> list[Path]:
        directories = [self.project_root]
        for name in (".github", "docs"):
            directories.extend(self._named_directories(self.project_root, name))
        return directories

    def _named_directories(self, parent: Path, name: str) -> list[Path]:
        if not self._is_safe(parent) or not parent.is_dir():
            return []
        return [
            path
            for path in sorted(parent.iterdir(), key=lambda item: item.name.casefold())
            if path.name.casefold() == name.casefold()
            and path.is_dir()
            and self._is_safe(path)
        ]

    def _direct_files(self, directory: Path) -> list[Path]:
        if not self._is_safe(directory) or not directory.is_dir():
            return []
        return [
            path
            for path in sorted(directory.iterdir(), key=lambda item: item.name.casefold())
            if path.is_file() and self._is_safe(path)
        ]

    def _is_safe(self, path: Path) -> bool:
        if path.is_symlink():
            return False
        return path.resolve().is_relative_to(self.project_root)

    def _relative(self, path: Path) -> str:
        return path.relative_to(self.project_root).as_posix()

    def _read_text(self, path: Path) -> str:
        if not self._is_safe(path):
            raise OSError(f"Refusing to read a symlink or out-of-project file: {path}")
        return path.read_text(encoding="utf-8")

    def _document_finding(
        self, kind: DocumentKind, paths: list[Path]
    ) -> DocumentFinding:
        evidence: list[Evidence] = []
        pattern = _DCO_CLA_CUES if kind == "dco_cla" else None
        for path in paths:
            lines = self._read_text(path).splitlines()
            matches = (
                [index for index, line in enumerate(lines) if pattern.search(line)]
                if pattern is not None
                else []
            )
            if not matches and kind == "contributing":
                matches = [
                    index
                    for index, line in enumerate(lines)
                    if _CONTRIBUTION_EVIDENCE.search(line)
                ]
            if not matches and kind in {
                "pull_request_template",
                "issue_template",
            }:
                matches = [
                    index
                    for index, line in enumerate(lines)
                    if _TEMPLATE_EVIDENCE.search(line)
                ]
            selected = matches[:3] if matches else [
                index for index, line in enumerate(lines) if line.strip()
            ][:2]
            for index in selected:
                evidence.append(
                    Evidence(
                        path=self._relative(path),
                        excerpt=lines[index].strip()[:320],
                        line_start=index + 1,
                        line_end=index + 1,
                    )
                )
        status: DocumentStatus = "found" if paths else "missing"
        return DocumentFinding(
            kind=kind,
            status=status,
            paths=[self._relative(path) for path in paths],
            evidence=evidence,
        )

    def _ci_files(self) -> list[Path]:
        files: list[Path] = []
        for directory in self._named_directories(self.project_root, ".github"):
            for workflows in self._named_directories(directory, "workflows"):
                files.extend(
                    path
                    for path in self._direct_files(workflows)
                    if path.suffix.casefold() in {".yml", ".yaml"}
                )
        known_paths = (
            ".travis.yml",
            ".gitlab-ci.yml",
            "azure-pipelines.yml",
            "azure-pipelines.yaml",
            "Jenkinsfile",
        )
        for relative in known_paths:
            candidate = self.project_root / relative
            if candidate.is_file() and self._is_safe(candidate):
                files.append(candidate)
        for circleci in self._named_directories(self.project_root, ".circleci"):
            for path in self._direct_files(circleci):
                if path.name.casefold() in {"config.yml", "config.yaml"}:
                    files.append(path)
        return sorted(set(files), key=lambda path: self._relative(path).casefold())

    def _ci_commands(self) -> list[CICommand]:
        found: dict[tuple[str, str, str], CICommand] = {}
        for path in self._ci_files():
            lines = self._read_text(path).splitlines()
            index = 0
            step_name: str | None = None
            while index < len(lines):
                step_match = _STEP_NAME.match(lines[index])
                if step_match is not None:
                    step_name = self._unquote(step_match.group(1))
                match = _COMMAND_KEYS.match(lines[index])
                if match is None:
                    index += 1
                    continue
                value = match.group(2).strip()
                base_indent = len(lines[index]) - len(lines[index].lstrip())
                commands: list[str] = []
                if value in {"|", "|-", "|+", ">", ">-", ">+"} or not value:
                    index += 1
                    while index < len(lines):
                        line = lines[index]
                        if line.strip():
                            indent = len(line) - len(line.lstrip())
                            if indent <= base_indent:
                                break
                            command = line.strip()
                            if command.startswith("- "):
                                command = command[2:].strip()
                            if command and not command.startswith("#"):
                                commands.append(command)
                        index += 1
                else:
                    value = self._unquote(value)
                    if value and not value.startswith("#"):
                        commands.append(value)
                    index += 1

                for command in self._join_continuations(commands):
                    for category in self._command_categories(command, step_name):
                        key = (self._relative(path), category, command)
                        found[key] = CICommand(
                            path=key[0],
                            category=category,
                            command=command,
                            step=step_name,
                        )
        return sorted(
            found.values(),
            key=lambda item: (item.path.casefold(), item.category, item.command),
        )

    @staticmethod
    def _join_continuations(lines: list[str]) -> list[str]:
        joined: list[str] = []
        continuing = False
        for line in lines:
            text = line.removesuffix("\\").rstrip()
            if continuing:
                joined[-1] = f"{joined[-1]} {text}"
            else:
                joined.append(text)
            continuing = line.endswith("\\")
        return joined

    @staticmethod
    def _unquote(value: str) -> str:
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            return value[1:-1]
        return value

    @staticmethod
    def _command_categories(
        command: str, step_name: str | None = None
    ) -> set[CommandCategory]:
        fragments = [
            ContributionAnalyzer._strip_command_wrappers(fragment.strip())
            for fragment in re.split(r"&&|;", command)
            if fragment.strip()
        ]
        step_is_test = bool(
            step_name and re.search(r"\btests?\b", step_name, re.IGNORECASE)
        )
        categories: set[CommandCategory] = set()
        for text in fragments:
            if re.match(
                r"^(?:pytest|unittest|jest|vitest|playwright\s+test|"
                r"go\s+test|cargo\s+test|mvn\s+test|gradle\s+test)\b",
                text,
            ) or re.match(
                r"^(?:npm|pnpm|yarn)\s+(?:run\s+)?test\b|^make\s+(?:test|ci|check)\b",
                text,
            ):
                categories.add("test")
            elif re.match(r"^(?:tox|nox)\b", text) and (
                step_is_test
                or re.search(
                    r"(?:^|\s)(?:-e|--env|--session)\s+"
                    r"\S*(?:test|py\d|py\{|coverage)",
                    text,
                )
                or ("matrix.tox" in text and "py{" in text)
            ):
                categories.add("test")
            if re.match(
                r"^(?:ruff(?:\s+check)?|flake8|pylint|eslint|mypy|pyright|"
                r"basedpyright|golangci-lint|cargo\s+clippy|biome\s+check)\b",
                text,
            ) or re.match(
                r"^(?:npm|pnpm|yarn)\s+(?:run\s+)?lint\b|^pre-commit\s+run\b",
                text,
            ):
                categories.add("lint")
            if re.match(
                r"^(?:black|isort|ruff\s+format|prettier|gofmt|cargo\s+fmt|"
                r"yapf|autopep8|pre-commit\s+run)\b",
                text,
            ):
                categories.add("format")
        return categories

    @staticmethod
    def _strip_command_wrappers(command: str) -> str:
        command = command.lstrip("`").strip()
        if command.startswith("uv run "):
            tokens = command.split()
            index = 2
            value_options = {
                "--directory",
                "--env-file",
                "--extra",
                "--group",
                "--no-extra",
                "--package",
                "--python",
                "--with",
                "--with-editable",
                "--with-requirements",
            }
            while index < len(tokens) and tokens[index].startswith("-"):
                option = tokens[index]
                index += 1
                if option in value_options and index < len(tokens):
                    index += 1
            command = " ".join(tokens[index:])
        else:
            for prefix in ("poetry run ", "pipenv run "):
                if command.startswith(prefix):
                    command = command[len(prefix):]
                    break
        python_module = re.match(
            r"^python(?:\d+(?:\.\d+)?)?\s+-m\s+(.+)$",
            command,
            re.IGNORECASE,
        )
        if python_module is not None:
            return python_module.group(1).strip()
        return command

    def _commit_style(self) -> CommitStyle:
        unavailable: str | None = None
        try:
            result = subprocess.run(
                ["git", "log", "-n", "40", "--format=%s"],
                cwd=self.project_root,
                check=True,
                capture_output=True,
                text=True, encoding="utf-8", errors="replace",
                timeout=5,
            )
            subjects = [
                line.strip()
                for line in result.stdout.splitlines()
                if line.strip()
            ]
        except FileNotFoundError:
            subjects = []
            unavailable = "Git executable is unavailable."
        except subprocess.TimeoutExpired:
            subjects = []
            unavailable = "Git history lookup timed out."
        except subprocess.CalledProcessError as exc:
            subjects = []
            detail = (exc.stderr or "").strip().splitlines()
            unavailable = (
                f"Git history is unavailable: {detail[-1]}"
                if detail
                else "Git history is unavailable."
            )

        patterns: list[str] = []
        if subjects:
            conventional = sum(bool(_CONVENTIONAL_COMMIT.match(item)) for item in subjects)
            if conventional / len(subjects) >= 0.6:
                patterns.append(
                    f"Conventional Commit prefixes appear in {conventional}/"
                    f"{len(subjects)} sampled subjects."
                )
            references = sum(bool(_ISSUE_REFERENCE.search(item)) for item in subjects)
            if references / len(subjects) >= 0.3:
                patterns.append(
                    f"Issue references appear in {references}/{len(subjects)} "
                    "sampled subjects."
                )
            if not patterns:
                patterns.append(
                    "No dominant conventional-prefix or issue-reference pattern "
                    "was detected; inspect the examples."
                )
        elif unavailable:
            patterns.append(unavailable)
        else:
            patterns.append("Git history contains no commit subjects.")
        return CommitStyle(
            sample_count=len(subjects),
            examples=subjects[:8],
            observed_patterns=patterns,
        )

    def _policy_scan_paths(
        self, documents: list[DocumentFinding]
    ) -> list[Path]:
        candidates = {
            self.project_root / path
            for finding in documents
            for path in finding.paths
        }
        specific_names = {
            "agents.md",
            "claude.md",
            "gemini.md",
            "copilot-instructions.md",
        }
        for path in self._direct_files(self.project_root):
            if (
                path.suffix.casefold() in {".md", ".rst", ".txt"}
                or path.name.casefold() in specific_names
            ):
                candidates.add(path)
        for directory_name in (".github", "docs"):
            for directory in self._named_directories(self.project_root, directory_name):
                for path in self._walk_text_files(directory, max_depth=3):
                    candidates.add(path)
        return sorted(
            (path for path in candidates if self._is_safe(path)),
            key=lambda path: self._relative(path).casefold(),
        )

    def _walk_text_files(self, root: Path, *, max_depth: int) -> list[Path]:
        found: list[Path] = []

        def raise_walk_error(error: OSError) -> None:
            raise error

        for current, directories, filenames in os.walk(
            root, topdown=True, followlinks=False, onerror=raise_walk_error
        ):
            directory = Path(current)
            depth = len(directory.relative_to(root).parts)
            directories[:] = sorted(
                (
                    name
                    for name in directories
                    if name.casefold() not in _PRUNE_DIRECTORIES
                    and not (directory / name).is_symlink()
                ),
                key=str.casefold,
            ) if depth < max_depth else []
            for name in sorted(filenames, key=str.casefold):
                path = directory / name
                if path.suffix.casefold() in {".md", ".markdown", ".rst", ".txt"}:
                    if self._is_safe(path):
                        found.append(path)
        return found

    def _ai_policy(self, documents: list[DocumentFinding]) -> AIPolicy:
        evidence: list[Evidence] = []
        mentions: list[Evidence] = []
        mentions_ai = False
        for path in self._policy_scan_paths(documents):
            lines = self._read_text(path).splitlines()
            for index, line in enumerate(lines):
                if not _AI_TERMS.search(line):
                    continue
                start = index
                end = index + 1
                if index > 0 and lines[index - 1].strip():
                    start = index - 1
                if index + 1 < len(lines) and lines[index + 1].strip():
                    end = index + 2
                excerpt_lines = [entry.strip() for entry in lines[start:end]]
                context = " ".join(excerpt_lines)
                mentions_ai = True
                mention = Evidence(
                    path=self._relative(path),
                    excerpt=" ".join(excerpt_lines)[:320],
                    line_start=start + 1,
                    line_end=end,
                )
                if len(mentions) < 8:
                    mentions.append(mention)
                if _POLICY_CUES.search(context):
                    evidence.append(mention)
                    if len(evidence) >= 8:
                        break
            if len(evidence) >= 8:
                break

        if evidence:
            first = evidence[0]
            summary = (
                f"AI/LLM contribution guidance was detected in {first.path}; "
                "review the cited policy before contributing."
            )
            return AIPolicy("found", True, summary, evidence)
        if mentions_ai:
            summary = (
                "AI/LLM is mentioned in project documentation, but no clear "
                "contribution rule was identified; review the cited files."
            )
            return AIPolicy("ambiguous", True, summary, mentions)
        return AIPolicy(
            "not_found",
            False,
            "No explicit AI/LLM contribution policy was detected in the scanned docs.",
            [],
        )


def _serialize_without_none(value: object) -> object:
    if isinstance(value, dict):
        return {
            key: _serialize_without_none(item)
            for key, item in value.items()
            if item is not None
        }
    if isinstance(value, list):
        return [_serialize_without_none(item) for item in value]
    return value


def checklist_to_dict(checklist: ContributionChecklist) -> dict[str, object]:
    serialized = _serialize_without_none(asdict(checklist))
    if not isinstance(serialized, dict):
        raise TypeError("Contribution checklist serialization must produce an object.")
    return serialized
