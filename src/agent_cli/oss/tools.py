import json
from pathlib import Path

from agent_cli.oss.contribution import (
    OSS_ANALYZE_PARAMETERS_SCHEMA,
    ContributionAnalyzer,
    ContributionChecklist,
    checklist_to_dict,
)
from agent_cli.oss.history import HistoryMiner
from agent_cli.oss.issues import IssueFinder
from agent_cli.oss.repo_map import RepositoryMapper
from agent_cli.oss.prep import OSSPreparation
from agent_cli.oss.summaries import (
    SummarizationConsentRequired,
    SummaryPipeline,
)
from agent_cli.llm import LLMCancelled
from agent_cli.tools import ToolInputError, ToolRegistry


class ContributionToolError(RuntimeError):
    """Raised when an OSS analysis tool returns an unusable result."""


def register_oss_tools(
    registry: ToolRegistry, analyzer: ContributionAnalyzer
) -> None:
    def analyze(arguments: dict[str, object]) -> str:
        if arguments:
            raise ToolInputError("OSSAnalyze does not accept arguments.")
        checklist = analyzer.analyze()
        return json.dumps(
            checklist_to_dict(checklist),
            indent=2,
            ensure_ascii=False,
        )

    registry.register(
        "OSSAnalyze",
        "Inspect local contribution policies, CI commands, and recent commit subjects. "
        "Return a fact-based JSON checklist; do not infer missing repository facts.",
        OSS_ANALYZE_PARAMETERS_SCHEMA,
        analyze,
    )


def run_oss_analyze(registry: ToolRegistry) -> ContributionChecklist:
    execution = registry.execute_with_status("OSSAnalyze", {})
    if execution.outcome != "success":
        raise ContributionToolError(execution.result)
    try:
        payload = json.loads(execution.complete)
    except json.JSONDecodeError as exc:
        raise ContributionToolError(
            f"OSSAnalyze returned invalid JSON: {exc}"
        ) from exc
    try:
        return ContributionChecklist.from_dict(payload)
    except ValueError as exc:
        raise ContributionToolError(str(exc)) from exc


def register_repo_tools(
    registry: ToolRegistry,
    *,
    project_root,
) -> None:
    mapper = RepositoryMapper(project_root)
    history = HistoryMiner(project_root)
    finder = IssueFinder(project_root)

    def map_summary(arguments: dict[str, object]) -> str:
        offset = arguments.get("offset", 0)
        limit = arguments.get("limit", 30)
        if (
            not set(arguments).issubset({"offset", "limit"})
            or not isinstance(offset, int)
            or isinstance(offset, bool)
            or offset < 0
            or not isinstance(limit, int)
            or isinstance(limit, bool)
            or not 1 <= limit <= 30
        ):
            raise ToolInputError("OSSMap accepts offset >= 0 and limit from 1 to 30.")
        repo_map = mapper.map()
        by_path = {item.path: item for item in repo_map.modules}
        ordered_paths = list(dict.fromkeys(repo_map.reading_order))
        ordered_paths.extend(item.path for item in repo_map.modules if item.path not in ordered_paths)
        selected_paths = ordered_paths[offset : offset + limit]
        selected = [by_path[path] for path in selected_paths if path in by_path]
        next_offset = offset + len(selected)
        payload = {
            "repository": repo_map.repository,
            "indexed_module_count": len(repo_map.modules),
            "source_file_limit": repo_map.source_file_limit,
            "files_not_indexed": repo_map.files_not_indexed,
            "index_truncated": repo_map.files_not_indexed > 0,
            "offset": offset,
            "next_offset": next_offset if next_offset < len(ordered_paths) else None,
            "modules_omitted": max(0, len(ordered_paths) - len(selected)),
            "modules": [
                {
                    "path": item.path,
                    "symbols": [symbol.name for symbol in item.symbols[:4]],
                    "imports": item.imports[:3],
                    "entry_point": item.entry_point,
                }
                for item in selected
            ],
            "import_counts": dict(list(repo_map.import_counts.items())[:20]),
            "reading_order": repo_map.reading_order[offset : offset + limit],
        }
        return json.dumps(payload, indent=2, ensure_ascii=False)

    registry.register(
        "OSSMap",
        "Build or page through a bounded repository map with symbols, imports, entry points, and the next offset. Use offset to request more files.",
        {
            "type": "object",
            "properties": {
                "offset": {"type": "integer", "minimum": 0},
                "limit": {"type": "integer", "minimum": 1, "maximum": 30},
            },
            "required": [],
        },
        map_summary,
    )
    def mine_history(arguments: dict[str, object]) -> str:
        sample_size = arguments.get("sample_size", history.sample_size)
        if (
            not set(arguments).issubset({"sample_size"})
            or not isinstance(sample_size, int)
            or isinstance(sample_size, bool)
            or not 1 <= sample_size <= 2_000
        ):
            raise ToolInputError("OSSHistory accepts only sample_size from 1 to 2000.")
        report = HistoryMiner(project_root, sample_size=sample_size).analyze()
        return json.dumps(report.to_dict(), indent=2, ensure_ascii=False)

    registry.register(
        "OSSHistory",
        "Analyze recent git history for hotspots, directory ownership, commit size, coupled files, and rewrite warnings.",
        {
            "type": "object",
            "properties": {
                "sample_size": {"type": "integer", "minimum": 1, "maximum": 2000}
            },
            "required": [],
        },
        mine_history,
    )

    def find_issues(arguments: dict[str, object]) -> str:
        owner, repository = arguments.get("owner"), arguments.get("repository")
        if (
            set(arguments) != {"owner", "repository"}
            or not isinstance(owner, str)
            or not isinstance(repository, str)
        ):
            raise ToolInputError("OSSIssues requires owner and repository.")
        result = finder.search(owner, repository)
        return json.dumps(result.to_dict(), indent=2, ensure_ascii=False)

    registry.register(
        "OSSIssues",
        "Fetch and deterministically rank good-first/help-wanted issues for owner/repository.",
        {
            "type": "object",
            "properties": {
                "owner": {"type": "string", "minLength": 1},
                "repository": {"type": "string", "minLength": 1},
            },
            "required": ["owner", "repository"],
        },
        find_issues,
    )


def register_summary_tool(
    registry: ToolRegistry,
    pipeline: SummaryPipeline,
) -> None:
    mapper = RepositoryMapper(pipeline.project_root)

    def summarize(arguments: dict[str, object]) -> str:
        max_files = arguments.get("max_files", pipeline.max_files)
        if (
            not set(arguments).issubset({"max_files"})
            or not isinstance(max_files, int)
            or max_files < 1
            or max_files > 500
        ):
            raise ToolInputError("OSSSummarize accepts only max_files from 1 to 500.")
        pipeline.max_files = max_files
        modules = [
            module
            for module in mapper.map().modules
            if registry.can_read(pipeline.project_root / module.path)
        ]
        try:
            result = pipeline.summarize(modules)
        except (SummarizationConsentRequired, LLMCancelled) as exc:
            raise ToolInputError(str(exc)) from exc
        return json.dumps(result.to_dict(), indent=2, ensure_ascii=False)

    registry.register(
        "OSSSummarize",
        "Summarize repository files and roll up directory/repository summaries without using the agent loop.",
        {
            "type": "object",
            "properties": {
                "max_files": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 500,
                }
            },
            "required": [],
        },
        summarize,
        preview=lambda arguments: (
            f"Sends excerpts of up to {arguments.get('max_files', pipeline.max_files)} "
            "source files to the model provider and uses API quota."
        ),
    )


def register_prep_tools(
    registry: ToolRegistry,
    *,
    project_root,
) -> None:
    def can_read(path: Path) -> bool:
        return registry.can_read(path)

    def command_problem(command: str) -> str | None:
        manager = registry.permission_manager
        return manager.command_problem(command) if manager is not None else None

    preparation = OSSPreparation(
        project_root,
        can_read=can_read,
        command_problem=command_problem,
        is_cancelled=lambda: registry.is_cancelled(),
    )

    def plan(arguments: dict[str, object]) -> str:
        issue = arguments.get("issue")
        requested = arguments.get("requested_files", [])
        if (
            not set(arguments).issubset({"issue", "requested_files"})
            or not isinstance(issue, str)
            or not issue.strip()
            or not isinstance(requested, list)
            or len(requested) > 20
            or any(not isinstance(path, str) for path in requested)
        ):
            raise ToolInputError("OSSPlan requires issue text.")
        try:
            draft = preparation.plan(issue, requested) if requested else preparation.plan(issue)
        except (ValueError, RuntimeError) as exc:
            raise ToolInputError(str(exc)) from exc
        return json.dumps(draft.to_dict(), indent=2, ensure_ascii=False)

    def pr_prep(arguments: dict[str, object]) -> str:
        if arguments:
            raise ToolInputError("OSSPRPrep does not accept arguments.")
        draft = preparation.pr_prep()
        return json.dumps(draft.to_dict(), indent=2, ensure_ascii=False)

    registry.register(
        "OSSPlan",
        "Create or switch to a local branch and rank relevant source, test, docs, and config files using issue terms, defined names, test links, and co-change history. Read likely tests first. Returns at most 10 concise candidates; request file contents in a later call using requested_files (maximum 20 paths, 4,000-token total cap).",
        {
            "type": "object",
            "properties": {
                "issue": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Issue text, or a GitHub issue to fetch: a number, owner/repo#number, or URL",
                },
                "requested_files": {
                    "type": "array",
                    "items": {"type": "string"},
                    "maxItems": 20,
                    "description": "Candidate paths to retrieve in this step, bounded to approximately 4,000 tokens total.",
                }
            },
            "required": ["issue"],
        },
        plan,
    )
    registry.register(
        "OSSPRPrep",
        "Run the project's CI test/lint/format commands that do not rewrite files, then draft a commit message and PR body from the actual changes and results. Does not push or open a PR.",
        {
            "type": "object",
            "properties": {},
            "required": [],
        },
        pr_prep,
        preview=lambda _arguments: preparation.describe_commands(),
    )
