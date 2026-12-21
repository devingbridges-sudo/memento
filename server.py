"""Local stdio MCP server for shared project memory and global skills."""

import argparse
import json
import sys
from pathlib import Path
from typing import Literal

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from hooks import inspect_integrations
from i18n import auto_save_policy, load_language, server_rules
from projects import Projects, default_data_dir
from skills import SkillStore
from store import Store, StoreError, compact_json


Kind = Literal["decision", "restriction", "solution", "handoff", "reference"]
READ_ONLY = ToolAnnotations(readOnlyHint=True, openWorldHint=False)


def make_server(store=None, projects=None, lang=None):
    root_dir = projects.root if projects is not None else store.directory.parent
    initial_lang = load_language(root_dir, override=lang)
    server = FastMCP("memento", instructions=server_rules(initial_lang))
    registry = projects if projects is not None else Projects(root_dir)
    skill_store = SkillStore(root_dir)

    def current_lang():
        return load_language(root_dir, override=lang)

    def resolve_project(session_id=None, workspace_path=None, project=None, client=None):
        chosen_client = (client or "Agent").strip() or "Agent"
        if store is not None:
            with registry.direct_access(store.project):
                return store, chosen_client, store.project, None
        if session_id:
            resolved = registry.resolve_session(
                session_id,
                workspace_path=workspace_path,
                project=project,
                client=client,
            )
            return None, resolved["client"], resolved["project"], resolved["session_id"]
        if workspace_path:
            info = registry.open_workspace(workspace_path, client=chosen_client, create_session=False)
            return None, chosen_client, info["id"], None
        if project:
            info = registry.open_by_id(project, client=chosen_client, create_session=False)
            return None, chosen_client, info["id"], None
        raise StoreError(
            "project_required",
            "Pass session_id (from open_project) or workspace_path (your current folder) on every call so parallel chats never mix projects.",
        )

    def run_project_op(operation, session_id, workspace_path, project, client, *args, write=False, **kwargs):
        try:
            fixed_store, chosen_client, project_id, active_sid = resolve_project(
                session_id, workspace_path, project, client
            )
            target_store = fixed_store if fixed_store is not None else registry.store_for(project_id, write=write)
            if operation == "save" and not kwargs.get("author"):
                kwargs["author"] = chosen_client[:120]
            pending_lines = None
            if operation == "save" and fixed_store is None:
                requested_lines = kwargs.get("lines") or [args[0].split("/", 1)[0]]
                pending_lines = registry.check_lines_limit(project_id, requested_lines)
                kwargs["lines"] = pending_lines
            result = getattr(target_store, operation)(*args, **kwargs)
            if fixed_store is None:
                wrote = write and result.get("outcome") == "saved"
                if wrote and pending_lines:
                    registry.ensure_lines(project_id, pending_lines, strict=True)
                registry.record_activity(project_id, chosen_client, wrote=wrote, session_id=active_sid)
        except StoreError as error:
            result = error.payload
        return compact_json(result)

    def run_skill_op(operation, *args, **kwargs):
        try:
            result = getattr(skill_store, operation)(*args, **kwargs)
        except StoreError as error:
            result = error.payload
        return compact_json(result)

    if store is None:
        @server.tool(annotations=READ_ONLY, structured_output=False)
        def list_projects() -> str:
            """List projects registered in Memento (useful when not inside a workspace folder)."""
            try:
                result = {"projects": registry.list()}
            except StoreError as error:
                result = error.payload
            return compact_json(result)

        @server.tool(annotations=ToolAnnotations(destructiveHint=False, openWorldHint=False),
                     structured_output=False)
        def open_project(workspace_path: str | None = None, project: str | None = None,
                         client: str = "Agent", name: str | None = None) -> str:
            """Open or auto-create the project for workspace_path (or open by ID/name) and return its context and active language."""
            try:
                if workspace_path:
                    info = registry.open_workspace(workspace_path, client=client, name=name)
                elif project:
                    info = registry.open_by_id(project, client=client)
                else:
                    raise StoreError(
                        "project_required",
                        "Provide workspace_path (current project folder) or project (ID/name from list_projects).",
                    )
                session_id = info.pop("session_id", None)
                store_obj = registry.store_for(info["id"])
                context = store_obj.context()
                current_lines = registry.lines(info["id"])
                if not current_lines:
                    inferred = []
                    for item in store_obj.browse(False):
                        inferred.extend(item.get("lines") or [item["topic"].split("/", 1)[0]])
                    if inferred:
                        current_lines = registry.ensure_lines(info["id"], inferred, strict=False)
                integrations = inspect_integrations(info.get("workspace_path"))
                active_lang = current_lang()
                result = {
                    "session_id": session_id,
                    "project": info,
                    "language": active_lang,
                    "lines": current_lines,
                    "integrations": integrations,
                    "context": context,
                    "policy": auto_save_policy(active_lang),
                }
            except StoreError as error:
                result = error.payload
            return compact_json(result)

    @server.tool(annotations=READ_ONLY, structured_output=False)
    def get_project_context(session_id: str | None = None, workspace_path: str | None = None,
                            project: str | None = None) -> str:
        """Fetch active handoff cards and topic keys for the project. Pass session_id (from open_project) and/or workspace_path."""
        return run_project_op("context", session_id, workspace_path, project, None)

    @server.tool(annotations=READ_ONLY, structured_output=False)
    def search_memory(query: str = "", kind: Kind | None = None, history: bool = False,
                      as_of: str | None = None, limit: int = 3, topic: str | None = None,
                      session_id: str | None = None, workspace_path: str | None = None,
                      project: str | None = None) -> str:
        """Search milestones by text, exact topic, or list recent ones. history orders newest first; as_of uses YYYY-MM-DD. Always pass session_id and/or workspace_path."""
        return run_project_op("search", session_id, workspace_path, project, None,
                              query, kind, history, as_of, limit, topic)

    @server.tool(annotations=READ_ONLY, structured_output=False)
    def read_memory(id: str, session_id: str | None = None, workspace_path: str | None = None,
                    project: str | None = None) -> str:
        """Read a specific revision by exact ID. Follow previous only when prior context is needed. Always pass session_id and/or workspace_path."""
        return run_project_op("read", session_id, workspace_path, project, None, id)

    @server.tool(annotations=ToolAnnotations(destructiveHint=False, idempotentHint=True,
                                             openWorldHint=False), structured_output=False)
    def save_memory(topic: str, kind: Kind, title: str, summary: str, points: list[str],
                    content: str, sources: list[str] | None = None,
                    status: Literal["confirmed", "hypothesis"] = "confirmed",
                    expected_revision: int | None = None, previous_note: str | None = None,
                    effective_from: str | None = None, lines: list[str] | None = None,
                    session_id: str | None = None, workspace_path: str | None = None,
                    project: str | None = None, client: str | None = None) -> str:
        """Save a durable milestone in the project's configured language (includes small real code or UI fixes). Always pass session_id (from open_project) and/or workspace_path so parallel chats never mix projects. Use lines for C4 components (max 6; multiple create a crossing). Pass expected_revision and previous_note when updating."""
        return run_project_op(
            "save", session_id, workspace_path, project, client,
            topic, kind, title, summary, points, content, sources or [],
            write=True, status=status, expected_revision=expected_revision,
            previous_note=previous_note, effective_from=effective_from, lines=lines,
        )

    @server.tool(annotations=READ_ONLY, structured_output=False)
    def list_skills(query: str = "", tag: str | None = None) -> str:
        """List global reusable skills available in Memento (no active project required)."""
        return run_skill_op("list", query, tag)

    @server.tool(annotations=READ_ONLY, structured_output=False)
    def read_skill(id: str) -> str:
        """Read the full instructions of a global skill by its ID (no active project required)."""
        return run_skill_op("read", id)

    @server.tool(annotations=ToolAnnotations(destructiveHint=False, idempotentHint=True,
                                             openWorldHint=False), structured_output=False)
    def save_skill(id: str, title: str, description: str, content: str,
                   tags: list[str] | None = None) -> str:
        """Create or update a global reusable skill shared across all projects."""
        return run_skill_op("save", id, title, description, content, tags=tags or [])

    return server


def main():
    script = Path(__file__).resolve()
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=False)
    mode.add_argument("--project", help="Bind directly to a single project.")
    mode.add_argument("--desktop", action="store_true", help="Multi-project workspace auto-detection mode (default).")
    parser.add_argument("--data-dir", type=Path, default=default_data_dir(script.parent))
    parser.add_argument("--lang", choices=("en", "es"), default=None,
                        help="Override language for MCP rules and agent prompts (en or es).")
    parser.add_argument("--print-config", action="store_true", help="Print MCP client JSON config.")
    parser.add_argument("--check", action="store_true", help="Verify store and SQLite FTS5.")
    args = parser.parse_args()
    if args.print_config:
        launch = ["--project", args.project] if args.project else ["--desktop"]
        extra = ["--lang", args.lang] if args.lang else []
        config = {
            "mcpServers": {
                "memento": {
                    "command": sys.executable,
                    "args": [str(script), *launch, *extra,
                             "--data-dir", str(args.data_dir.resolve())],
                }
            }
        }
        print(json.dumps(config, indent=2))
        return
    if args.project:
        store = Store(args.data_dir, args.project)
        if args.check:
            with Projects(args.data_dir).direct_access(store.project):
                print(compact_json(store.context()))
            return
        make_server(store, lang=args.lang).run(transport="stdio")
        return
    projects = Projects(args.data_dir)
    if args.check:
        print(compact_json({"projects": projects.list(), "language": load_language(args.data_dir, args.lang)}))
        return
    make_server(projects=projects, lang=args.lang).run(transport="stdio")


if __name__ == "__main__":
    main()
