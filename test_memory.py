import asyncio
import json
import sqlite3
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from projects import Projects
from skills import SkillStore
from store import BRIEF_BYTES, Store, StoreError, compact_json


DECISION = {
    "topic": "exportacion/formato",
    "kind": "decision",
    "title": "Exportación de datos en CSV",
    "summary": "El formato de exportación vigente es CSV.",
    "points": ["formato de exportación", "compatibilidad"],
    "content": "La validación inicial fue abrir el archivo en Excel.",
    "sources": ["docs/exportacion.md#formato"],
    "effective_from": "2026-01-01",
}
UPDATE = {
    **DECISION,
    "title": "Exportación de datos en JSON",
    "summary": "El formato de exportación vigente es JSON.",
    "content": "El formato conserva los tipos.",
    "expected_revision": 1,
    "previous_note": "La primera revisión describe la validación en Excel.",
    "effective_from": "2026-02-01",
}


class StoreTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = Store(self.root, "demo-app")

    def test_default_search_hides_superseded_and_history_is_newest_first(self):
        self.store.save(**DECISION)
        self.store.save(**UPDATE)
        self.assertEqual(self.store.search("CSV")["results"], [])
        current = self.store.search("exportacion")["results"]
        self.assertEqual([card["id"] for card in current], ["exportacion/formato@2"])
        self.assertNotIn("content", current[0])
        historical = self.store.search(topic="exportacion/formato", history=True)["results"]
        self.assertEqual([card["id"] for card in historical],
                         ["exportacion/formato@2", "exportacion/formato@1"])
        self.assertEqual(self.store.search("CSV", as_of="2026-01-31")["results"][0]["id"],
                         "exportacion/formato@1")
        self.assertEqual(self.store.read(current[0]["id"])["previous"], "exportacion/formato@1")

    def test_edit_reindex_project_scope_and_id_stability(self):
        self.store.save(**DECISION)
        note = Path(self.store.read("exportacion/formato@1")["path"])
        note.write_text(note.read_text(encoding="utf-8").replace("Excel", "LibreOffice"),
                        encoding="utf-8")
        (self.store.directory / "index.sqlite3").unlink()
        self.assertEqual(len(self.store.search("LibreOffice")["results"]), 1)
        self.assertEqual(Store(self.root, "otro-proyecto").search("LibreOffice")["results"], [])
        note.unlink()
        self.assertEqual(self.store.search("LibreOffice")["results"], [])
        self.assertEqual(self.store.save(**DECISION)["revision"], 2)

    def test_retry_is_idempotent_and_concurrent_updates_conflict(self):
        self.store.save(**DECISION)

        def attempt(title):
            try:
                return Store(self.root, "demo-app").save(**{**UPDATE, "title": title})["outcome"]
            except StoreError as error:
                return error.payload["error"]

        with ThreadPoolExecutor(max_workers=2) as workers:
            titles = ["Formato JSON", "Formato XML"]
            self.assertCountEqual(workers.map(attempt, titles), ["saved", "revision_conflict"])
        winning_title = self.store.read("exportacion/formato@2")["title"]
        replay = self.store.save(**{**UPDATE, "title": winning_title})
        self.assertEqual((replay["outcome"], replay["revision"]), ("unchanged", 2))

    def test_handoff_and_response_budget(self):
        for number in range(4):
            self.store.save(**{**DECISION, "topic": f"entrega/exportacion-{number}",
                               "kind": "handoff", "summary": "exportación " * 16})
        result = self.store.context()
        self.assertTrue(result["results"])
        self.assertTrue(result["truncated"])
        self.assertLessEqual(len(compact_json(result).encode("utf-8")), BRIEF_BYTES)

    def test_topic_discovery_prefix_search_and_relaxed_limits(self):
        long_point = "Este punto supera los 65 caracteres originales para evitar reintentos del modelo."
        saved = self.store.save(**{**DECISION, "points": [long_point, "compatibilidad"], "sources": []})
        self.assertEqual(saved["outcome"], "saved")
        context = self.store.context()
        self.assertEqual(context["results"], [])
        self.assertEqual(context["topics"], ["exportacion/formato"])
        listed = self.store.search(kind="decision")["results"]
        self.assertEqual([card["id"] for card in listed], ["exportacion/formato@1"])
        prefix = self.store.search("exporta")["results"]
        self.assertEqual([card["id"] for card in prefix], ["exportacion/formato@1"])
        db = sqlite3.connect(self.store.directory / "index.sqlite3")
        try:
            mode = db.execute("PRAGMA journal_mode").fetchone()[0].lower()
        finally:
            db.close()
        self.assertEqual(mode, "wal")

    def test_author_bom_hybrid_notes_dir_and_legacy_index_upgrade(self):
        workspace_notes = self.root / "mi-repo" / ".memento" / "notes"
        hybrid = Store(self.root, "mi-repo", notes_dir=workspace_notes)
        hybrid.save(**DECISION, author="Antigravity")
        note_path = Path(hybrid.read("exportacion/formato@1")["path"])
        self.assertTrue(note_path.is_relative_to(workspace_notes))
        self.assertFalse((workspace_notes / "index.sqlite3").exists())
        self.assertTrue((hybrid.directory / "index.sqlite3").is_file())
        # Simulate Windows UTF-8 BOM edit + old SQLite schema without `recorded` column.
        note_path.write_text("\ufeff" + note_path.read_text(encoding="utf-8"), encoding="utf-8")
        db = sqlite3.connect(hybrid.directory / "index.sqlite3")
        try:
            with db:
                db.execute("DROP TABLE lookup")
                db.execute("DROP TABLE notes")
                db.execute("""
                    CREATE TABLE notes (
                        id INTEGER PRIMARY KEY, path TEXT UNIQUE NOT NULL, stamp TEXT NOT NULL,
                        topic TEXT NOT NULL, revision INTEGER NOT NULL, metadata TEXT NOT NULL,
                        effective TEXT NOT NULL, kind TEXT NOT NULL, UNIQUE (topic, revision)
                    )
                """)
        finally:
            db.close()
        card = hybrid.search("exportacion")["results"][0]
        self.assertEqual(card["author"], "Antigravity")
        self.assertEqual(hybrid.count(False), 1)


class MCPTest(unittest.TestCase):
    def test_save_revise_and_read_from_separate_client_processes(self):
        with TemporaryDirectory() as root:
            asyncio.run(self.exercise_clients(root))

    async def exercise_clients(self, root):
        params = StdioServerParameters(
            command=sys.executable,
            args=[str(Path(__file__).with_name("server.py").resolve()),
                  "--project", "demo-app", "--data-dir", root],
        )

        async def call(session, tool, arguments=None):
            response = await session.call_tool(tool, arguments or {})
            self.assertFalse(response.isError, response)
            self.assertEqual(len(response.content), 1)
            return json.loads(response.content[0].text)

        async with stdio_client(params) as streams, ClientSession(*streams) as first:
            config = await first.initialize()
            self.assertIn("open_project", config.instructions)
            self.assertEqual({tool.name for tool in (await first.list_tools()).tools},
                             {"get_project_context", "search_memory", "read_memory", "save_memory",
                              "list_skills", "read_skill", "save_skill"})
            await call(first, "save_memory", DECISION)
            async with stdio_client(params) as others, ClientSession(*others) as second:
                await second.initialize()
                self.assertEqual((await call(second, "search_memory", {"query": "CSV"}))
                                 ["results"][0]["id"], "exportacion/formato@1")
                await call(second, "save_memory", UPDATE)
            current = (await call(first, "search_memory", {"topic": "exportacion/formato"}))["results"][0]
            self.assertEqual(current["id"], "exportacion/formato@2")
            note = await call(first, "read_memory", {"id": current["id"]})
            previous = await call(first, "read_memory", {"id": note["previous"]})
            self.assertIn("Excel", previous["content"])

    def test_workspace_auto_open_pause_and_universal_skills(self):
        with TemporaryDirectory() as tmp:
            asyncio.run(self.exercise_workspace_flow(Path(tmp)))

    async def exercise_workspace_flow(self, tmp):
        data_dir = tmp / "memento-data"
        ws_alpha = tmp / "proyecto-alpha"
        ws_beta = tmp / "proyecto-beta"
        ws_alpha.mkdir()
        ws_beta.mkdir()

        params = StdioServerParameters(
            command=sys.executable,
            args=[str(Path(__file__).with_name("server.py").resolve()),
                  "--desktop", "--data-dir", str(data_dir)],
        )
        async with stdio_client(params) as streams, ClientSession(*streams) as client:
            await client.initialize()

            async def call(tool, **kwargs):
                response = await client.call_tool(tool, kwargs)
                self.assertFalse(response.isError)
                return json.loads(response.content[0].text)

            # Global skills work with ZERO project connected!
            saved_skill = await call(
                "save_skill",
                id="protocolo-diseno",
                title="Protocolo de Diseño",
                description="Flujo visual reutilizable.",
                content="1. Brief\n2. Prototipo\n3. QA",
                tags=["diseno", "ui"],
            )
            self.assertEqual(saved_skill["outcome"], "saved")
            listed_skills = await call("list_skills", query="diseno")
            self.assertEqual([item["id"] for item in listed_skills["skills"]], ["protocolo-diseno"])
            self.assertIn("Prototipo", (await call("read_skill", id="protocolo-diseno"))["content"])

            # Without a project, memory calls ask for workspace_path or open_project.
            self.assertEqual((await call("get_project_context"))["error"], "project_required")

            # Auto-create and open workspace Alpha — returns a project-bound session_id.
            opened = await call("open_project", workspace_path=str(ws_alpha), client="Antigravity")
            self.assertTrue(opened["project"]["created"])
            self.assertEqual(opened["project"]["id"], "proyecto-alpha")
            self.assertEqual(opened["language"], "en")
            self.assertIn("in English", opened["policy"])
            self.assertEqual(opened["lines"], [])
            alpha_sid = opened["session_id"]
            self.assertTrue(alpha_sid.startswith("s-"))
            self.assertTrue((ws_alpha / ".memento" / "notes").is_dir())

            # Omitting both session_id and workspace_path is rejected (no global shared state!).
            self.assertEqual((await call("get_project_context"))["error"], "project_required")
            self.assertEqual((await call("save_memory", **DECISION))["error"], "project_required")

            # Save using session_id + workspace_path (double lock), with multi-line transfer.
            saved = await call("save_memory", **DECISION, lines=["supabase", "ui"],
                               session_id=alpha_sid, workspace_path=str(ws_alpha))
            self.assertEqual(saved["project"], "proyecto-alpha")
            self.assertEqual(saved["revision"], 1)
            self.assertTrue(list((ws_alpha / ".memento" / "notes").glob("topic-*/*.md")))
            # SQLite index lives in data_dir, not inside the workspace!
            self.assertFalse(list((ws_alpha / ".memento").rglob("*.sqlite3")))
            reopened = await call("open_project", workspace_path=str(ws_alpha), client="Claude Code")
            claude_sid = reopened["session_id"]
            self.assertNotEqual(claude_sid, alpha_sid)
            self.assertEqual([l["id"] for l in reopened["lines"]], ["supabase", "ui"])
            self.assertEqual([l["code"] for l in reopened["lines"]], ["L1", "L2"])

            # Opening a nested subfolder resolves to the root project instead of duplicating .memento/.
            sub_dir = ws_alpha / "frontend" / "components"
            sub_dir.mkdir(parents=True)
            opened_sub = await call("open_project", workspace_path=str(sub_dir), client="Antigravity")
            self.assertFalse(opened_sub["project"]["created"])
            self.assertEqual(opened_sub["project"]["id"], "proyecto-alpha")
            self.assertFalse((sub_dir / ".memento").exists())

            # Enforces 6-line C4 cap without polluting project_lines on failure.
            for idx in range(3, 7):
                await call("save_memory", **{**DECISION, "topic": f"mod-{idx}/base"},
                           lines=[f"pieza-{idx}"], session_id=claude_sid)
            overflow = await call("save_memory", **{**DECISION, "topic": "mod-7/base"},
                                  lines=["pieza-7"], session_id=claude_sid)
            self.assertEqual(overflow["error"], "line_limit_reached")
            self.assertEqual(len(Projects(data_dir).lines("proyecto-alpha")), 6)

            # Update from another client in the same workspace reusing existing lines.
            updated = await call("save_memory", **UPDATE, lines=["supabase", "ui"], session_id=claude_sid)
            self.assertEqual(updated["revision"], 2)
            card = (await call("search_memory", query="JSON", session_id=claude_sid))["results"][0]
            self.assertEqual(card["id"], "exportacion/formato@2")
            self.assertEqual(card["author"], "Claude Code")

            # Parallel chat isolation: opening Beta does NOT hijack Alpha's session_id!
            opened_beta = await call("open_project", workspace_path=str(ws_beta), client="Codex")
            beta_sid = opened_beta["session_id"]
            self.assertEqual(opened_beta["project"]["id"], "proyecto-beta")
            self.assertEqual((await call("search_memory", query="JSON", session_id=beta_sid))["results"], [])
            # Alpha's earlier session_id STILL writes strictly to Alpha (never Beta).
            still_alpha = await call(
                "save_memory",
                **{**DECISION, "topic": "aislamiento/chat-a"},
                lines=["supabase"],
                session_id=alpha_sid,
            )
            self.assertEqual(still_alpha["project"], "proyecto-alpha")
            self.assertEqual((await call("search_memory", query="CSV", session_id=beta_sid))["results"], [])
            # Double-lock mismatch: Alpha's session_id + Beta's workspace_path is rejected!
            mismatch = await call(
                "save_memory",
                **{**DECISION, "topic": "cruce/prohibido"},
                lines=["supabase"],
                session_id=alpha_sid,
                workspace_path=str(ws_beta),
            )
            self.assertEqual(mismatch["error"], "workspace_mismatch")
            # Fallback with workspace_path alone (e.g. after context compaction) still works cleanly.
            fallback_hits = (await call("search_memory", query="JSON", workspace_path=str(ws_alpha)))["results"]
            self.assertEqual(len(fallback_hits), 1)
            self.assertEqual(len((await call("list_projects"))["projects"]), 2)

            # Pausing Alpha blocks writes but still allows reading.
            registry = Projects(data_dir)
            registry.set_paused("proyecto-alpha", True)
            self.assertEqual(
                (await call("save_memory", **{**DECISION, "topic": "otro/tema"},
                            lines=["supabase"], workspace_path=str(ws_alpha)))["error"],
                "project_paused",
            )
            self.assertEqual(len((await call("search_memory", query="JSON",
                                             workspace_path=str(ws_alpha)))["results"]), 1)
            registry.set_paused("proyecto-alpha", False)

            # Trashing Alpha hides it until restored.
            registry.move_to_trash("proyecto-alpha")
            self.assertEqual(
                (await call("open_project", workspace_path=str(ws_alpha)))["error"],
                "project_trashed",
            )
            registry.restore("proyecto-alpha")
            self.assertEqual(
                (await call("open_project", workspace_path=str(ws_alpha)))["project"]["id"],
                "proyecto-alpha",
            )


class TrashTest(unittest.TestCase):
    def test_migrates_registry_and_keeps_trashed_project_hidden_after_restart(self):
        with TemporaryDirectory() as root:
            store = Store(root, "demo-app")
            store.save(**DECISION)
            store.save(**UPDATE)
            database = sqlite3.connect(Path(root) / "projects.sqlite3")
            try:
                with database:
                    database.execute("CREATE TABLE projects (id TEXT PRIMARY KEY, name TEXT NOT NULL)")
                    database.execute("INSERT INTO projects VALUES ('demo-app', 'Demo App')")
            finally:
                database.close()
            registry = Projects(root)
            registry.move_to_trash("demo-app")
            restarted = Projects(root)
            self.assertEqual(restarted.list(), [])
            self.assertEqual(restarted.trash()[0]["id"], "demo-app")
            with self.assertRaisesRegex(StoreError, "papelera"):
                with restarted.direct_access("demo-app"):
                    self.fail("Direct access allowed for a trashed project")
            restarted.restore("demo-app")
            self.assertEqual(restarted.trash(), [])
            with restarted.direct_access("demo-app"):
                self.assertEqual(store.read("exportacion/formato@2")["previous"], "exportacion/formato@1")


class SkillStoreTest(unittest.TestCase):
    def test_skill_crud_filtering_and_references(self):
        with TemporaryDirectory() as root:
            skills = SkillStore(root)
            saved = skills.save(
                "protocolo-diseno",
                "Protocolo de Diseño",
                "Guía práctica para interfaces y validación visual.",
                "Contenido largo " * 250,
                tags=["diseño", "frontend"],
            )
            self.assertEqual(saved["outcome"], "saved")
            refs = skills.skill_dir("protocolo-diseno") / "references"
            refs.mkdir()
            (refs / "paleta.png").write_bytes(b"png")
            broken = skills.directory / "rota"
            broken.mkdir()
            (broken / "SKILL.md").write_text("encabezado invalido", encoding="utf-8")
            listed = skills.list(query="diseno", tag="diseño")
            self.assertEqual(listed["count"], 1)
            self.assertEqual(listed["skills"][0]["id"], "protocolo-diseno")
            detail = skills.read("protocolo-diseno")
            self.assertEqual(detail["references"], ["references/paleta.png"])
            self.assertGreater(len(detail["content"]), 2400)
            self.assertEqual(skills.delete("protocolo-diseno")["outcome"], "deleted")
            self.assertEqual(skills.list()["count"], 0)


class DesktopServerTest(unittest.TestCase):
    def test_local_web_api_token_guard_and_crud(self):
        import threading
        from urllib.error import HTTPError
        from urllib.request import Request, urlopen
        from desktop import DesktopServer

        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "data"
            workspace = Path(tmp) / "mi-workspace"
            workspace.mkdir()
            projects = Projects(root)
            server = DesktopServer(("127.0.0.1", 0), projects, token="test-secret-token")
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)

            base = f"http://127.0.0.1:{port}"
            html = urlopen(base + "/").read().decode("utf-8")
            self.assertIn("test-secret-token", html)
            self.assertNotIn("{{SESSION_TOKEN}}", html)

            with self.assertRaises(HTTPError) as denied:
                urlopen(base + "/api/state")
            self.assertEqual(denied.exception.code, 403)

            def call(method, path, payload=None):
                data = json.dumps(payload).encode("utf-8") if payload is not None else None
                req = Request(
                    base + path,
                    data=data,
                    method=method,
                    headers={"X-Session-Token": "test-secret-token", "Content-Type": "application/json"},
                )
                with urlopen(req) as resp:
                    return json.loads(resp.read().decode("utf-8"))

            created = call("POST", "/api/projects", {"name": "Demo App", "workspace_path": str(workspace)})
            self.assertEqual(created["id"], "demo-app")
            projects.store_for("demo-app").save(**DECISION, author="Antigravity")
            projects.record_activity("demo-app", "Antigravity", wrote=True)

            with self.assertRaises(HTTPError) as ghost:
                call("GET", "/api/projects/no-existe/notes")
            self.assertEqual(ghost.exception.code, 400)
            self.assertFalse((root / "project-no-existe").exists())

            state = call("GET", "/api/state")
            self.assertEqual(state["language"], "en")
            self.assertEqual(state["projects"][0]["id"], "demo-app")
            switched = call("POST", "/api/settings", {"language": "es"})
            self.assertEqual(switched["language"], "es")
            self.assertEqual(call("GET", "/api/state")["language"], "es")
            self.assertEqual(state["projects"][0]["note_count"], 1)
            self.assertEqual(state["projects"][0]["workspace_path"], str(workspace.resolve()))
            self.assertEqual(state["skill_count"], 0)
            self.assertIn("memento", state["mcp_config"]["mcpServers"])

            notes_resp = call("GET", "/api/projects/demo-app/notes")
            notes = notes_resp["notes"]
            self.assertEqual(len(notes), 1)
            self.assertEqual(notes[0]["author"], "Antigravity")
            self.assertEqual(notes_resp["lines"][0]["id"], "exportacion")
            renamed = call("POST", "/api/projects/demo-app/lines/rename",
                           {"id": "exportacion", "name": "Exportación Datos"})
            self.assertEqual(renamed["lines"][0]["name"], "Exportación Datos")
            # Path traversal outside project roots must be rejected.
            with self.assertRaises(HTTPError) as traversal:
                call("POST", "/api/projects/demo-app/open-file", {"path": "../../secret.txt"})
            self.assertEqual(traversal.exception.code, 400)
            detail = call("GET", "/api/projects/demo-app/note?id=exportacion/formato@1")
            self.assertEqual(detail["title"], DECISION["title"])

            sessions = call("GET", "/api/projects/demo-app/sessions")["sessions"]
            self.assertEqual(sessions[0]["client"], "Antigravity")
            self.assertEqual(sessions[0]["writes"], 1)

            call("POST", "/api/projects/demo-app/pause", {"paused": True})
            self.assertEqual(call("GET", "/api/state")["projects"][0]["paused"], 1)
            call("POST", "/api/projects/demo-app/pause", {"paused": False})

            skill = call("POST", "/api/skills", {
                "title": "Design Studio",
                "description": "Protocolo visual",
                "tags": ["ui"],
                "content": "Paso 1: prototipo.",
            })
            self.assertEqual(skill["id"], "design-studio")
            self.assertEqual(call("GET", "/api/state")["skill_count"], 1)
            self.assertEqual(call("GET", "/api/skills/design-studio")["title"], "Design Studio")
            call("DELETE", "/api/skills/design-studio")
            self.assertEqual(call("GET", "/api/skills")["count"], 0)

            call("POST", "/api/projects/demo-app/trash")
            self.assertEqual(call("GET", "/api/state")["projects"], [])
            call("POST", "/api/projects/demo-app/restore")
            self.assertEqual(call("GET", "/api/state")["projects"][0]["id"], "demo-app")

            integrations = call("GET", "/api/projects/demo-app/integrations")
            self.assertTrue(integrations["has_workspace"])
            self.assertFalse(integrations["agents_md"])
            installed = call("POST", "/api/projects/demo-app/integrations/install", {"target": "all"})
            self.assertTrue(installed["agents_md"])
            self.assertTrue(installed["claude_md"])
            self.assertTrue(installed["antigravity_rule"])
            self.assertTrue(installed["claude_hook"])

    def test_keepalive_handles_premature_browser_exit_and_close_grace(self):
        import threading
        import time
        from urllib.error import HTTPError
        from urllib.request import Request, urlopen
        from desktop import DesktopServer

        with TemporaryDirectory() as root:
            server = DesktopServer(("127.0.0.1", 0), Projects(root), token="keepalive-token")
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)

            base = f"http://127.0.0.1:{port}"
            t0 = server._started_at

            self.assertFalse(server.should_shutdown(False, startup_timeout=1.0, now=t0 + 500))
            self.assertFalse(server.should_shutdown(True, startup_timeout=20.0, now=t0 + 5.0))
            self.assertTrue(server.should_shutdown(True, startup_timeout=20.0, now=t0 + 21.0))

            for endpoint in ("/api/ping", "/api/closing"):
                with self.assertRaises(HTTPError) as denied:
                    urlopen(Request(base + endpoint, method="POST"))
                self.assertEqual(denied.exception.code, 403)

            def post(path):
                req = Request(base + path, method="POST",
                              headers={"X-Session-Token": "keepalive-token"})
                with urlopen(req) as resp:
                    return json.loads(resp.read().decode("utf-8"))

            self.assertEqual(post("/api/ping"), {"ok": True})
            t_ping = time.monotonic()
            self.assertFalse(server.should_shutdown(True, idle_timeout=90.0, now=t_ping + 60.0))
            self.assertTrue(server.should_shutdown(True, idle_timeout=90.0, now=t_ping + 91.0))

            self.assertEqual(post("/api/closing"), {"ok": True})
            t_close = time.monotonic()
            self.assertFalse(server.should_shutdown(True, close_grace=4.0, now=t_close + 1.0))
            self.assertTrue(server.should_shutdown(True, close_grace=4.0, now=t_close + 5.0))

            urlopen(base + "/").read()
            t_reload = time.monotonic()
            self.assertFalse(server.should_shutdown(True, close_grace=4.0, idle_timeout=90.0,
                                                    now=t_reload + 10.0))


class HooksTest(unittest.TestCase):
    def test_rules_and_hooks_preserve_existing_content_and_do_not_spam(self):
        import subprocess
        from hooks import install_all, inspect_integrations

        with TemporaryDirectory() as tmp:
            ws = Path(tmp) / "repo"
            (ws / ".git" / "hooks").mkdir(parents=True)
            agents = ws / "AGENTS.md"
            agents.write_text("# Reglas propias\nNo tocar pagos.\n", encoding="utf-8")
            post_commit = ws / ".git" / "hooks" / "post-commit"
            post_commit.write_text("#!/bin/sh\necho custom-hook\n", encoding="utf-8")

            res = install_all(ws)
            self.assertTrue(res["status"]["agents_md"])
            self.assertTrue(res["status"]["claude_md"])
            self.assertTrue(res["status"]["antigravity_rule"])
            self.assertTrue(res["status"]["claude_hook"])
            self.assertTrue(res["status"]["git_hook"])
            # User rules and existing hook preserved.
            self.assertIn("No tocar pagos.", agents.read_text(encoding="utf-8"))
            self.assertIn("custom-hook", post_commit.read_text(encoding="utf-8"))

            # Idempotent re-install does not duplicate markers or hook entries.
            install_all(ws)
            self.assertEqual(agents.read_text(encoding="utf-8").count("<!-- memento:start -->"), 1)
            settings = json.loads((ws / ".claude" / "settings.local.json").read_text(encoding="utf-8"))
            self.assertEqual(len(settings["hooks"]["Stop"]), 1)

            # Hook script stays silent when no code edits exist, fires once when code is newer,
            # then stays silent on repeat run for the same change.
            script = ws / ".memento" / "hooks" / "check_memento.py"
            empty_run = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, check=True)
            self.assertEqual(empty_run.stdout.strip(), "")
            (ws / "app.py").write_text("print('hi')\n", encoding="utf-8")
            first_run = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, check=True)
            self.assertIn("systemMessage", first_run.stdout)
            second_run = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, check=True)
            self.assertEqual(second_run.stdout.strip(), "")
            self.assertTrue(inspect_integrations(ws)["claude_hook"])


class I18nTest(unittest.TestCase):
    def test_defaults_to_english_and_generates_localized_rules_and_hooks(self):
        from hooks import install_all
        from i18n import load_language, save_language, server_rules

        with TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            ws = Path(tmp) / "repo"
            ws.mkdir()
            self.assertEqual(load_language(data_dir), "en")
            self.assertIn("English", server_rules("en"))
            install_all(ws, lang="en")
            self.assertIn("Write all saved notes", (ws / "AGENTS.md").read_text(encoding="utf-8"))
            self.assertIn("in English", (ws / ".memento" / "hooks" / "check_memento.py").read_text(encoding="utf-8"))

            save_language(data_dir, "es")
            self.assertEqual(load_language(data_dir), "es")
            self.assertIn("español", server_rules("es"))
            install_all(ws, lang="es")
            self.assertIn("en español", (ws / "AGENTS.md").read_text(encoding="utf-8"))
            self.assertIn("en español", (ws / ".memento" / "hooks" / "check_memento.py").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
