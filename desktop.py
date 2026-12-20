"""Local web-in-window desktop workspace for the shared memory store."""

import argparse
import json
import os
import secrets
import sqlite3
import subprocess
import sys
import threading
import time
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from hooks import inspect_integrations, install_agent_rules, install_all, install_claude_stop_hook, install_git_hook
from i18n import load_language, save_language
from projects import Projects, default_data_dir
from skills import SkillStore, slugify
from store import Store, StoreError


APP_DIR = Path(__file__).resolve().parent
UI_HTML = APP_DIR / "ui" / "index.html"
ICON_FILE = APP_DIR / "memoria.ico"


def python_cli_executable():
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe":
        sibling = exe.with_name("python.exe")
        if sibling.exists():
            return str(sibling)
    return str(exe)


def build_mcp_config(data_dir):
    return {
        "mcpServers": {
            "memento": {
                "command": python_cli_executable(),
                "args": [
                    str((APP_DIR / "server.py").resolve()),
                    "--desktop",
                    "--data-dir",
                    str(Path(data_dir).resolve()),
                ],
            }
        }
    }


def find_app_browser():
    candidates = [
        Path(os.environ.get("PROGRAMFILES(X86)", "")) / "Microsoft/Edge/Application/msedge.exe",
        Path(os.environ.get("PROGRAMFILES", "")) / "Microsoft/Edge/Application/msedge.exe",
        Path(os.environ.get("PROGRAMFILES", "")) / "Google/Chrome/Application/chrome.exe",
        Path(os.environ.get("PROGRAMFILES(X86)", "")) / "Google/Chrome/Application/chrome.exe",
    ]
    for path in candidates:
        if path.is_file():
            return path
    return None


class DesktopServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, address, projects, token=None):
        self.projects = projects
        self.skills = SkillStore(projects.root)
        self.token = token or secrets.token_urlsafe(32)
        self._activity_lock = threading.Lock()
        self._started_at = time.monotonic()
        self._last_activity = self._started_at
        self._had_client = False
        self._closing_at = None
        super().__init__(address, DesktopHandler)

    def touch_activity(self):
        with self._activity_lock:
            self._last_activity = time.monotonic()
            self._had_client = True
            self._closing_at = None

    def mark_closing(self):
        with self._activity_lock:
            now = time.monotonic()
            self._last_activity = now
            self._closing_at = now

    def should_shutdown(self, proc_exited, *, startup_timeout=20.0,
                        idle_timeout=90.0, close_grace=4.0, now=None):
        if not proc_exited:
            return False
        current = time.monotonic() if now is None else now
        with self._activity_lock:
            if self._closing_at is not None:
                return (current - self._closing_at) >= close_grace
            if not self._had_client:
                return (current - self._started_at) >= startup_timeout
            return (current - self._last_activity) >= idle_timeout


class DesktopHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def send_json(self, payload, status=HTTPStatus.OK):
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def send_bytes(self, data, content_type, status=HTTPStatus.OK):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def read_json(self):
        try:
            length = int(self.headers.get("Content-Length", "0") or "0")
        except ValueError as error:
            raise StoreError("invalid_length", "Content-Length inválido.") from error
        if length <= 0:
            return {}
        if length > 2_000_000:
            raise StoreError("payload_too_large", "La solicitud supera el tamaño máximo permitido.")
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise StoreError("invalid_json", "El cuerpo JSON no es válido.") from error
        if not isinstance(data, dict):
            raise StoreError("invalid_json", "Se esperaba un objeto JSON.")
        return data

    def require_token(self):
        provided = self.headers.get("X-Session-Token", "")
        if not secrets.compare_digest(provided, self.server.token):
            self.send_json({"error": "Sesión local no autorizada."}, HTTPStatus.FORBIDDEN)
            return False
        return True

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/" or path == "/index.html":
            self.server.touch_activity()
            html = UI_HTML.read_text(encoding="utf-8").replace("{{SESSION_TOKEN}}", self.server.token)
            self.send_bytes(html.encode("utf-8"), "text/html; charset=utf-8")
            return

        if path == "/favicon.ico":
            if ICON_FILE.is_file():
                self.send_bytes(ICON_FILE.read_bytes(), "image/x-icon")
            else:
                self.send_response(HTTPStatus.NO_CONTENT)
                self.end_headers()
            return

        if not path.startswith("/api/"):
            self.send_json({"error": "Ruta no encontrada."}, HTTPStatus.NOT_FOUND)
            return

        if not self.require_token():
            return

        self.server.touch_activity()
        try:
            self.handle_api_get(path, parse_qs(parsed.query))
        except (OSError, sqlite3.Error, StoreError) as error:
            message = error.payload["message"] if isinstance(error, StoreError) else str(error)
            self.send_json({"error": message}, HTTPStatus.BAD_REQUEST)

    def do_POST(self):
        parsed = urlparse(self.path)
        if not parsed.path.startswith("/api/"):
            self.send_json({"error": "Ruta no encontrada."}, HTTPStatus.NOT_FOUND)
            return
        if not self.require_token():
            return
        if parsed.path == "/api/closing":
            self.server.mark_closing()
            self.send_json({"ok": True})
            return
        self.server.touch_activity()
        if parsed.path == "/api/ping":
            self.send_json({"ok": True})
            return
        try:
            body = self.read_json()
            self.handle_api_post(parsed.path, body)
        except (OSError, sqlite3.Error, StoreError) as error:
            message = error.payload["message"] if isinstance(error, StoreError) else str(error)
            self.send_json({"error": message}, HTTPStatus.BAD_REQUEST)

    def do_DELETE(self):
        parsed = urlparse(self.path)
        if not parsed.path.startswith("/api/"):
            self.send_json({"error": "Ruta no encontrada."}, HTTPStatus.NOT_FOUND)
            return
        if not self.require_token():
            return
        self.server.touch_activity()
        try:
            self.handle_api_delete(parsed.path)
        except (OSError, sqlite3.Error, StoreError) as error:
            message = error.payload["message"] if isinstance(error, StoreError) else str(error)
            self.send_json({"error": message}, HTTPStatus.BAD_REQUEST)

    def handle_api_get(self, path, query):
        projects = self.server.projects
        skills = self.server.skills

        if path == "/api/state":
            active = []
            for row in projects.list():
                try:
                    note_count = projects.store_for(row["id"]).count(False)
                except (OSError, sqlite3.Error, StoreError):
                    note_count = 0
                active.append({**row, "note_count": note_count})
            self.send_json({
                "data_dir": str(projects.root),
                "language": load_language(projects.root),
                "projects": active,
                "trash": projects.trash(),
                "skill_count": skills.list()["count"],
                "mcp_config": build_mcp_config(projects.root),
            })
            return

        if path == "/api/skills":
            self.send_json(skills.list())
            return

        if path.startswith("/api/skills/"):
            skill_id = unquote(path.removeprefix("/api/skills/"))
            self.send_json(skills.read(skill_id))
            return

        parts = [unquote(part) for part in path.strip("/").split("/")]
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "projects":
            project_id, resource = parts[2], parts[3]
            if resource == "notes":
                include_history = query.get("history", ["0"])[0] == "1"
                store = projects.store_for(project_id)
                notes = store.browse(include_history)
                inferred = []
                for item in notes:
                    inferred.extend(item.get("lines") or [item["topic"].split("/", 1)[0]])
                lines = projects.ensure_lines(project_id, inferred, strict=False) if inferred else projects.lines(project_id)
                self.send_json({"notes": notes, "lines": lines})
                return
            if resource == "note":
                note_id = query.get("id", [""])[0]
                self.send_json(projects.store_for(project_id).read(note_id))
                return
            if resource == "sessions":
                self.send_json({"sessions": projects.sessions(project_id)})
                return
            if resource == "lines":
                self.send_json({"lines": projects.lines(project_id)})
                return
            if resource == "integrations":
                proj = projects.get(project_id)
                if proj is None or proj.get("trashed_at"):
                    raise StoreError("unknown_project", "Selecciona un proyecto activo.")
                self.send_json(inspect_integrations(proj.get("workspace_path")))
                return

        self.send_json({"error": "Recurso no encontrado."}, HTTPStatus.NOT_FOUND)

    def handle_api_post(self, path, body):
        projects = self.server.projects
        skills = self.server.skills

        if path == "/api/settings":
            lang = save_language(projects.root, body.get("language"))
            self.send_json({"language": lang})
            return

        if path == "/api/projects":
            workspace = str(body.get("workspace_path", "") or "").strip() or None
            project_id = projects.create(body.get("name", ""), workspace_path=workspace)
            self.send_json({"id": project_id}, HTTPStatus.CREATED)
            return

        if path == "/api/skills":
            title = str(body.get("title", "")).strip()
            skill_id = str(body.get("id", "")).strip() or slugify(title)
            description = str(body.get("description", "")).strip()
            content = str(body.get("content", "")).strip()
            tags = body.get("tags") or []
            result = skills.save(skill_id, title, description, content, tags=tags)
            self.send_json(result, HTTPStatus.CREATED)
            return

        if path == "/api/skills/open-folder":
            skill_id = str(body.get("id", "")).strip()
            target = skills.skill_dir(skill_id) if skill_id else skills.directory
            target.mkdir(parents=True, exist_ok=True)
            if hasattr(os, "startfile"):
                os.startfile(str(target))
            self.send_json({"opened": str(target)})
            return

        parts = [unquote(part) for part in path.strip("/").split("/")]
        if len(parts) >= 4 and parts[0] == "api" and parts[1] == "projects":
            project_id = parts[2]
            action = parts[3]
            if action == "trash" and len(parts) == 4:
                projects.move_to_trash(project_id)
                self.send_json({"trashed": project_id})
                return
            if action == "restore" and len(parts) == 4:
                projects.restore(project_id)
                self.send_json({"restored": project_id})
                return
            if action == "pause" and len(parts) == 4:
                projects.set_paused(project_id, bool(body.get("paused")))
                self.send_json({"ok": True})
                return
            if action == "workspace" and len(parts) == 4:
                workspace = str(body.get("workspace_path", "") or "").strip() or None
                projects.set_workspace(project_id, workspace)
                self.send_json({"ok": True})
                return
            if action == "open-folder" and len(parts) == 4:
                store = projects.store_for(project_id)
                target = store.notes
                target.mkdir(parents=True, exist_ok=True)
                if hasattr(os, "startfile"):
                    os.startfile(str(target))
                self.send_json({"opened": str(target)})
                return
            if action == "lines" and len(parts) == 5 and parts[4] == "rename":
                updated = projects.rename_line(
                    project_id,
                    str(body.get("id", "")).strip(),
                    str(body.get("name", "")).strip(),
                )
                self.send_json({"lines": updated})
                return
            if action == "integrations" and len(parts) == 5 and parts[4] == "install":
                proj = projects.get(project_id)
                if proj is None or proj.get("trashed_at"):
                    raise StoreError("unknown_project", "Selecciona un proyecto activo.")
                ws = proj.get("workspace_path")
                target = str(body.get("target", "all") or "all").strip().lower()
                active_lang = load_language(projects.root)
                if target == "rules":
                    install_agent_rules(ws, lang=active_lang)
                elif target == "hooks":
                    install_claude_stop_hook(ws, lang=active_lang)
                    install_git_hook(ws, lang=active_lang)
                else:
                    install_all(ws, lang=active_lang)
                self.send_json(inspect_integrations(ws))
                return
            if action == "open-file" and len(parts) == 4:
                raw_target = str(body.get("path", "") or "").strip()
                clean_target = raw_target.split("#", 1)[0].strip()
                if not clean_target:
                    raise StoreError("invalid_path", "Indica una ruta de archivo válida.")
                proj = projects.get(project_id)
                if proj is None or proj.get("trashed_at"):
                    raise StoreError("unknown_project", "Selecciona un proyecto activo.")
                store = projects.store_for(project_id)
                roots = [store.notes.resolve()]
                if proj.get("workspace_path"):
                    roots.append(Path(proj["workspace_path"]).resolve())
                candidate = Path(clean_target)
                resolved = None
                if candidate.is_absolute():
                    check = candidate.resolve()
                    if any(check.is_relative_to(root) for root in roots):
                        resolved = check
                else:
                    # Try workspace root first (for source files), then notes dir (for rel_path .md)
                    for root in reversed(roots):
                        check = (root / candidate).resolve()
                        if check.is_relative_to(root) and check.exists():
                            resolved = check
                            break
                if resolved is None or not resolved.exists():
                    raise StoreError("file_not_found", f"No se encontró el archivo dentro del proyecto: {clean_target}")
                if hasattr(os, "startfile"):
                    os.startfile(str(resolved))
                self.send_json({"opened": str(resolved)})
                return

        self.send_json({"error": "Operación no encontrada."}, HTTPStatus.NOT_FOUND)

    def handle_api_delete(self, path):
        if path.startswith("/api/skills/"):
            skill_id = unquote(path.removeprefix("/api/skills/"))
            self.server.skills.delete(skill_id)
            self.send_json({"deleted": skill_id})
            return
        self.send_json({"error": "Recurso no encontrado."}, HTTPStatus.NOT_FOUND)


def launch_window(url, data_dir):
    browser = find_app_browser()
    if browser:
        profile = Path(data_dir).resolve() / ".ui-profile"
        profile.mkdir(parents=True, exist_ok=True)
        return subprocess.Popen([
            str(browser),
            f"--app={url}",
            "--window-size=1260,800",
            f"--user-data-dir={profile}",
            "--no-first-run",
            "--no-default-browser-check",
        ])
    webbrowser.open(url)
    return None


def wait_for_window(server, proc, *, poll_interval=0.5, startup_timeout=20.0,
                    idle_timeout=90.0, close_grace=4.0):
    while True:
        proc_exited = proc is None or proc.poll() is not None
        if server.should_shutdown(
            proc_exited,
            startup_timeout=startup_timeout,
            idle_timeout=idle_timeout,
            close_grace=close_grace,
        ):
            return
        time.sleep(poll_interval)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=default_data_dir(APP_DIR))
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()

    projects = Projects(args.data_dir)
    server = DesktopServer(("127.0.0.1", args.port), projects)
    port = server.server_address[1]
    url = f"http://127.0.0.1:{port}/"

    if args.no_browser:
        print(f"Memento escuchando en {url}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
        return

    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    proc = launch_window(url, projects.root)
    try:
        wait_for_window(server, proc)
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
