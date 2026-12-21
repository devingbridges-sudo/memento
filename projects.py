"""Local projects with automatic workspace discovery and hybrid storage."""

import os
import re
import secrets
import sqlite3
import unicodedata
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from store import SLUG, Store, StoreError, field


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def default_data_dir(base_dir):
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        return Path(local_app_data) / "memento"
    return Path(base_dir).resolve() / "data"


def normalize_workspace(workspace_path):
    if not workspace_path or not str(workspace_path).strip():
        raise StoreError("invalid_workspace", "Indica una ruta de carpeta válida.")
    folder = Path(str(workspace_path).strip()).expanduser().resolve()
    if not folder.is_dir():
        raise StoreError("workspace_not_found", f"La carpeta no existe: {folder}")
    return folder


def workspace_key(path_value):
    return os.path.normcase(str(Path(path_value).resolve()))


def is_same_or_subpath(child, parent):
    child_norm = Path(workspace_key(child))
    parent_norm = Path(workspace_key(parent))
    return child_norm == parent_norm or child_norm.is_relative_to(parent_norm)


MAX_PROJECT_LINES = 6
LINE_PALETTE = (
    "#D97757",  # Terracotta Signal
    "#A4C666",  # Olive Phosphor
    "#E0A854",  # Amber Relay
    "#62B0A6",  # Mineral Teal
    "#9CA3AE",  # Slate Silver
    "#C98BB9",  # Muted Plum
)


def humanize_slug(slug):
    return slug.replace("-", " ").strip().capitalize()[:40]


def slugify_project(name):
    ascii_name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_name.lower()).strip("-")[:60].rstrip("-")
    return slug or f"proyecto-{secrets.token_hex(4)}"


class Projects:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.database = self.root / "projects.sqlite3"
        with self.transaction() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS projects (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    workspace_path TEXT,
                    paused INTEGER NOT NULL DEFAULT 0,
                    trashed_at TEXT
                )
            """)
            cols = {row["name"] for row in db.execute("PRAGMA table_info(projects)")}
            if "trashed_at" not in cols:
                db.execute("ALTER TABLE projects ADD COLUMN trashed_at TEXT")
            if "workspace_path" not in cols:
                db.execute("ALTER TABLE projects ADD COLUMN workspace_path TEXT")
            if "paused" not in cols:
                db.execute("ALTER TABLE projects ADD COLUMN paused INTEGER NOT NULL DEFAULT 0")
            db.execute("""
                CREATE TABLE IF NOT EXISTS sessions (
                    project TEXT NOT NULL REFERENCES projects(id),
                    client TEXT NOT NULL,
                    last_used TEXT NOT NULL,
                    writes INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (project, client)
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS chat_sessions (
                    id TEXT PRIMARY KEY,
                    project TEXT NOT NULL REFERENCES projects(id),
                    client TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    last_used TEXT NOT NULL,
                    writes INTEGER NOT NULL DEFAULT 0
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS project_lines (
                    project TEXT NOT NULL REFERENCES projects(id),
                    id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    color TEXT NOT NULL,
                    position INTEGER NOT NULL,
                    PRIMARY KEY (project, id)
                )
            """)
            for directory in self.root.glob("project-*"):
                project = directory.name.removeprefix("project-")
                if (len(project) <= 60 and re.fullmatch(SLUG, project)
                        and (directory / "notes").is_dir() and directory.resolve() == directory):
                    db.execute("INSERT OR IGNORE INTO projects (id, name) VALUES (?, ?)",
                               (project, project))

    @contextmanager
    def transaction(self):
        db = sqlite3.connect(self.database, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA busy_timeout = 10000")
            db.execute("PRAGMA journal_mode = WAL")
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        finally:
            db.close()

    def list(self):
        with self.transaction() as db:
            return [dict(row) for row in db.execute("""
                SELECT id, name, workspace_path, paused
                FROM projects
                WHERE trashed_at IS NULL
                ORDER BY name COLLATE NOCASE
            """)]

    def trash(self):
        with self.transaction() as db:
            return [dict(row) for row in db.execute("""
                SELECT id, name, workspace_path, trashed_at
                FROM projects
                WHERE trashed_at IS NOT NULL
                ORDER BY trashed_at DESC, name COLLATE NOCASE
            """)]

    def get(self, project_id):
        with self.transaction() as db:
            row = db.execute(
                "SELECT id, name, workspace_path, paused, trashed_at FROM projects WHERE id = ?",
                (project_id,),
            ).fetchone()
            return dict(row) if row else None

    def move_to_trash(self, project):
        with self.transaction() as db:
            self.require_active(db, project)
            db.execute("UPDATE projects SET trashed_at = ? WHERE id = ?", (now(), project))

    def restore(self, project):
        with self.transaction() as db:
            result = db.execute("""
                UPDATE projects SET trashed_at = NULL WHERE id = ? AND trashed_at IS NOT NULL
            """, (project,))
            if result.rowcount != 1:
                raise StoreError("not_in_trash", "El proyecto no está en la papelera.")

    def set_paused(self, project, paused):
        with self.transaction() as db:
            self.require_active(db, project)
            db.execute("UPDATE projects SET paused = ? WHERE id = ?", (int(bool(paused)), project))

    def set_workspace(self, project, workspace_path):
        resolved = str(normalize_workspace(workspace_path)) if workspace_path else None
        with self.transaction() as db:
            self.require_active(db, project)
            if resolved:
                target_key = workspace_key(resolved)
                for row in db.execute(
                    "SELECT id, workspace_path FROM projects WHERE workspace_path IS NOT NULL AND id != ?",
                    (project,),
                ):
                    if workspace_key(row["workspace_path"]) == target_key:
                        raise StoreError("workspace_in_use",
                                         f"Esa carpeta ya pertenece al proyecto '{row['id']}'.")
            db.execute("UPDATE projects SET workspace_path = ? WHERE id = ?", (resolved, project))
        if resolved:
            Store(self.root, project, notes_dir=Path(resolved) / ".memento" / "notes")

    @staticmethod
    def require_active(db, project):
        row = db.execute(
            "SELECT id, name, workspace_path, paused, trashed_at FROM projects WHERE id = ?",
            (project,),
        ).fetchone()
        if row is None:
            raise StoreError("unknown_project", "Selecciona un proyecto registrado.")
        if row["trashed_at"]:
            raise StoreError("project_trashed", "El proyecto está en la papelera.")
        return row

    @contextmanager
    def direct_access(self, project):
        with self.transaction() as db:
            self.require_active(db, project)
            yield

    def create(self, name, workspace_path=None):
        name = field(name, "Nombre del proyecto", 70)
        resolved = str(normalize_workspace(workspace_path)) if workspace_path else None
        project = slugify_project(name)
        try:
            with self.transaction() as db:
                if resolved:
                    target_key = workspace_key(resolved)
                    for row in db.execute(
                        "SELECT id, workspace_path FROM projects WHERE workspace_path IS NOT NULL"
                    ):
                        if workspace_key(row["workspace_path"]) == target_key:
                            raise StoreError("workspace_in_use",
                                             f"Esa carpeta ya pertenece al proyecto '{row['id']}'.")
                db.execute(
                    "INSERT INTO projects (id, name, workspace_path) VALUES (?, ?, ?)",
                    (project, name, resolved),
                )
        except sqlite3.IntegrityError as error:
            raise StoreError("project_exists", "Ya hay un proyecto con ese nombre. Revisa también la papelera.") from error
        notes_dir = Path(resolved) / ".memento" / "notes" if resolved else None
        Store(self.root, project, notes_dir=notes_dir)
        return project

    @staticmethod
    def _find_workspace_match(db, folder):
        target_key = workspace_key(folder)
        best_ancestor = None
        best_depth = -1
        for row in db.execute(
            "SELECT id, name, workspace_path, paused, trashed_at FROM projects WHERE workspace_path IS NOT NULL"
        ):
            existing = row["workspace_path"]
            if workspace_key(existing) == target_key:
                return row
            if not row["trashed_at"] and is_same_or_subpath(folder, existing):
                depth = len(Path(workspace_key(existing)).parts)
                if depth > best_depth:
                    best_ancestor = row
                    best_depth = depth
        return best_ancestor

    @staticmethod
    def _create_chat_session(db, project_id, client):
        stamp = now()
        for _ in range(16):
            session_id = f"s-{secrets.token_hex(4)}"
            if not db.execute("SELECT 1 FROM chat_sessions WHERE id = ?", (session_id,)).fetchone():
                db.execute(
                    "INSERT INTO chat_sessions (id, project, client, created_at, last_used, writes) "
                    "VALUES (?, ?, ?, ?, ?, 0)",
                    (session_id, project_id, client, stamp, stamp),
                )
                return session_id
        raise StoreError("session_error", "No se pudo generar una llave de sesión única.")

    def open_workspace(self, workspace_path, *, client="Agente", name=None, create_session=True):
        folder = normalize_workspace(workspace_path)
        clean_client = field(client or "Agente", "Aplicación", 60)
        created = False
        session_id = None
        with self.transaction() as db:
            matched = self._find_workspace_match(db, folder)
            if matched is not None:
                if matched["trashed_at"]:
                    raise StoreError("project_trashed", "El proyecto de esta carpeta está en la papelera.")
                project_id = matched["id"]
                project_name = matched["name"]
                project_workspace = Path(matched["workspace_path"]).resolve()
                paused = bool(matched["paused"])
            else:
                project_name = field(name or folder.name or "Proyecto", "Nombre del proyecto", 70)
                base_slug = slugify_project(project_name)
                project_id = base_slug
                suffix = 2
                while db.execute("SELECT 1 FROM projects WHERE id = ?", (project_id,)).fetchone():
                    tail = f"-{suffix}"
                    project_id = base_slug[:60 - len(tail)].rstrip("-") + tail
                    suffix += 1
                db.execute(
                    "INSERT INTO projects (id, name, workspace_path) VALUES (?, ?, ?)",
                    (project_id, project_name, str(folder)),
                )
                project_workspace = folder
                paused = False
                created = True
            self._touch_session(db, project_id, clean_client, wrote=False)
            if create_session:
                session_id = self._create_chat_session(db, project_id, clean_client)
        notes_dir = project_workspace / ".memento" / "notes"
        Store(self.root, project_id, notes_dir=notes_dir)
        result = {
            "id": project_id,
            "name": project_name,
            "workspace_path": str(project_workspace),
            "notes_dir": str(notes_dir),
            "paused": paused,
            "created": created,
        }
        if session_id:
            result["session_id"] = session_id
        return result

    def open_by_id(self, project_ref, *, client="Agente", create_session=True):
        ref = field(project_ref, "Proyecto", 70)
        clean_client = field(client or "Agente", "Aplicación", 60)
        with self.transaction() as db:
            row = db.execute(
                "SELECT id, name, workspace_path, paused, trashed_at FROM projects WHERE id = ? OR LOWER(name) = LOWER(?)",
                (ref, ref),
            ).fetchone()
            if row is None:
                raise StoreError("unknown_project", f"No existe el proyecto '{ref}'. Usa list_projects o indica workspace_path.")
            if row["trashed_at"]:
                raise StoreError("project_trashed", "El proyecto está en la papelera.")
            self._touch_session(db, row["id"], clean_client, wrote=False)
            session_id = self._create_chat_session(db, row["id"], clean_client) if create_session else None
            notes_dir = str(Path(row["workspace_path"]) / ".memento" / "notes") if row["workspace_path"] else str(self.root / f"project-{row['id']}" / "notes")
            result = {
                "id": row["id"],
                "name": row["name"],
                "workspace_path": row["workspace_path"],
                "notes_dir": notes_dir,
                "paused": bool(row["paused"]),
                "created": False,
            }
            if session_id:
                result["session_id"] = session_id
            return result

    def resolve_session(self, session_id, *, workspace_path=None, project=None, client=None):
        clean_id = field(str(session_id or ""), "Sesión", 64)
        with self.transaction() as db:
            row = db.execute(
                """
                SELECT cs.id, cs.project, cs.client, p.name, p.workspace_path, p.trashed_at
                FROM chat_sessions cs
                JOIN projects p ON p.id = cs.project
                WHERE cs.id = ?
                """,
                (clean_id,),
            ).fetchone()
            if row is None:
                raise StoreError(
                    "invalid_session",
                    f"La llave de sesión '{clean_id}' no existe. Llama open_project(workspace_path=...) para obtener una nueva.",
                )
            if row["trashed_at"]:
                raise StoreError("project_trashed", "El proyecto está en la papelera.")
        if workspace_path:
            folder = normalize_workspace(workspace_path)
            if row["workspace_path"] and not is_same_or_subpath(folder, row["workspace_path"]):
                raise StoreError(
                    "workspace_mismatch",
                    f"La sesión '{clean_id}' pertenece a '{row['project']}' ({row['workspace_path']}), no a '{folder}'. Llama open_project con tu carpeta actual.",
                )
        if project:
            ref = field(project, "Proyecto", 70)
            if ref != row["project"] and ref.lower() != row["name"].lower():
                raise StoreError(
                    "project_mismatch",
                    f"La sesión '{clean_id}' pertenece a '{row['project']}', no a '{ref}'.",
                )
        chosen_client = (client or row["client"] or "Agent").strip() or "Agent"
        return {
            "session_id": row["id"],
            "project": row["project"],
            "client": chosen_client,
        }

    @staticmethod
    def _touch_session(db, project_id, client, *, wrote=False):
        db.execute("""
            INSERT INTO sessions (project, client, last_used, writes)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(project, client) DO UPDATE SET
                last_used = excluded.last_used,
                writes = sessions.writes + excluded.writes
        """, (project_id, client, now(), 1 if wrote else 0))

    def record_activity(self, project_id, client, *, wrote=False, session_id=None):
        clean_client = field(client or "Agente", "Aplicación", 60)
        with self.transaction() as db:
            self.require_active(db, project_id)
            self._touch_session(db, project_id, clean_client, wrote=wrote)
            if session_id:
                db.execute(
                    "UPDATE chat_sessions SET last_used = ?, writes = writes + ? WHERE id = ? AND project = ?",
                    (now(), 1 if wrote else 0, session_id, project_id),
                )

    def sessions(self, project_id):
        with self.transaction() as db:
            self.require_active(db, project_id)
            return [dict(row) for row in db.execute(
                "SELECT client, last_used, writes FROM sessions WHERE project = ? ORDER BY last_used DESC",
                (project_id,),
            )]

    def lines(self, project_id):
        with self.transaction() as db:
            self.require_active(db, project_id)
            rows = [dict(row) for row in db.execute(
                "SELECT id, name, color, position FROM project_lines WHERE project = ? ORDER BY position, id",
                (project_id,),
            )]
        for idx, row in enumerate(rows, start=1):
            row["code"] = f"L{idx}"
        return rows

    def check_lines_limit(self, project_id, line_ids):
        clean = []
        for raw in line_ids or []:
            slug = str(raw).strip().lower()
            if slug and len(slug) <= 40 and re.fullmatch(SLUG, slug) and slug not in clean:
                clean.append(slug)
        with self.transaction() as db:
            self.require_active(db, project_id)
            existing = {row["id"] for row in db.execute(
                "SELECT id FROM project_lines WHERE project = ?", (project_id,)
            )}
        combined = existing.union(clean)
        if len(combined) > MAX_PROJECT_LINES:
            names = ", ".join(sorted(existing))
            raise StoreError(
                "line_limit_reached",
                f"Este proyecto ya tiene el máximo de {MAX_PROJECT_LINES} piezas ({names}). Reutiliza una existente en `lines`.",
            )
        return clean

    def ensure_lines(self, project_id, line_ids, *, strict=False):
        clean = []
        for raw in line_ids or []:
            slug = str(raw).strip().lower()
            if not slug or len(slug) > 40 or not re.fullmatch(SLUG, slug):
                continue
            if slug not in clean:
                clean.append(slug)
        if not clean:
            return self.lines(project_id)
        with self.transaction() as db:
            self.require_active(db, project_id)
            existing = {
                row["id"]: dict(row) for row in db.execute(
                    "SELECT id, name, color, position FROM project_lines WHERE project = ? ORDER BY position, id",
                    (project_id,),
                )
            }
            next_pos = max((row["position"] for row in existing.values()), default=0) + 1
            for slug in clean:
                if slug in existing:
                    continue
                if len(existing) >= MAX_PROJECT_LINES:
                    if strict:
                        names = ", ".join(existing.keys())
                        raise StoreError(
                            "line_limit_reached",
                            f"Este proyecto ya tiene el máximo de {MAX_PROJECT_LINES} piezas ({names}). Reutiliza una existente en `lines`.",
                        )
                    continue
                color = LINE_PALETTE[(next_pos - 1) % len(LINE_PALETTE)]
                db.execute(
                    "INSERT INTO project_lines (project, id, name, color, position) VALUES (?, ?, ?, ?, ?)",
                    (project_id, slug, humanize_slug(slug), color, next_pos),
                )
                existing[slug] = {"id": slug, "name": humanize_slug(slug), "color": color, "position": next_pos}
                next_pos += 1
        return self.lines(project_id)

    def rename_line(self, project_id, line_id, name):
        clean_name = field(name, "Nombre de la pieza", 40)
        with self.transaction() as db:
            self.require_active(db, project_id)
            result = db.execute(
                "UPDATE project_lines SET name = ? WHERE project = ? AND id = ?",
                (clean_name, project_id, line_id),
            )
            if result.rowcount != 1:
                raise StoreError("unknown_line", "La pieza indicada no existe en este proyecto.")
        return self.lines(project_id)

    def store_for(self, project_id, *, write=False):
        with self.transaction() as db:
            row = self.require_active(db, project_id)
            if write and row["paused"]:
                raise StoreError("project_paused", "Las escrituras están pausadas para este proyecto en Memento.")
            workspace = row["workspace_path"]
        notes_dir = Path(workspace) / ".memento" / "notes" if workspace else None
        return Store(self.root, project_id, notes_dir=notes_dir)
