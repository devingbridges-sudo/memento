"""Bilingual (EN/ES) language settings and agent/hook prompt texts for Memento."""

import json
import os
from pathlib import Path

from store import Store, StoreError


SUPPORTED_LANGS = ("en", "es")
DEFAULT_LANG = "en"


def normalize_lang(value):
    if value is None:
        return None
    clean = str(value).strip().lower()
    if clean in SUPPORTED_LANGS:
        return clean
    if clean.startswith("es"):
        return "es"
    if clean.startswith("en"):
        return "en"
    return None


def settings_path(data_dir):
    return Path(data_dir).resolve() / "settings.json"


def load_language(data_dir, override=None):
    explicit = normalize_lang(override)
    if explicit:
        return explicit
    env_lang = normalize_lang(os.environ.get("MEMENTO_LANG"))
    if env_lang:
        return env_lang
    path = settings_path(data_dir)
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
            if isinstance(data, dict):
                saved = normalize_lang(data.get("language"))
                if saved:
                    return saved
        except (OSError, ValueError):
            pass
    return DEFAULT_LANG


def save_language(data_dir, lang):
    clean = normalize_lang(lang)
    if clean not in SUPPORTED_LANGS:
        raise StoreError("invalid_language", "Language must be 'en' or 'es'.")
    path = settings_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8-sig"))
            if isinstance(loaded, dict):
                data = loaded
        except (OSError, ValueError):
            data = {}
    data["language"] = clean
    Store.atomic_write(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    return clean


def server_rules(lang):
    if lang == "es":
        return """Usa Memento para mantener documentación técnica viva y continuidad entre IAs.

IDIOMA DE DOCUMENTACIÓN (ES):
- Escribe **todas** las notas, títulos, resúmenes, puntos, contenido, `previous_note` y nombres de piezas en **español**.

CÓMO CONECTAR AUTOMÁTICAMENTE (sin códigos manuales):
- Si estás trabajando dentro de una carpeta de proyecto, llama open_project con workspace_path (la ruta absoluta de tu workspace actual) y client (tu nombre, ej. "Antigravity", "Claude Code" o "Codex"). Si es un proyecto nuevo, Memento lo crea y configura .memento/ automáticamente y te devuelve una llave `session_id` ligada a ese proyecto junto con el contexto vigente.
- Si NO estás en una carpeta de proyecto, usa list_projects y llama open_project(project="...") solo si el usuario indica un proyecto. Nunca mezcles notas en un proyecto equivocado.
- En TODA llamada posterior (get_project_context, search_memory, read_memory, save_memory), envía SIEMPRE `session_id` y/o `workspace_path` (el servidor MCP puede compartirse entre varios chats abiertos en paralelo; nunca los omitas). Si se envían ambos y no coinciden, Memento rechaza la operación.

CUÁNDO LEER:
- Al iniciar o retomar trabajo, open_project ya devuelve los traspasos vigentes y los temas activos; usa search_memory cuando necesites profundizar por tema o palabra clave.
- Lee primero las fichas vigentes; abre revisiones anteriores solo para auditar cambios.

CUÁNDO GUARDAR PROACTIVAMENTE (sin esperar a que el usuario lo pida):
- Decisión confirmada (kind="decision"): cambios de arquitectura, servidor/BD, proveedores, diseño o alcance aprobados por el usuario.
- Restricción crítica (kind="restriction"): reglas que no deben romperse (auth, caché, compatibilidad, seguridad, permisos).
- Solución verificada (kind="solution"): bugs resueltos, integraciones completadas o correcciones pequeñas pero reales (arreglos visuales, CSS/SVG/layout, edge cases tras pruebas o capturas). Un cambio pequeño hoy puede explicar una regresión mañana.
- Traspaso (kind="handoff"): al cerrar un bloque de trabajo o dejar pendientes claros.
- No guardes charla exploratoria, borradores descartados, logs, secretos ni typos triviales.
- Al guardar proactivamente, indícalo en una línea breve con el proyecto (ej. "Guardado en Memento [proyecto]: tema@rev").

CÓMO ACTUALIZAR UN TEMA EXISTENTE Y CLASIFICAR PIEZAS (C4):
- Lee su revisión vigente, conserva la clave (topic), envía expected_revision y explica claramente qué cambió en previous_note para que el circuito humano sea auditable.
- Asigna cada hito a una o más piezas reales del proyecto mediante lines (ej. ["supabase"], o ["supabase", "maplibre", "ui"] cuando un cambio cruza varias piezas y crea un cruce). Reutiliza siempre las líneas devueltas por open_project (máximo 6 piezas por proyecto).
- Incluye en sources las rutas reales de los archivos tocados para permitir auditoría directa.

SKILLS GLOBALES (universales, no requieren proyecto):
- list_skills, read_skill y save_skill funcionan siempre desde cualquier chat o carpeta para protocolos reutilizables entre proyectos."""

    return """Use Memento to keep living technical documentation and continuity across AI agents.

DOCUMENTATION LANGUAGE (EN):
- Write **all** saved notes, titles, summaries, points, content, `previous_note`, and component line names in **English**.

HOW TO CONNECT AUTOMATICALLY (no manual codes):
- If you are working inside a project folder, call open_project with workspace_path (the absolute path of your current workspace) and client (your name, e.g. "Antigravity", "Claude Code", or "Codex"). For a new project, Memento automatically creates and configures .memento/ and returns a project-bound `session_id` along with current context.
- If you are NOT inside a project folder, use list_projects and call open_project(project="...") only when the user specifies a project. Never mix notes into the wrong project.
- On EVERY subsequent call (get_project_context, search_memory, read_memory, save_memory), ALWAYS pass `session_id` and/or `workspace_path` (one MCP server may be shared across parallel chats; never omit both). If both are passed and do not match, Memento rejects the operation.

WHEN TO READ:
- When starting or resuming work, open_project already returns active handoffs and topic keys; use search_memory when you need deeper lookup by topic or keyword.
- Read current revisions first; open older revisions only to audit changes.

WHEN TO SAVE PROACTIVELY (without waiting for the user to ask):
- Confirmed decision (kind="decision"): architecture, server/DB, provider, design, or scope choices approved by the user.
- Critical restriction (kind="restriction"): rules that must not be broken (auth, caching, compatibility, security, permissions).
- Verified solution (kind="solution"): resolved bugs, completed integrations, or small real fixes (visual bugs, CSS/SVG/layout tweaks, edge cases caught in tests or screenshots). A small change today can explain a regression tomorrow.
- Handoff (kind="handoff"): closing a block of work or leaving clear next steps for another session or AI.
- Exclude exploratory chat, discarded drafts, logs, secrets, and trivial typos.
- When saving proactively, confirm at the end in one short line with the project (e.g. "Saved in Memento [project]: topic@rev").

HOW TO UPDATE EXISTING TOPICS AND CLASSIFY COMPONENTS (C4):
- Read the latest revision first, keep the topic key, pass expected_revision, and clearly summarize what changed in previous_note so the human circuit stays auditable.
- Assign each milestone to one or more real project components via lines (e.g. ["supabase"], or ["supabase", "maplibre", "ui"] when a change crosses components and creates a crossing). Always reuse existing lines returned by open_project (max 6 components per project).
- Include touched file paths in sources to enable direct audit tracing.

GLOBAL SKILLS (universal, no project required):
- list_skills, read_skill, and save_skill always work from any chat or directory for reusable cross-project protocols."""


def auto_save_policy(lang):
    if lang == "es":
        return (
            "Proyecto listo en Memento. Escribe TODAS las notas, títulos, resúmenes, puntos y "
            "previous_note en español. Guarda proactivamente con save_memory sin esperar a que el "
            "usuario lo pida cuando: (1) se confirme o cambie una decisión importante, (2) aparezca "
            "una restricción crítica, (3) se verifique una solución o corrección (incluye fixes "
            "pequeños de UI/CSS/layout o bugs detectados en pruebas/capturas), o (4) se cierre un "
            "bloque con pendientes (handoff). Excluye charla exploratoria, logs, secretos y typos "
            "triviales, y confirma brevemente en una línea."
        )
    return (
        "Project ready in Memento. Write ALL saved notes, titles, summaries, points, and "
        "previous_note in English. Save proactively with save_memory without waiting for the "
        "user to ask when: (1) a decision is confirmed or changed, (2) a critical restriction "
        "appears, (3) a solution or fix is verified (including small UI/CSS/layout tweaks or "
        "bugs caught in tests/screenshots), or (4) a work block closes with next steps (handoff). "
        "Exclude exploratory chat, logs, secrets, and trivial typos, and confirm in one short line."
    )


def rule_body(lang):
    if lang == "es":
        return """## Memoria del proyecto (Memento)

- Al iniciar o retomar trabajo en esta carpeta, llama `memento.open_project(workspace_path="<ruta absoluta del proyecto>", client="<tu nombre>")` para cargar contexto, obtener tu `session_id` y ver las piezas C4 vigentes (máx. 6).
- **En cada llamada a `get_project_context`, `search_memory`, `read_memory` y `save_memory`, envía siempre `session_id` y/o `workspace_path`** para que varios chats abiertos en paralelo nunca mezclen proyectos.
- **Escribe todas las notas, títulos, resúmenes, puntos y `previous_note` en español.**
- **Documenta proactivamente con `memento.save_memory`**, sin esperar a que el usuario lo pida, antes de cerrar un bloque o dar una tarea por lista cuando haya:
  - Decisión confirmada (`decision`): arquitectura, BD, proveedores, diseño, alcance o cambios a una decisión previa.
  - Restricción crítica (`restriction`): auth, permisos, caché, compatibilidad, seguridad o reglas que no se deben romper.
  - Solución verificada (`solution`): **incluye correcciones pequeñas pero reales** (bugs visuales, ajustes CSS/SVG/layout, edge cases encontrados en pruebas o capturas). Un cambio pequeño hoy puede explicar una regresión mañana.
  - Traspaso (`handoff`): cierre de bloque o pendientes claros para otra sesión o IA.
- Excluye solo charla exploratoria, borradores descartados, logs, secretos y typos triviales.
- Reutiliza las piezas existentes en `lines` (usa varias solo cuando el cambio realmente cruza piezas para marcar un **cruce**) e incluye los archivos tocados en `sources`.
- Al actualizar un tema existente, lee primero su revisión vigente, conserva `topic`, envía `expected_revision` y resume qué cambió en `previous_note`.
- Cuando guardes proactivamente, confírmalo al final en una sola línea breve indicando el proyecto (ej. `Guardado en Memento [proyecto]: tema@rev`)."""

    return """## Project Memory (Memento)

- When starting or resuming work in this folder, call `memento.open_project(workspace_path="<absolute project path>", client="<your name>")` to load context, get your `session_id`, and view active C4 components (max 6).
- **On every call to `get_project_context`, `search_memory`, `read_memory`, and `save_memory`, always pass `session_id` and/or `workspace_path`** so parallel chats never mix projects.
- **Write all saved notes, titles, summaries, points, and `previous_note` in English.**
- **Document proactively with `memento.save_memory`**, without waiting to be asked, before closing a block or marking a task done when there is:
  - Confirmed decision (`decision`): architecture, DB, providers, design, scope, or changes to a prior decision.
  - Critical restriction (`restriction`): auth, permissions, cache, compatibility, security, or rules that must not break.
  - Verified solution (`solution`): **includes small real fixes** (visual bugs, CSS/SVG/layout tweaks, edge cases caught in tests or screenshots). A small change today can explain a regression tomorrow.
  - Handoff (`handoff`): end of a work block or clear pending items for another session or AI.
- Exclude only exploratory chat, discarded drafts, logs, secrets, and trivial typos.
- Reuse existing components in `lines` (use multiple only when a change truly crosses components to mark a **crossing**) and list touched files in `sources`.
- When updating an existing topic, read its current revision first, keep `topic`, send `expected_revision`, and summarize what changed in `previous_note`.
- When you save proactively, confirm at the end in one short line including the project (e.g. `Saved in Memento [project]: topic@rev`)."""


def antigravity_rule_description(lang):
    if lang == "es":
        return "Regla de trazabilidad automática con Memento (decisiones, restricciones, fixes pequeños y traspasos)"
    return "Automatic Memento traceability rule (decisions, restrictions, small fixes, and handoffs)"


def hook_reminder_message(lang):
    if lang == "es":
        return (
            "Memento: se detectaron cambios en código posteriores a la última nota. "
            "Si hubo una decisión, restricción, fix (incluso pequeño) o cierre de bloque, "
            "regístralo con save_memory en español."
        )
    return (
        "Memento: code changes were detected after the latest note. "
        "If there was a decision, restriction, fix (even small), or block handoff, "
        "record it with save_memory in English."
    )


def git_hook_message(lang):
    if lang == "es":
        return "Memento: commit sin nota nueva en .memento/notes/ (usa save_memory si aplica un hito o fix)."
    return "Memento: commit without a new note in .memento/notes/ (use save_memory if a milestone or fix applies)."
