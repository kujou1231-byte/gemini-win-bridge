"""Per-workspace persistent progress memory (C-03).

Each configured workspace root gets one structured Markdown file under
``<config_dir>/workspace-memory/<sha256[:16]>/memory.md`` so progress
survives session rotation, new conversations, and server restarts without
polluting the user's repository.
"""

from __future__ import annotations

import hashlib
import os
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Callable

from gwb.constants import MEMORY_MAX_BYTES
from gwb.files.paths import resolve_real

MEMORY_SECTIONS = ("目标", "已定决策", "已改文件", "下一步", "未决问题")

_SECTION_ALIASES = {
    "目标": "目标",
    "goal": "目标",
    "goals": "目标",
    "已定决策": "已定决策",
    "decisions": "已定决策",
    "已改文件": "已改文件",
    "changed_files": "已改文件",
    "changedfiles": "已改文件",
    "下一步": "下一步",
    "next": "下一步",
    "next_step": "下一步",
    "next_steps": "下一步",
    "未决问题": "未决问题",
    "open_questions": "未决问题",
}

_CREDENTIAL_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|github_pat)_[A-Za-z0-9_]{12,}"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{20,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bxox[bp]-[A-Za-z0-9-]{12,}"),
    re.compile(
        r"(?i)\b(?:password|passwd|api_?key|secret|access_?token|auth_?token|connection_?string)\s*[:=]\s*['\"]?[^\s'\"]{6,}"
    ),
    re.compile(r"(?i)\b(?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis)://[^:\s]+:[^@\s]+@"),
)


def workspace_hash(workspace_root: str) -> str:
    """First 16 hex chars of SHA-256 over the canonical workspace path."""
    real = resolve_real(workspace_root)
    return hashlib.sha256(real.encode("utf-8")).hexdigest()[:16]


def memory_path(cfg_dir: Path, workspace_root: str) -> Path:
    """Path to ``<cfg_dir>/workspace-memory/<hash>/memory.md``."""
    return cfg_dir / "workspace-memory" / workspace_hash(workspace_root) / "memory.md"


def render_template(workspace_root: str, last_updated: str = "(never)") -> str:
    """Return the fixed-section Markdown template for *workspace_root*."""
    name = os.path.basename(workspace_root.rstrip("\\/")) or workspace_root
    return (
        f"# 工作区记忆 - {name}\n"
        f"最后更新: {last_updated}\n\n"
        "## 目标\n"
        "<这个工作区当前要完成什么,一两句>\n\n"
        "## 已定决策\n"
        "- <决策与理由,一条一行;被推翻的决策删掉并在新条注明>\n\n"
        "## 已改文件\n"
        "- <路径> - <改了什么,为什么>\n\n"
        "## 下一步\n"
        "<下一轮第一件事做什么,写到可直接执行的粒度>\n\n"
        "## 未决问题\n"
        "- <等业主决定或等外部条件的问题>\n"
    )


def normalize_section(name: str) -> str:
    """Map *name* to one of the 5 fixed section titles or raise ValueError."""
    key = name.strip().lower()
    if name.strip() in MEMORY_SECTIONS:
        return name.strip()
    mapped = _SECTION_ALIASES.get(key)
    if mapped is None:
        raise ValueError(
            f"Unknown memory section {name!r}; must be one of {list(MEMORY_SECTIONS)}"
        )
    return mapped


def check_no_credentials(text: str) -> None:
    """Reject credential-like secrets before writing workspace memory."""
    for pat in _CREDENTIAL_PATTERNS:
        if pat.search(text):
            raise ValueError(
                "Memory must store progress only and cannot contain passwords, "
                "tokens, private keys, or connection strings."
            )


def parse_sections(raw: str) -> tuple[str, dict[str, str]]:
    """Parse ``最后更新`` and the 5 fixed section bodies from *raw*."""
    last_updated = "(unknown)"
    for line in raw.splitlines():
        if line.startswith("最后更新:"):
            last_updated = line.split(":", 1)[1].strip()
            break
    sections: dict[str, str] = {s: "" for s in MEMORY_SECTIONS}
    current: str | None = None
    buf: list[str] = []
    for line in raw.splitlines():
        if line.startswith("## "):
            if current is not None:
                sections[current] = "\n".join(buf).strip()
            title = line[3:].strip()
            current = title if title in sections else None
            buf = []
        elif current is not None:
            buf.append(line)
    if current is not None:
        sections[current] = "\n".join(buf).strip()
    return last_updated, sections


def _render_sections(
    workspace_root: str, last_updated: str, sections: dict[str, str]
) -> str:
    name = os.path.basename(workspace_root.rstrip("\\/")) or workspace_root
    parts = [f"# 工作区记忆 - {name}", f"最后更新: {last_updated}", ""]
    for sec in MEMORY_SECTIONS:
        parts.append(f"## {sec}")
        parts.append(sections.get(sec, "").strip())
        parts.append("")
    return "\n".join(parts).rstrip() + "\n"


def read_memory(cfg_dir: Path, workspace_root: str) -> dict:
    """Read workspace memory; return empty template metadata when absent."""
    real_ws = resolve_real(workspace_root)
    path = memory_path(cfg_dir, real_ws)
    if not path.is_file():
        tpl = render_template(real_ws)
        return {
            "exists": False,
            "workspace": real_ws,
            "last_updated": None,
            "next_step": "",
            "content": tpl,
        }
    raw = path.read_text(encoding="utf-8", errors="replace")
    last_updated, sections = parse_sections(raw)
    return {
        "exists": True,
        "workspace": real_ws,
        "last_updated": last_updated,
        "next_step": sections.get("下一步", ""),
        "content": raw,
    }


def update_memory(
    cfg_dir: Path,
    workspace_root: str,
    section: str,
    content: str,
    *,
    changed_files: list[str] | None = None,
    before_write: Callable[[str], None] | None = None,
    max_bytes: int = MEMORY_MAX_BYTES,
) -> dict:
    """Replace one section of workspace memory atomically with safety checks."""
    real_ws = resolve_real(workspace_root)
    target_section = normalize_section(section)
    check_no_credentials(content)
    if changed_files:
        for item in changed_files:
            check_no_credentials(item)

    path = memory_path(cfg_dir, real_ws)
    if path.is_file():
        raw = path.read_text(encoding="utf-8", errors="replace")
        _, sections = parse_sections(raw)
    else:
        _, sections = parse_sections(render_template(real_ws))

    sections[target_section] = content.strip()
    if changed_files:
        existing_lines = [
            ln for ln in sections["已改文件"].splitlines() if ln.strip()
        ]
        if existing_lines == ["- <路径> - <改了什么,为什么>"]:
            existing_lines = []
        for item in changed_files:
            line = item.strip()
            if not line:
                continue
            if not line.startswith("- "):
                line = f"- {line}"
            if line not in existing_lines:
                existing_lines.append(line)
        sections["已改文件"] = "\n".join(existing_lines)

    now_iso = datetime.fromtimestamp(time.time()).astimezone().isoformat(
        timespec="seconds"
    )
    rendered = _render_sections(real_ws, now_iso, sections)
    encoded = rendered.encode("utf-8")
    if len(encoded) > max_bytes:
        raise ValueError(
            f"Workspace memory exceeds {max_bytes} bytes ({len(encoded)} bytes); "
            "please summarize '已定决策' and '已改文件' before updating."
        )

    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        (path.parent / "workspace.txt").write_text(real_ws, encoding="utf-8")
    except OSError:
        pass
    if path.exists() and before_write is not None:
        before_write(str(path))
    tmp = path.with_suffix(".md.tmp")
    tmp.write_bytes(encoded)
    os.replace(tmp, path)
    return {
        "ok": True,
        "workspace": real_ws,
        "section": target_section,
        "last_updated": now_iso,
        "bytes": len(encoded),
        "path": str(path),
    }


def list_all_memories(
    cfg_dir: Path,
    known_roots: list[str] | None = None,
    *,
    limit: int = 20,
) -> list[dict]:
    """Return existing workspace memories ordered newest-first by mtime."""
    root = cfg_dir / "workspace-memory"
    if not root.is_dir():
        return []
    hash_to_ws = {workspace_hash(r): resolve_real(r) for r in (known_roots or [])}
    files: list[tuple[float, Path]] = []
    for sub in root.iterdir():
        if not sub.is_dir():
            continue
        mf = sub / "memory.md"
        if mf.is_file():
            try:
                files.append((mf.stat().st_mtime, mf))
            except OSError:
                continue
    files.sort(key=lambda item: item[0], reverse=True)
    items: list[dict] = []
    for _, mf in files[:limit]:
        try:
            raw = mf.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        ws_file = mf.parent / "workspace.txt"
        ws_name = ""
        if ws_file.is_file():
            try:
                ws_name = ws_file.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                ws_name = ""
        if not ws_name:
            ws_name = hash_to_ws.get(mf.parent.name, "")
        if not ws_name:
            first_line = raw.splitlines()[0] if raw else ""
            if first_line.startswith("# 工作区记忆 - "):
                ws_name = first_line.split("# 工作区记忆 - ", 1)[1].strip()
            else:
                ws_name = mf.parent.name
        last_updated, sections = parse_sections(raw)
        items.append(
            {
                "exists": True,
                "workspace": ws_name,
                "last_updated": last_updated,
                "next_step": sections.get("下一步", ""),
                "content": raw,
            }
        )
    return items
