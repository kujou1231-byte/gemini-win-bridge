"""Read-only loader for user rules and skills under whitelisted directories."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

from gwb.context import AppContext
from gwb.tools.dispatcher import Handler, ToolError, text

RULES_DIR = Path.home() / ".gemini" / "config" / "rules"
PLUGINS_DIR = Path.home() / ".gemini" / "config" / "plugins"
SKILL_DIRS = [
    Path.home() / ".gemini" / "config" / "skills",
    Path.home() / ".agents" / "skills",
]
BUILTIN_SKILLS_DIR = Path.home() / ".gemini" / "antigravity" / "builtin" / "skills"


def _collect_rules() -> dict[str, tuple[Path, Path]]:
    """Return ``{rule_name: (root_dir, file_path)}`` across global and plugin rule dirs."""
    found: dict[str, tuple[Path, Path]] = {}
    if RULES_DIR.is_dir():
        root_res = RULES_DIR.resolve()
        for f in sorted(RULES_DIR.glob("*.md")):
            found[f.stem] = (root_res, f)
    if PLUGINS_DIR.is_dir():
        for plugin in sorted(PLUGINS_DIR.iterdir()):
            if not plugin.is_dir():
                continue
            rdir = plugin / "rules"
            if not rdir.is_dir():
                continue
            rdir_res = rdir.resolve()
            for f in sorted(rdir.glob("*.md")):
                key = plugin.name if f.stem.upper() == "AGENTS" else f"{plugin.name}-{f.stem}"
                found.setdefault(key, (rdir_res, f))
    return found


def _collect_skill_roots() -> list[Path]:
    roots = list(SKILL_DIRS)
    if PLUGINS_DIR.is_dir():
        for plugin in sorted(PLUGINS_DIR.iterdir()):
            sdir = plugin / "skills"
            if sdir.is_dir():
                roots.append(sdir)
    if BUILTIN_SKILLS_DIR.is_dir():
        roots.append(BUILTIN_SKILLS_DIR)
    return roots

_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_MAX_BYTES = 32 * 1024


def _summary_of(md_path: Path) -> str:
    try:
        raw = md_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    lines = raw.splitlines()
    if lines and lines[0].strip() == "---":
        for line in lines[1:30]:
            s = line.strip()
            if s == "---":
                break
            if s.lower().startswith("description:"):
                return s.split(":", 1)[1].strip().strip("\"'")[:140]
    for line in lines[:20]:
        s = line.strip().lstrip("#").strip()
        if s and s != "---":
            return s[:140]
    return ""


def _list_all() -> str:
    rules: list[str] = []
    for name, (_, f) in sorted(_collect_rules().items()):
        desc = _summary_of(f)
        rules.append(f"- {name}" + (f": {desc}" if desc else ""))

    seen_skills: set[str] = set()
    skills: list[str] = []
    for root in _collect_skill_roots():
        if not root.is_dir():
            continue
        for entry in sorted(root.iterdir()):
            if not entry.is_dir() or entry.name in seen_skills:
                continue
            skill_md = entry / "SKILL.md"
            if skill_md.is_file():
                seen_skills.add(entry.name)
                desc = _summary_of(skill_md)
                skills.append(f"- {entry.name}" + (f": {desc}" if desc else ""))

    parts = [
        f"Rules ({len(rules)}):",
        *(rules or ["(none)"]),
        "",
        f"Skills ({len(skills)}):",
        *(skills or ["(none)"]),
    ]
    return "\n".join(parts)


def _read_one(kind: str, name: str) -> str:
    clean_kind = kind.strip().lower()
    if clean_kind not in ("rule", "skill"):
        raise ToolError("Kind must be 'rule' or 'skill'")
    clean_name = name.strip()
    if not clean_name or not _NAME_RE.match(clean_name) or ".." in clean_name:
        raise ToolError("Name must match ^[A-Za-z0-9._-]+$ without '..'")

    target: Path | None = None
    if clean_kind == "rule":
        stem = clean_name[:-3] if clean_name.endswith(".md") else clean_name
        rule_entry = _collect_rules().get(stem)
        if rule_entry is not None:
            root_res, raw_path = rule_entry
            candidate = raw_path.resolve()
            if candidate.is_relative_to(root_res) and candidate.is_file():
                target = candidate
    else:
        for root in _collect_skill_roots():
            if not root.is_dir():
                continue
            root_res = root.resolve()
            candidate = (root / clean_name / "SKILL.md").resolve()
            if candidate.is_relative_to(root_res) and candidate.is_file():
                target = candidate
                break

    if target is None:
        raise ToolError(f"{clean_kind} not found: {clean_name!r}")

    data = target.read_bytes()
    truncated = len(data) > _MAX_BYTES
    content = data[:_MAX_BYTES].decode("utf-8", errors="replace")
    if truncated:
        content += "\n\n...(truncated at 32 KB)"
    return content


async def _handle_rules_skills(ctx: AppContext, args: dict) -> list[dict]:
    action = str(args.get("Action") or "list").strip().lower()
    if action == "list":
        return [text(await asyncio.to_thread(_list_all))]
    if action == "read":
        kind = str(args.get("Kind") or "")
        name = str(args.get("Name") or "")
        return [text(await asyncio.to_thread(_read_one, kind, name))]
    raise ToolError("Action must be 'list' or 'read'")


def handlers() -> dict[str, Handler]:
    return {"rules_skills": _handle_rules_skills}
