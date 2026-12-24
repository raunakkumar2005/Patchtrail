import argparse
import os
from pathlib import Path

from agent_cli.agent import DEFAULT_MAX_ITERATIONS, CodingAgent
from agent_cli.gemini import GeminiClient
from agent_cli.oss.contribution import ContributionAnalyzer
from agent_cli.oss.tools import (
    register_oss_tools,
    register_repo_tools,
    register_summary_tool,
    register_prep_tools,
)
from agent_cli.oss.summaries import SummaryPipeline
from agent_cli.permissions import PermissionManager
from agent_cli.prompt import PromptAssemblyError, build_system_prompt
from agent_cli.sessions import SessionStore, SessionStoreError
from agent_cli.tools import ToolRegistry
from agent_cli.types import Message
from agent_cli.ui.app import PlainTerminalUI, create_terminal_ui
from agent_cli.ui.theme import THEMES, UIConfigStore

API_KEY_HELP = """
1. Create a free key: https://aistudio.google.com/app/apikey
2. Set it in this terminal:
     PowerShell:   $env:GEMINI_API_KEY = "your-key"
     macOS/Linux:  export GEMINI_API_KEY="your-key"
3. Run patchtrail again.

To keep the key out of your shell history, see "Quick start" in the README.
"""


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="patchtrail",
        description="An educational coding agent and open-source contribution companion.",
    )
    parser.add_argument(
        "--debug-http",
        action="store_true",
        help="Print Gemini request and streamed response JSON to stderr.",
    )
    parser.add_argument(
        "--project-root",
        type=Path,
        default=Path.cwd(),
        help="Project root for file tools and Bash (default: current directory).",
    )
    parser.add_argument(
        "--permissions",
        type=Path,
        help="Optional JSON file containing tool permission rules.",
    )
    parser.add_argument(
        "--context-window-tokens",
        type=int,
        default=1_000_000,
        help="Context window budget used by the local usage indicator.",
    )
    parser.add_argument(
        "--compaction-threshold",
        type=float,
        default=0.8,
        help="Compact when estimated context exceeds this fraction of the budget.",
    )
    parser.add_argument(
        "--max-iterations",
        type=int,
        default=DEFAULT_MAX_ITERATIONS,
        help="Model calls allowed per turn before the agent stops (default: %(default)s).",
    )
    parser.add_argument(
        "--resume",
        metavar="SESSION_ID",
        help="Resume a session by its ID (use --list-sessions to find IDs).",
    )
    parser.add_argument(
        "--list-sessions",
        action="store_true",
        help="List saved sessions for this project and exit.",
    )
    parser.add_argument(
        "--show-prompt",
        action="store_true",
        help="Print the assembled system prompt at startup.",
    )
    parser.add_argument(
        "--theme",
        choices=sorted(THEMES),
        help="Save and use a terminal theme.",
    )
    parser.add_argument(
        "--private-repo",
        action="store_true",
        help="Require confirmation before sending repository code to the model.",
    )
    args = parser.parse_args()

    project_root = args.project_root.resolve()
    session_store = SessionStore(project_root)
    if args.list_sessions and args.resume:
        parser.error("--list-sessions and --resume cannot be used together.")
    if args.list_sessions and args.show_prompt:
        parser.error("--list-sessions and --show-prompt cannot be used together.")

    if args.list_sessions:
        try:
            sessions = session_store.list_sessions()
        except SessionStoreError as exc:
            parser.error(str(exc))
        PlainTerminalUI().show_sessions(project_root, sessions)
        return

    restored_messages: list[Message] | None = None
    session_id: str | None = None
    try:
        if args.resume:
            session_id = session_store.canonical_id(args.resume)
            restored_messages = session_store.load(session_id)
        system_prompt = build_system_prompt(project_root)
    except (SessionStoreError, PromptAssemblyError) as exc:
        parser.error(str(exc))

    try:
        llm = GeminiClient.from_environment(debug=args.debug_http)
    except ValueError as exc:
        # Usually a first run, so explain the fix instead of printing usage.
        parser.exit(2, f"{exc}\n{API_KEY_HELP}")

    config_store = UIConfigStore()
    try:
        palette = (
            config_store.save_theme(args.theme)
            if args.theme
            else config_store.load_theme()
        )
        ui = create_terminal_ui(
            project_root,
            os.getenv("GEMINI_MODEL", "gemini-2.5-flash"),
            palette,
            permission_mode="custom permissions" if args.permissions else "",
            config_store=config_store,
        )
    except (OSError, ValueError) as exc:
        llm.close()
        parser.error(str(exc))
    try:
        if args.permissions:
            permissions = PermissionManager.from_file(
                project_root,
                args.permissions.resolve(),
                permission_resolver=ui.request_permission,
            )
        else:
            permissions = PermissionManager(
                project_root,
                permission_resolver=ui.request_permission,
            )
    except ValueError as exc:
        llm.close()
        parser.error(str(exc))
    if session_id is None:
        try:
            session_id = session_store.create()
        except SessionStoreError as exc:
            llm.close()
            parser.error(str(exc))

    if restored_messages:
        system_prompt = restored_messages[0].content
    registry = ToolRegistry(project_root, permission_manager=permissions)
    register_oss_tools(registry, ContributionAnalyzer(project_root))
    register_repo_tools(registry, project_root=project_root)
    try:
        agent = CodingAgent(
            llm,
            project_root=project_root,
            tool_registry=registry,
            event_sink=ui,
            max_iterations=args.max_iterations,
            context_window_tokens=args.context_window_tokens,
            compaction_threshold=args.compaction_threshold,
            system_prompt=system_prompt,
            messages=restored_messages or None,
            session_store=session_store,
            session_id=session_id,
        )
    except (ValueError, SessionStoreError) as exc:
        llm.close()
        parser.error(str(exc))
    model_name = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
    pipeline_console = (
        ui.console
        if hasattr(ui, "console")
        else None
    )
    summary_pipeline = SummaryPipeline(
        llm,
        project_root,
        model_name,
        console=pipeline_console,
        is_private=(
            args.private_repo
            or
            os.getenv("GITHUB_REPOSITORY_PRIVATE", "").strip().casefold()
            == "true"
        ),
        confirm_external_send=ui.confirm_external_send,
        usage_callback=agent.record_external_usage,
        is_cancelled=ui.is_cancelled,
        on_progress=getattr(ui, "show_progress", None),
    )
    register_summary_tool(registry, summary_pipeline)
    register_prep_tools(registry, project_root=project_root)
    if args.show_prompt:
        ui.show_system_prompt(agent.messages[0].content)
    try:
        ui.run(agent, session_id)
    finally:
        llm.close()


if __name__ == "__main__":
    main()
