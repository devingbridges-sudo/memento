"""Markdown revisions and a rebuildable, project-scoped search index."""

import json
import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile


SLUG = r"[a-z0-9]+(?:-[a-z0-9]+)*"
TOPIC = re.compile(rf"{SLUG}(?:/{SLUG})*")
KINDS = ("decision", "restriction", "solution", "handoff", "reference")
STATUSES = ("confirmed", "hypothesis")
BRIEF_BYTES = 1200
METADATA = (
    "title", "summary", "points", "sources", "kind", "status",
    "recorded_at", "effective_from", "previous", "previous_note",
)
OPTIONAL_METADATA = ("author", "lines")


class StoreError(ValueError):
    def __init__(self, code, message, **details):
        super().__init__(message)
        self.payload = {"error": code, "message": message, **details}


def compact_json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def parse_date(value):
    if value is None:
        return date.today().isoformat()
    try:
        parsed = date.fromisoformat(value)
        if parsed.isoformat() == value:
            return value
    except (ValueError, TypeError):
        pass
    raise StoreError("invalid_date", "Usa una fecha YYYY-MM-DD.")


def field(value, name, maximum, multiline=False):
    value = value.strip()
    if not value or len(value) > maximum or (not multiline and len(value.splitlines()) != 1):
        raise StoreError("invalid_field", f"{name} requiere texto de hasta {maximum} caracteres.")
    return value


def values(items, name, minimum, maximum, length):
    if not minimum <= len(items) <= maximum:
        raise StoreError("invalid_field", f"{name} requiere entre {minimum} y {maximum} elementos.")
    return [field(item, name, length) for item in items]


def note_id(topic, revision):
    return f"{topic}@{revision}"


class Store:
    def __init__(self, root, project, *, notes_dir=None):
        if len(project) > 60 or not re.fullmatch(SLUG, project):
            raise StoreError("invalid_project", "Usa un identificador como mi-proyecto.")
        self.project = project
        root = Path(root).resolve()
        self.directory = root / f"project-{project}"
        self.directory.mkdir(parents=True, exist_ok=True)
        if notes_dir is not None:
            self.notes = Path(notes_dir).resolve()
        else:
            self.notes = self.directory / "notes"
            if self.notes.resolve() != self.notes:
                raise StoreError("invalid_path", "La carpeta de notas debe estar dentro del almacén.")
        self.notes.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def transaction(self):
        db = sqlite3.connect(self.directory / "index.sqlite3", timeout=10)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA busy_timeout = 10000")
            db.execute("PRAGMA journal_mode = WAL")
            db.execute("BEGIN IMMEDIATE")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(notes)")}
            if columns and "recorded" not in columns:
                db.execute("DROP TABLE IF EXISTS lookup")
                db.execute("DROP TABLE IF EXISTS notes")
            db.execute("""
                CREATE TABLE IF NOT EXISTS notes (
                    id INTEGER PRIMARY KEY,
                    path TEXT UNIQUE NOT NULL,
                    stamp TEXT NOT NULL,
                    topic TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    metadata TEXT NOT NULL,
                    effective TEXT NOT NULL,
                    recorded TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    UNIQUE (topic, revision)
                )
            """)
            db.execute("""
                CREATE VIRTUAL TABLE IF NOT EXISTS lookup USING fts5(
                    title, summary, points, body, tokenize='unicode61 remove_diacritics 2'
                )
            """)
            self.refresh(db)
            yield db
            db.commit()
        finally:
            db.close()

    def read_file(self, path):
        try:
            _, header, content = path.read_text(encoding="utf-8-sig").split("---\n", 2)
            metadata = dict(line.split(": ", 1) for line in header.splitlines())
            note = {key: json.loads(metadata[key]) for key in METADATA}
            for key in OPTIONAL_METADATA:
                if key in metadata:
                    note[key] = json.loads(metadata[key])
            parse_date(note["effective_from"])
        except (ValueError, KeyError) as error:
            raise StoreError("invalid_note", f"Revisa el encabezado Markdown de {path.name}.") from error
        return note, content.strip()

    def refresh(self, db):
        indexed = {row["path"]: row for row in db.execute("SELECT id, path, stamp FROM notes")}
        for path in sorted(self.notes.glob("topic-*/*.md")):
            match = re.fullmatch(r"revision-([1-9][0-9]*)\.md", path.name)
            topic = path.parent.name.removeprefix("topic-").replace("~", "/")
            if not match or not TOPIC.fullmatch(topic) or path.resolve() != path:
                continue
            relative = path.relative_to(self.notes).as_posix()
            stat = path.stat()
            stamp = f"{stat.st_mtime_ns}:{stat.st_size}"
            row = indexed.pop(relative, None)
            if row and row["stamp"] == stamp:
                continue
            metadata, body = self.read_file(path)
            if row:
                self.remove_index_entry(db, row["id"])
            self.index(db, relative, stamp, topic, int(match[1]), metadata, body)
        for row in indexed.values():
            self.remove_index_entry(db, row["id"])

    @staticmethod
    def remove_index_entry(db, row_id):
        db.execute("DELETE FROM lookup WHERE rowid = ?", (row_id,))
        db.execute("DELETE FROM notes WHERE id = ?", (row_id,))

    @staticmethod
    def index(db, relative, stamp, topic, revision, metadata, body):
        cursor = db.execute("""
            INSERT INTO notes(path, stamp, topic, revision, metadata, effective, recorded, kind)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (relative, stamp, topic, revision, compact_json(metadata),
              metadata["effective_from"], metadata["recorded_at"], metadata["kind"]))
        db.execute("INSERT INTO lookup(rowid, title, summary, points, body) VALUES (?, ?, ?, ?, ?)",
                   (cursor.lastrowid, metadata["title"], metadata["summary"],
                    " ".join(metadata["points"]), body))

    def write_note(self, topic, previous_revision, metadata, content):
        folder = self.notes / ("topic-" + topic.replace("/", "~"))
        if folder.resolve() != folder:
            raise StoreError("invalid_path", "La carpeta del tema debe estar dentro del almacén.")
        folder.mkdir(exist_ok=True)
        sequence = folder / "sequence.txt"
        watermark = int(sequence.read_text(encoding="ascii")) if sequence.exists() else 0
        revision = max(watermark, previous_revision or 0) + 1
        frontmatter = "\n".join(f"{key}: {compact_json(value)}" for key, value in metadata.items())
        self.atomic_write(sequence, f"{revision}\n")
        self.atomic_write(folder / f"revision-{revision}.md", f"---\n{frontmatter}\n---\n\n{content}\n")
        return revision

    @staticmethod
    def atomic_write(path, content):
        temp = NamedTemporaryFile(mode="w", dir=path.parent, encoding="utf-8", newline="\n",
                                  delete=False)
        temporary = Path(temp.name)
        try:
            with temp:
                temp.write(content)
                temp.flush()
                os.fsync(temp.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)

    def save(self, topic, kind, title, summary, points, content, sources, *,
             status="confirmed", expected_revision=None, previous_note=None, effective_from=None,
             author=None, lines=None):
        if len(topic) > 120 or not TOPIC.fullmatch(topic):
            raise StoreError("invalid_topic", "Usa una clave como exportacion/formato.")
        if kind not in KINDS or status not in STATUSES:
            raise StoreError("invalid_classification", "Tipo o estado desconocido.")
        if expected_revision is not None and expected_revision < 1:
            raise StoreError("invalid_revision", "La revisión debe ser positiva.")
        clean_lines = None
        if lines is not None:
            dedup = []
            for item in values(lines, "lines", 0, 4, 40):
                slug = item.lower()
                if not re.fullmatch(SLUG, slug):
                    raise StoreError("invalid_line", "Cada línea debe usar un slug simple (ej. supabase, mapa, ui).")
                if slug not in dedup:
                    dedup.append(slug)
            clean_lines = dedup
        note = {
            "title": field(title, "title", 100),
            "summary": field(summary, "summary", 210),
            "points": values(points, "points", 2, 4, 120),
            "sources": values(sources or [], "sources", 0, 4, 240),
            "kind": kind,
            "status": status,
        }
        content = field(content, "content", 2400, multiline=True)
        previous_note = field(previous_note, "previous_note", 180) if previous_note is not None else None
        author = field(author, "author", 120) if author is not None else None
        effective = parse_date(effective_from)
        with self.transaction() as db:
            latest = db.execute(
                "SELECT * FROM notes WHERE topic = ? ORDER BY revision DESC LIMIT 1", (topic,)
            ).fetchone()
            previous_revision = latest["revision"] if latest else None
            if latest:
                old, body = self.read_file(self.notes / latest["path"])
                same_lines = clean_lines is None or old.get("lines") == clean_lines
                if (all(old[key] == value for key, value in note.items()) and body == content
                        and same_lines
                        and (effective_from is None or old["effective_from"] == effective)):
                    return self.saved(topic, previous_revision, "unchanged")
            if previous_revision != expected_revision:
                raise StoreError("revision_conflict", "Relee la última revisión antes de guardar.",
                                  latest_id=note_id(topic, previous_revision) if latest else None)
            if latest and not previous_note:
                raise StoreError("previous_note_required", "Describe qué cambió o qué aporta la revisión anterior.")
            if not latest and previous_note:
                raise StoreError("unexpected_previous_note", "Una entrada inicial carece de revisión anterior.")
            note.update(
                recorded_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                effective_from=effective,
                previous=note_id(topic, previous_revision) if latest else None,
                previous_note=previous_note,
            )
            if author is not None:
                note["author"] = author
            if clean_lines:
                note["lines"] = clean_lines
            revision = self.write_note(topic, previous_revision, note, content)
            # The next operation indexes the committed file, including after an interrupted save.
        return self.saved(topic, revision, "saved")

    def saved(self, topic, revision, outcome):
        return {"project": self.project, "id": note_id(topic, revision),
                "revision": revision, "outcome": outcome}

    @staticmethod
    def visible(history):
        if history:
            return "n.effective <= :day"
        return """n.revision = (
            SELECT max(v.revision) FROM notes v WHERE v.topic = n.topic AND v.effective <= :day
        )"""

    def search(self, query="", kind=None, history=False, as_of=None, limit=3, topic=None):
        terms = list(dict.fromkeys(re.findall(r"[^\W_]+", query[:500].lower())))[:16]
        if topic is not None and (len(topic) > 120 or not TOPIC.fullmatch(topic)):
            raise StoreError("invalid_topic", "Usa la clave exacta del tema.")
        if kind is not None and kind not in KINDS:
            raise StoreError("invalid_kind", "Tipo de memoria desconocido.")
        if not 1 <= limit <= 5:
            raise StoreError("invalid_limit", "Usa un límite de 1 a 5 resultados.")
        source = "lookup JOIN notes n ON n.id = lookup.rowid" if terms else "notes n"
        match = "lookup MATCH :query AND" if terms else ""
        rank = "bm25(lookup, 6.0, 4.0, 3.0, 1.0)," if terms and not history else ""
        fts_query = " OR ".join(f'"{term}"*' if len(term) >= 4 else f'"{term}"' for term in terms)
        with self.transaction() as db:
            rows = db.execute(f"""
                SELECT n.* FROM {source}
                WHERE {match} {self.visible(history)}
                  AND (:kind IS NULL OR n.kind = :kind)
                  AND (:topic IS NULL OR n.topic = :topic)
                ORDER BY {rank} n.effective DESC, n.recorded DESC, n.revision DESC, n.topic
                LIMIT :limit
            """, {"query": fts_query,
                  "kind": kind, "day": parse_date(as_of), "limit": limit + 1, "topic": topic}).fetchall()
        return self.brief(rows, limit)

    def context(self):
        day = parse_date(None)
        with self.transaction() as db:
            rows = db.execute(f"""
                SELECT n.* FROM notes n WHERE n.kind = 'handoff' AND {self.visible(False)}
                ORDER BY n.effective DESC, n.recorded DESC, n.revision DESC, n.topic
                LIMIT 4
            """, {"day": day}).fetchall()
            topic_rows = db.execute(f"""
                SELECT n.topic FROM notes n WHERE {self.visible(False)}
                ORDER BY n.effective DESC, n.recorded DESC, n.revision DESC, n.topic
                LIMIT 20
            """, {"day": day}).fetchall()
        result = self.brief(rows, 3)
        topics = [row["topic"] for row in topic_rows]
        if topics:
            result["topics"] = []
            for topic in topics:
                result["topics"].append(topic)
                if len(compact_json(result).encode("utf-8")) > BRIEF_BYTES:
                    result["topics"].pop()
                    result["truncated"] = True
                    break
            if not result["topics"]:
                result.pop("topics")
        return result

    def count(self, history=False):
        """Return count of visible notes without deserializing metadata."""
        with self.transaction() as db:
            row = db.execute(
                f"SELECT COUNT(*) AS total FROM notes n WHERE {self.visible(history)}",
                {"day": parse_date(None)},
            ).fetchone()
        return row["total"]

    def browse(self, history=False):
        """List notes for the desktop. The MCP tools use bounded responses."""
        with self.transaction() as db:
            rows = db.execute(f"""
                SELECT n.* FROM notes n WHERE {self.visible(history)}
                ORDER BY n.effective DESC, n.recorded DESC, n.topic, n.revision DESC
            """, {"day": parse_date(None)}).fetchall()
        results = []
        for row in rows:
            meta = json.loads(row["metadata"])
            if not meta.get("lines"):
                meta["lines"] = [row["topic"].split("/", 1)[0]]
            results.append({
                "id": note_id(row["topic"], row["revision"]),
                "topic": row["topic"],
                "revision": row["revision"],
                "rel_path": row["path"],
                **meta,
            })
        return results

    def brief(self, rows, limit):
        result = {"project": self.project, "results": [], "truncated": False}
        for row in rows:
            note = json.loads(row["metadata"])
            card = {"id": note_id(row["topic"], row["revision"]),
                    "date": note["recorded_at"][:10], "kind": note["kind"], "status": note["status"],
                    "title": note["title"], "summary": note["summary"], "points": note["points"]}
            if card["date"] != note["effective_from"]:
                card["effective_from"] = note["effective_from"]
            if note.get("author"):
                card["author"] = note["author"]
            result["results"].append(card)
            if len(result["results"]) > limit or len(compact_json(result).encode("utf-8")) > BRIEF_BYTES:
                result["results"].pop()
                result["truncated"] = True
                if not result["results"]:
                    card["points"] = []
                    card["summary"] = card["summary"][:100]
                    result["results"].append(card)
                break
        return result

    def read(self, identifier):
        topic, _, revision = identifier.rpartition("@")
        if not TOPIC.fullmatch(topic) or not re.fullmatch(r"[1-9][0-9]{0,8}", revision):
            raise StoreError("invalid_id", "Usa el identificador exacto devuelto por la búsqueda.")
        with self.transaction() as db:
            row = db.execute("""
                SELECT n.*, (SELECT max(v.revision) FROM notes v
                             WHERE v.topic = n.topic AND v.effective <= :day) AS current_revision
                FROM notes n WHERE n.topic = :topic AND n.revision = :revision
            """, {"day": parse_date(None), "topic": topic, "revision": int(revision)}).fetchone()
            if row is None:
                raise StoreError("not_found", "Entrada ausente en este proyecto.")
            metadata, content = self.read_file(self.notes / row["path"])
        return {"project": self.project, "id": identifier, "path": str(self.notes / row["path"]),
                "current_id": note_id(topic, row["current_revision"]) if row["current_revision"] else None,
                **metadata, "content": content}
