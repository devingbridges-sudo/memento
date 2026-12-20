"""Global reusable skills stored as Markdown files."""

import json
import re
import shutil
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

from store import SLUG, Store, StoreError, compact_json, field, values


SKILL_METADATA = ("title", "description", "tags", "updated_at")
MAX_SKILL_CONTENT = 24000


def normalize(value):
    return "".join(char for char in unicodedata.normalize("NFKD", value.casefold())
                   if not unicodedata.combining(char))


def slugify(value):
    ascii_name = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]+", "-", ascii_name.lower()).strip("-")[:60].rstrip("-")


class SkillStore:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.directory = self.root / "skills"
        if self.directory.resolve() != self.directory:
            raise StoreError("invalid_path", "La carpeta de skills debe estar dentro del almacén.")
        self.directory.mkdir(parents=True, exist_ok=True)

    def skill_dir(self, skill_id):
        if not skill_id or len(skill_id) > 60 or not re.fullmatch(SLUG, skill_id):
            raise StoreError("invalid_skill", "Usa un identificador como protocolo-diseno.")
        folder = self.directory / skill_id
        if folder.resolve() != folder:
            raise StoreError("invalid_path", "La carpeta de la skill debe estar dentro del almacén.")
        return folder

    @staticmethod
    def read_file(path):
        try:
            _, header, content = path.read_text(encoding="utf-8-sig").split("---\n", 2)
            metadata = dict(line.split(": ", 1) for line in header.splitlines())
            skill = {key: json.loads(metadata[key]) for key in SKILL_METADATA}
        except (ValueError, KeyError) as error:
            raise StoreError("invalid_skill", f"Revisa el encabezado Markdown de {path.parent.name}/SKILL.md.") from error
        return skill, content.strip()

    def list(self, query="", tag=None):
        terms = normalize(query[:500]).split()[:16]
        wanted_tag = normalize(tag) if tag else None
        skills = []
        for path in sorted(self.directory.glob("*/SKILL.md")):
            skill_id = path.parent.name
            if len(skill_id) > 60 or not re.fullmatch(SLUG, skill_id) or path.resolve() != path:
                continue
            try:
                metadata, _ = self.read_file(path)
            except StoreError:
                continue
            tags = metadata["tags"]
            if wanted_tag and not any(normalize(item) == wanted_tag for item in tags):
                continue
            haystack = normalize(" ".join([skill_id, metadata["title"], metadata["description"], *tags]))
            if terms and not all(term in haystack for term in terms):
                continue
            skills.append({
                "id": skill_id,
                "title": metadata["title"],
                "description": metadata["description"],
                "tags": tags,
                "updated_at": metadata["updated_at"],
            })
        skills.sort(key=lambda item: (item["updated_at"], item["id"]), reverse=True)
        return {"skills": skills, "count": len(skills)}

    def read(self, skill_id):
        folder = self.skill_dir(skill_id)
        path = folder / "SKILL.md"
        if not path.is_file():
            raise StoreError("not_found", "Skill ausente en la biblioteca.")
        metadata, content = self.read_file(path)
        refs_dir = folder / "references"
        references = []
        if refs_dir.is_dir():
            references = sorted(
                str(item.relative_to(folder).as_posix())
                for item in refs_dir.rglob("*")
                if item.is_file() and item.resolve() == item
            )
        return {
            "id": skill_id,
            "path": str(path),
            "folder": str(folder),
            **metadata,
            "references": references,
            "content": content,
        }

    def save(self, skill_id, title, description, content, tags=None):
        folder = self.skill_dir(skill_id)
        title = field(title, "title", 100)
        description = field(description, "description", 240)
        content = field(content, "content", MAX_SKILL_CONTENT, multiline=True)
        clean_tags = values(tags or [], "tags", 0, 8, 40)
        folder.mkdir(parents=True, exist_ok=True)
        metadata = {
            "title": title,
            "description": description,
            "tags": clean_tags,
            "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        frontmatter = "\n".join(f"{key}: {compact_json(value)}" for key, value in metadata.items())
        Store.atomic_write(folder / "SKILL.md", f"---\n{frontmatter}\n---\n\n{content}\n")
        return {"id": skill_id, "outcome": "saved", "updated_at": metadata["updated_at"]}

    def delete(self, skill_id):
        folder = self.skill_dir(skill_id)
        if not (folder / "SKILL.md").is_file():
            raise StoreError("not_found", "Skill ausente en la biblioteca.")
        shutil.rmtree(folder)
        return {"id": skill_id, "outcome": "deleted"}
