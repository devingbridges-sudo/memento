"""Non-intrusive agent rule installers and silent close-of-work hooks for Memento."""

import json
import os
import re
import stat
import sys
from pathlib import Path

from i18n import (
    DEFAULT_LANG,
    antigravity_rule_description,
    git_hook_message,
    hook_reminder_message,
    rule_body,
)
from store import Store, StoreError


RULE_START = "<!-- memento:start -->"
RULE_END = "<!-- memento:end -->"
GIT_HOOK_START = "# memento:start"
GIT_HOOK_END = "# memento:end"


def make_rule_block(lang=DEFAULT_LANG):
    return f"{RULE_START}\n{rule_body(lang)}\n{RULE_END}"


def make_antigravity_rule_file(lang=DEFAULT_LANG):
    return (
        "---\n"
        f"description: {antigravity_rule_description(lang)}\n"
        "---\n\n"
        f"{make_rule_block(lang)}\n"
    )


def make_claude_check_script(lang=DEFAULT_LANG):
    msg_literal = json.dumps(hook_reminder_message(lang), ensure_ascii=False)
    return CLAUDE_CHECK_TEMPLATE.replace("__MEMENTO_HOOK_MSG__", msg_literal)


def make_git_post_commit_block(lang=DEFAULT_LANG):
    comment = (
        "# Recordatorio silencioso (no bloqueante) si un commit toca código sin nota reciente en .memento/notes"
        if lang == "es"
        else "# Silent non-blocking reminder if a commit touches code without a recent note in .memento/notes"
    )
    msg = git_hook_message(lang).replace('"', '\\"')
    return f"""{GIT_HOOK_START}
{comment}
CHANGED="$(git diff-tree --no-commit-id --name-only -r HEAD 2>/dev/null || true)"
if [ -n "$CHANGED" ] && ! printf '%s\\n' "$CHANGED" | grep -q '^\\.memento/notes/'; then
  echo "{msg}"
fi
{GIT_HOOK_END}"""


CLAUDE_CHECK_TEMPLATE = '''"""Silent Memento reminder hook: emits at most one quiet note per batch of code edits."""

import json
import subprocess
import sys
from pathlib import Path

IGNORED_DIRS = {".git", ".memento", ".claude", ".agents", ".venv", "venv", "__pycache__", "node_modules", ".next", "dist", "build"}
CODE_EXTS = {
    ".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs",
    ".html", ".css", ".scss", ".json", ".toml", ".yaml", ".yml",
    ".sql", ".ps1", ".sh", ".bat", ".go", ".rs", ".java", ".kt", ".swift", ".c", ".h",
}


def newest_note_mtime(notes_dir: Path) -> float:
    if not notes_dir.is_dir():
        return 0.0
    mtimes = [p.stat().st_mtime for p in notes_dir.rglob("revision-*.md") if p.is_file()]
    return max(mtimes, default=0.0)


def newest_code_mtime(root: Path) -> float:
    latest = 0.0
    # Prefer git status if available (fast and scoped to edited files only).
    try:
        proc = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=root, capture_output=True, text=True, timeout=3, check=False,
        )
        if proc.returncode == 0:
            for line in proc.stdout.splitlines():
                rel = line[3:].strip().strip('"')
                if (not rel or rel.startswith(".memento/") or rel.startswith(".agents/")
                        or rel.startswith(".claude/")):
                    continue
                target = root / rel
                if target.is_file() and target.suffix.lower() in CODE_EXTS:
                    latest = max(latest, target.stat().st_mtime)
            return latest
    except (OSError, subprocess.SubprocessError):
        pass

    # Fallback: bounded scan for non-git workspaces.
    scanned = 0
    for path in root.rglob("*"):
        if scanned > 600:
            break
        if any(part in IGNORED_DIRS for part in path.parts):
            continue
        if path.is_file() and path.suffix.lower() in CODE_EXTS:
            scanned += 1
            try:
                latest = max(latest, path.stat().st_mtime)
            except OSError:
                continue
    return latest


def main():
    root = Path(__file__).resolve().parents[2]
    notes_dir = root / ".memento" / "notes"
    marker = root / ".memento" / ".hook-notified"
    code_ts = newest_code_mtime(root)
    if code_ts <= 0:
        return
    note_ts = newest_note_mtime(notes_dir)
    if code_ts <= note_ts + 2.0:
        return
    try:
        last_notified = float(marker.read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        last_notified = 0.0
    # Never nag twice for the same set of edits.
    if code_ts <= last_notified + 1.0:
        return
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(f"{code_ts:.3f}\\n", encoding="ascii")
    msg = __MEMENTO_HOOK_MSG__
    print(json.dumps({"systemMessage": msg}, ensure_ascii=False))


if __name__ == "__main__":
    main()
'''


def upsert_marked_block(path: Path, block: str, start: str = RULE_START, end: str = RULE_END):
    path.parent.mkdir(parents=True, exist_ok=True)
    pattern = re.compile(rf"{re.escape(start)}.*?{re.escape(end)}", re.DOTALL)
    if path.exists():
        original = path.read_text(encoding="utf-8-sig")
        if pattern.search(original):
            updated = pattern.sub(block, original, count=1)
        else:
            sep = "\n\n" if original.strip() else ""
            updated = original.rstrip() + sep + block + "\n"
    else:
        updated = block + "\n"
    Store.atomic_write(path, updated)


def _require_workspace(workspace_path):
    if not workspace_path:
        raise StoreError("workspace_required", "Vincula primero una carpeta local al proyecto para instalar reglas y hooks.")
    folder = Path(workspace_path).resolve()
    if not folder.is_dir():
        raise StoreError("workspace_not_found", f"La carpeta no existe: {folder}")
    return folder


def install_agent_rules(workspace_path, *, lang=DEFAULT_LANG):
    folder = _require_workspace(workspace_path)
    agents_md = folder / "AGENTS.md"
    claude_md = folder / "CLAUDE.md"
    antigravity_rule = folder / ".agents" / "rules" / "memento.md"
    block = make_rule_block(lang)
    upsert_marked_block(agents_md, block)
    upsert_marked_block(claude_md, block)
    antigravity_rule.parent.mkdir(parents=True, exist_ok=True)
    Store.atomic_write(antigravity_rule, make_antigravity_rule_file(lang))
    return [str(agents_md), str(claude_md), str(antigravity_rule)]


def _python_cli():
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe":
        sibling = exe.with_name("python.exe")
        if sibling.exists():
            return str(sibling)
    return str(exe)


def install_claude_stop_hook(workspace_path, *, lang=DEFAULT_LANG):
    folder = _require_workspace(workspace_path)
    hook_script = folder / ".memento" / "hooks" / "check_memento.py"
    hook_script.parent.mkdir(parents=True, exist_ok=True)
    Store.atomic_write(hook_script, make_claude_check_script(lang))

    settings_path = folder / ".claude" / "settings.local.json"
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    if settings_path.exists():
        try:
            data = json.loads(settings_path.read_text(encoding="utf-8-sig"))
            if not isinstance(data, dict):
                data = {}
        except (ValueError, OSError):
            data = {}
    else:
        data = {}

    hooks = data.setdefault("hooks", {})
    stop_entries = hooks.setdefault("Stop", [])
    command = f'"{_python_cli()}" "{hook_script}"'
    already = any(
        isinstance(entry, dict) and any(
            isinstance(h, dict) and "check_memento.py" in str(h.get("command", ""))
            for h in entry.get("hooks", [])
        )
        for entry in stop_entries
    )
    if not already:
        stop_entries.append({
            "hooks": [{
                "type": "command",
                "command": command,
                "timeout": 5,
            }]
        })
    Store.atomic_write(settings_path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    return str(settings_path)


def install_git_hook(workspace_path, *, lang=DEFAULT_LANG):
    folder = _require_workspace(workspace_path)
    hooks_dir = folder / ".git" / "hooks"
    if not hooks_dir.is_dir():
        return None
    post_commit = hooks_dir / "post-commit"
    block = make_git_post_commit_block(lang)
    if post_commit.exists():
        upsert_marked_block(post_commit, block, GIT_HOOK_START, GIT_HOOK_END)
    else:
        Store.atomic_write(post_commit, "#!/bin/sh\n\n" + block + "\n")
    try:
        mode = post_commit.stat().st_mode
        post_commit.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    except OSError:
        pass
    return str(post_commit)


def install_all(workspace_path, *, lang=DEFAULT_LANG):
    folder = _require_workspace(workspace_path)
    rules = install_agent_rules(folder, lang=lang)
    claude_hook = install_claude_stop_hook(folder, lang=lang)
    git_hook = install_git_hook(folder, lang=lang)
    return {
        "language": lang,
        "rules": rules,
        "claude_hook": claude_hook,
        "git_hook": git_hook,
        "status": inspect_integrations(folder),
    }


def _has_marker(path: Path, marker: str = RULE_START) -> bool:
    try:
        return path.is_file() and marker in path.read_text(encoding="utf-8-sig")
    except OSError:
        return False


def inspect_integrations(workspace_path):
    if not workspace_path:
        return {
            "has_workspace": False,
            "agents_md": False,
            "claude_md": False,
            "antigravity_rule": False,
            "claude_hook": False,
            "git_available": False,
            "git_hook": False,
        }
    folder = Path(workspace_path)
    if not folder.is_dir():
        return {
            "has_workspace": False,
            "agents_md": False,
            "claude_md": False,
            "antigravity_rule": False,
            "claude_hook": False,
            "git_available": False,
            "git_hook": False,
        }
    claude_settings = folder / ".claude" / "settings.local.json"
    claude_hook = _has_marker(claude_settings, "check_memento.py")
    git_available = (folder / ".git" / "hooks").is_dir()
    git_hook = git_available and _has_marker(folder / ".git" / "hooks" / "post-commit", GIT_HOOK_START)
    return {
        "has_workspace": True,
        "agents_md": _has_marker(folder / "AGENTS.md"),
        "claude_md": _has_marker(folder / "CLAUDE.md"),
        "antigravity_rule": _has_marker(folder / ".agents" / "rules" / "memento.md"),
        "claude_hook": claude_hook,
        "git_available": git_available,
        "git_hook": git_hook,
    }
