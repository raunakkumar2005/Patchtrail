import json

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
from agent_cli.tools import ToolRegistry


class ContributionToolError(RuntimeError):
    """Raised when an OSS analysis tool returns an unusable result."""


def register_oss_tools(
    registry: ToolRegistry, analyzer: ContributionAnalyzer
) -> None:
    def analyze(arguments: dict[str, object]) -> str:
        if arguments:
            return "Error: OSSAnalyze does not accept arguments."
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
    if execution.result.endswith("[truncated]"):
        raise ContributionToolError(
            "The contribution checklist exceeded the tool output limit; "
            "reduce the repository's documentation volume and retry."
        )
    try:
        payload = json.loads(execution.result)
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

    registry.register(
        "OSSMap",
        "Build a bounded repository map with git blob hashes, symbols, imports, entry points, and a start-here reading order.",
        {
            "type": "object",
            "properties": {},
            "required": [],
        },
        lambda arguments: json.dumps(
            mapper.map().to_dict(),
            indent=2,
            ensure_ascii=False,
        ) if not arguments else "Error: OSSMap does not accept arguments.",
    )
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
        lambda arguments: json.dumps(
            history.analyze().to_dict(),
            indent=2,
            ensure_ascii=False,
        ) if not arguments else (
            json.dumps(
                HistoryMiner(
                    project_root,
                    sample_size=int(arguments["sample_size"]),
                ).analyze().to_dict(),
                indent=2,
                ensure_ascii=False,
            )
            if set(arguments) == {"sample_size"}
            and isinstance(arguments["sample_size"], int)
            else "Error: OSSHistory accepts only an integer sample_size."
        ),
    )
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
        lambda arguments: json.dumps(
            finder.search(
                str(arguments["owner"]),
                str(arguments["repository"]),
            ).to_dict(),
            indent=2,
            ensure_ascii=False,
        ) if (
            set(arguments) == {"owner", "repository"}
            and isinstance(arguments.get("owner"), str)
            and isinstance(arguments.get("repository"), str)
        ) else "Error: OSSIssues requires owner and repository.",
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
            return "Error: OSSSummarize accepts only max_files from 1 to 500."
        pipeline.max_files = max_files
        try:
            result = pipeline.summarize(mapper.map().modules)
        except SummarizationConsentRequired as exc:
            return f"Error: {exc}"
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
    )


def register_prep_tools(
    registry: ToolRegistry,
    *,
    project_root,
) -> None:
    preparation = OSSPreparation(project_root)

    def plan(arguments: dict[str, object]) -> str:
        issue = arguments.get("issue")
        if (
            set(arguments) != {"issue"}
            or not isinstance(issue, str)
            or not issue.strip()
        ):
            return "Error: OSSPlan requires issue text."
        try:
            draft = preparation.plan(issue)
        except (ValueError, RuntimeError) as exc:
            return f"Error: {exc}"
        return json.dumps(draft.to_dict(), indent=2, ensure_ascii=False)

    def pr_prep(arguments: dict[str, object]) -> str:
        if arguments:
            return "Error: OSSPRPrep does not accept arguments."
        draft = preparation.pr_prep()
        return json.dumps(draft.to_dict(), indent=2, ensure_ascii=False)

    registry.register(
        "OSSPlan",
        "Create a local branch, find relevant files, and draft a deterministic implementation plan.",
        {
            "type": "object",
            "properties": {
                "issue": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Issue text, number, or reproduction summary",
                }
            },
            "required": ["issue"],
        },
        plan,
    )
    registry.register(
        "OSSPRPrep",
        "Run checklist-derived test/lint/format commands and draft a commit and PR body without pushing or opening a PR.",
        {
            "type": "object",
            "properties": {},
            "required": [],
        },
        pr_prep,
    )
