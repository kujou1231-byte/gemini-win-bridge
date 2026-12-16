"""Handlers for ``read_file``, ``write_file``, ``edit_file`` and ``list_dir``.

The handlers follow one shape: read and validate the arguments, resolve
the path through the guard, run the underlying file operation and turn
its outcome into content blocks.  They never catch exceptions — the
dispatcher's normalization and auditing take care of that — and the
blocks they return are only ``text`` or ``image``.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from datetime import datetime

from gwb.config import config_dir
from gwb.context import AppContext
from gwb.files import edit, memory, outline, patch, read, search, write
from gwb.files.history import record_snapshot
from gwb.files.paths import is_within
from gwb.i18n import t
from gwb.runtime.session import current_session_id
from gwb.tools.dispatcher import Handler, ToolError, opt_bool, opt_int, req, text
from gwb.web.notify import notify_approval

_READ_FILES_MAX = 20
_READ_FILES_MAX_BYTES = 90 * 1024
_SUMMARY_SKIP_DIRS = frozenset(
    {".git", ".venv", "venv", "__pycache__", "node_modules", "dist", "build", ".pytest_cache"}
)


def claim_or_raise(ctx: AppContext, real: str, sid: str) -> None:
    """Refuse *real* when another session or workspace has claimed it.

    Modes:
    - ``off``: skip claim checks.
    - ``strict``: reject if any other transport ``session_id`` claimed *real*.
    - ``workspace`` (default): allow writes within the same workspace regardless
      of ``session_id`` rotation, but reject if another workspace holds an active
      overlapping claim.
    """
    mode = getattr(ctx.config, "session_claims", "workspace")
    if mode == "off":
        return
    if mode == "strict":
        for other in ctx.sessions.all():
            if other.id != sid and other.claims.conflict(real):
                raise ToolError(t("tool.claimed", ctx.lang, path=real, session=other.id))
        return
    ws = ctx.guard.workspace_for(real)
    if ws is None:
        return
    conflict = ctx.sessions.workspace_claims.conflict_for(ws, real)
    if conflict is not None:
        claimed_iso = datetime.fromtimestamp(conflict.claimed_at).astimezone().isoformat(
            timespec="seconds"
        )
        raise ToolError(
            f"Claim conflict: {real} overlaps {conflict.path} claimed by workspace "
            f"{conflict.workspace} at {claimed_iso}."
        )


def record_write_claim(ctx: AppContext, real: str, sid: str) -> None:
    """Record a write claim in both the transport session and workspace store."""
    ctx.session().claims.claim(real)
    ws = ctx.guard.workspace_for(real)
    if ws is not None:
        ctx.sessions.workspace_claims.claim(ws, real, sid)
        ctx.sessions.record_workspace_activity(ws)


def check_confinement(ctx: AppContext, real: str, *, write: bool) -> None:
    """Enforce session directory confinement (``open`` / ``write_fence`` / ``full_jail``)."""
    ws = ctx.guard.workspace_for(real)
    if ws is not None:
        ctx.sessions.record_workspace_activity(ws)
    session = ctx.session()
    if session.bound_root is None:
        session.bind_root(real)
    if session.confinement == "open":
        return
    if session.confinement == "write_fence" and not write:
        return
    if session.bound_root and not is_within(real, session.bound_root):
        raise ToolError(
            f"Session confinement ({session.confinement}) restricts access to {session.bound_root}: {real}"
        )


async def _read_file(ctx: AppContext, args: dict) -> list[dict]:
    path = req(args, "Path")
    start = opt_int(args, "StartLine", None)
    end = opt_int(args, "EndLine", None)
    offset = opt_int(args, "ByteOffset", 0)
    real = ctx.guard.resolve_read(path)
    check_confinement(ctx, real, write=False)
    return read.read_file(real, start, end, offset)


def _authorize_file_write(
    ctx: AppContext,
    op: str,
    real: str,
    digest: str,
    confirm: bool,
    sid: str,
) -> None:
    """Enforce ``review`` permissionMode approval for write_file / edit_file (B-05)."""
    if getattr(ctx.config, "skip_command_approval", False) and ctx.dangerous_ok:
        return
    if getattr(ctx.config, "permission_mode", "default") != "review":
        return
    if not ctx.dangerous_ok:
        raise ToolError(t("tool.no_approval", ctx.lang))
    approval_key = f"{op} {real} [{digest}]"
    ws = ctx.guard.workspace_for(real)
    logical_key = (
        ctx.sessions.logical_key_for(ws)
        if ws and getattr(ctx.config, "logical_session", True)
        else None
    )
    allow_ws = getattr(ctx.config, "session_claims", "workspace") == "workspace"
    if confirm:
        if (
            ctx.approvals.consume(
                approval_key, sid, workspace=ws, allow_workspace_match=allow_ws
            )
            is None
        ):
            raise ToolError(
                "No valid approval for this exact file operation. "
                "Run it again without Confirm to request a new approval."
            )
        return
    reason = f"review mode requires approval for {op} on {real}"
    approval = ctx.approvals.create(
        sid,
        approval_key,
        f"review: {reason}",
        workspace=ws,
        logical_session=logical_key,
    )
    notify_approval(approval.id, f"{op} {real}", ctx.web_base, audit=ctx.audit)
    raise ToolError(
        t(
            "tool.dangerous",
            ctx.lang,
            reason=reason,
            url=ctx.web_base,
            id=approval.id,
        )
    )


async def _write_file(ctx: AppContext, args: dict) -> list[dict]:
    # ArtifactMetadata (object or null) is accepted for compatibility
    # with the published schema and deliberately ignored.
    if getattr(ctx.config, "emergency_readonly", False):
        raise ToolError("Emergency read-only stop is active; all writes are disabled.")
    path = req(args, "Path")
    content = req(args, "Content")
    overwrite = opt_bool(args, "Overwrite", False)
    append = opt_bool(args, "Append", False)
    confirm = opt_bool(args, "Confirm", False)
    real = ctx.guard.resolve_write(path)
    check_confinement(ctx, real, write=True)
    sid = current_session_id()
    claim_or_raise(ctx, real, sid)
    op = "append" if append else "write_file"
    digest = hashlib.sha256(
        f"{overwrite}:{append}:{content}".encode("utf-8")
    ).hexdigest()[:12]
    _authorize_file_write(ctx, op, real, digest, confirm, sid)
    out = write.write_file(
        real,
        content,
        overwrite,
        append,
        before_write=lambda p: record_snapshot(p, sid, op),
    )
    record_write_claim(ctx, real, sid)
    return [text(out)]


async def _edit_file(ctx: AppContext, args: dict) -> list[dict]:
    # ArtifactMetadata (object or null) is accepted for compatibility
    # with the published schema and deliberately ignored.
    if getattr(ctx.config, "emergency_readonly", False):
        raise ToolError("Emergency read-only stop is active; all writes are disabled.")
    path = req(args, "Path")
    target = req(args, "Target")
    replacement = req(args, "Replacement")
    replace_all = opt_bool(args, "ReplaceAll", False)
    confirm = opt_bool(args, "Confirm", False)
    real = ctx.guard.resolve_write(path)
    check_confinement(ctx, real, write=True)
    sid = current_session_id()
    claim_or_raise(ctx, real, sid)
    digest = hashlib.sha256(
        f"{replace_all}:{target}\0{replacement}".encode("utf-8")
    ).hexdigest()[:12]
    _authorize_file_write(ctx, "edit_file", real, digest, confirm, sid)
    out = edit.edit_file(
        real,
        target,
        replacement,
        replace_all,
        before_write=lambda p: record_snapshot(p, sid, "edit_file"),
    )
    record_write_claim(ctx, real, sid)
    return [text(out)]


async def _list_dir(ctx: AppContext, args: dict) -> list[dict]:
    path = req(args, "Path")
    real = ctx.guard.resolve_read(path)
    check_confinement(ctx, real, write=False)
    if not os.path.isdir(real):
        raise ToolError("Path must be a directory")
    return [text(search.list_dir(ctx.guard, real))]


async def _read_files(ctx: AppContext, args: dict) -> list[dict]:
    paths = args.get("Paths")
    if not isinstance(paths, list) or not paths or not all(isinstance(p, str) for p in paths):
        raise ToolError("Paths must be a non-empty list of absolute Windows paths")
    if len(paths) > _READ_FILES_MAX:
        raise ToolError(f"Paths supports at most {_READ_FILES_MAX} files per call")
    sections: list[str] = []
    image_items: list[tuple[str, dict]] = []
    total = 0
    for raw_path in paths:
        try:
            real = ctx.guard.resolve_read(raw_path)
            check_confinement(ctx, real, write=False)
            blocks = read.read_file(real, None, None, 0)
            body_parts: list[str] = []
            for b in blocks:
                if b.get("type") == "image":
                    image_items.append((real, b))
                    body_parts.append(f"[image attached: {os.path.basename(real)}]")
                else:
                    body_parts.append(b.get("text", ""))
            section = f"=== {real} ===\n" + "\n".join(body_parts)
        except Exception as exc:
            section = f"=== {raw_path} ===\nERROR: {exc}"
        encoded = section.encode("utf-8", errors="replace")
        if total + len(encoded) > _READ_FILES_MAX_BYTES and sections:
            sections.append(f"... truncated after {len(sections)} files (90 KB cap)")
            break
        sections.append(section)
        total += len(encoded)
    out: list[dict] = [text("\n\n".join(sections))]
    if len(image_items) == 1:
        out.append(image_items[0][1])
    elif len(image_items) > 1:
        for img_path, img_block in image_items:
            out.append(text(f"[image: {os.path.basename(img_path)}]"))
            out.append(img_block)
    return out


async def _code_outline(ctx: AppContext, args: dict) -> list[dict]:
    path = req(args, "Path")
    real = ctx.guard.resolve_read(path)
    check_confinement(ctx, real, write=False)
    out = outline.code_outline(ctx.guard, real, skip_dirs=_SUMMARY_SKIP_DIRS)
    return [text(out)]


async def _apply_patch(ctx: AppContext, args: dict) -> list[dict]:
    if getattr(ctx.config, "emergency_readonly", False):
        raise ToolError("Emergency read-only stop is active; all writes are disabled.")
    raw_patches = args.get("Patches")
    if not isinstance(raw_patches, list) or not raw_patches:
        raise ToolError("Patches must be a non-empty list of patch objects")
    confirm = opt_bool(args, "Confirm", False)
    sid = current_session_id()
    hunks: list[patch.PatchHunk] = []
    for item in raw_patches:
        if not isinstance(item, dict):
            raise ToolError("Each entry in Patches must be an object")
        raw_p = item.get("Path")
        target = item.get("Target")
        replacement = item.get("Replacement")
        if not isinstance(raw_p, str) or not isinstance(target, str) or not isinstance(replacement, str):
            raise ToolError("Each patch requires string Path, Target, and Replacement")
        before = item.get("ContextBefore") or ""
        after = item.get("ContextAfter") or ""
        if not isinstance(before, str) or not isinstance(after, str):
            raise ToolError("ContextBefore and ContextAfter must be strings")
        real = ctx.guard.resolve_write(raw_p)
        check_confinement(ctx, real, write=True)
        claim_or_raise(ctx, real, sid)
        hunks.append(
            patch.PatchHunk(
                path=real,
                target=target,
                replacement=replacement,
                context_before=before,
                context_after=after,
            )
        )
    digest_src = "\0".join(
        f"{h.path}:{h.context_before}:{h.target}:{h.context_after}:{h.replacement}"
        for h in hunks
    )
    digest = hashlib.sha256(digest_src.encode("utf-8")).hexdigest()[:12]
    unique_paths = sorted({h.path for h in hunks})
    scope_label = unique_paths[0] if len(unique_paths) == 1 else f"{len(unique_paths)} files ({unique_paths[0]}, ...)"
    _authorize_file_write(ctx, "apply_patch", scope_label, digest, confirm, sid)
    modified = patch.apply_patches(
        hunks,
        before_write=lambda p: record_snapshot(p, sid, "apply_patch"),
    )
    for m in modified:
        record_write_claim(ctx, m, sid)
    return [text(f"applied {len(hunks)} patch(es) to {len(modified)} file(s): " + ", ".join(modified))]


async def _project_summary(ctx: AppContext, args: dict) -> list[dict]:
    path = req(args, "Path")
    max_depth = max(1, min(4, opt_int(args, "MaxDepth", 2) or 2))
    max_entries = max(10, min(500, opt_int(args, "MaxEntries", 200) or 200))
    include_outline = opt_bool(args, "IncludeOutline", False)
    if "IncludeMemory" in args:
        include_memory = opt_bool(args, "IncludeMemory", True)
    elif "include_memory" in args:
        include_memory = opt_bool(args, "include_memory", True)
    else:
        include_memory = True
    real = ctx.guard.resolve_read(path)
    check_confinement(ctx, real, write=False)
    if not os.path.isdir(real):
        raise ToolError("Path must be a directory")

    entries: list[str] = []
    truncated = False

    def _walk(cur: str, rel_prefix: str, depth: int) -> None:
        nonlocal truncated
        if depth > max_depth or truncated:
            return
        try:
            items = sorted(os.scandir(cur), key=lambda e: (not e.is_dir(follow_symlinks=False), e.name.lower()))
        except OSError:
            return
        for item in items:
            if len(entries) >= max_entries:
                truncated = True
                return
            if item.is_dir(follow_symlinks=False) and item.name in _SUMMARY_SKIP_DIRS:
                continue
            try:
                ctx.guard.resolve_read(item.path)
            except Exception:
                continue
            rel = f"{rel_prefix}/{item.name}" if rel_prefix else item.name
            is_dir = item.is_dir(follow_symlinks=False)
            entries.append(f"{rel}/" if is_dir else rel)
            if is_dir and depth < max_depth:
                _walk(item.path, rel, depth + 1)

    _walk(real, "", 1)

    git_status = None
    if os.path.isdir(os.path.join(real, ".git")):
        try:
            proc = subprocess.run(
                ["git", "-C", real, "status", "-sb"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if proc.returncode == 0:
                git_status = (proc.stdout or "").strip()
        except (OSError, subprocess.SubprocessError):
            git_status = None

    summary: dict = {
        "root": real,
        "max_depth": max_depth,
        "truncated": truncated,
        "entries": entries,
        "git_status": git_status,
    }
    if include_outline:
        root_outlines: dict[str, list[str]] = {}
        for entry in entries:
            if "/" in entry:
                continue
            fpath = os.path.join(real, entry)
            if os.path.splitext(entry)[1].lower() in outline.SUPPORTED_EXTS:
                try:
                    root_outlines[entry] = outline.outline_file(ctx.guard.resolve_read(fpath))
                except Exception:
                    continue
        summary["outline"] = root_outlines
    if include_memory:
        ws_root = ctx.guard.workspace_for(real) or real
        mem_info = memory.read_memory(config_dir(), ws_root)
        summary["memory"] = {
            "exists": mem_info["exists"],
            "workspace": mem_info["workspace"],
            "last_updated": mem_info["last_updated"],
            "next_step": mem_info["next_step"],
        }
    return [text(json.dumps(summary, ensure_ascii=False, indent=2))]


def _resolve_memory_workspace(ctx: AppContext, args: dict) -> tuple[str, str]:
    """Return ``(workspace_root, source)`` for memory tools."""
    raw = args.get("Workspace") or args.get("workspace")
    if isinstance(raw, str) and raw.strip():
        real = ctx.guard.resolve_read(raw.strip())
        ws = ctx.guard.workspace_for(real)
        if ws is None:
            raise ToolError(f"Workspace is outside allowed roots: {raw}")
        ctx.sessions.record_workspace_activity(ws)
        return ws, "explicit"
    session = ctx.session()
    if session.bound_root:
        ws = ctx.guard.workspace_for(session.bound_root)
        if ws is not None:
            return ws, "session_bound_root"
    roots = ctx.guard.roots
    if len(roots) == 1:
        return roots[0], "single_workspace"
    if ctx.sessions.last_active_workspace and ctx.sessions.last_active_workspace in roots:
        return ctx.sessions.last_active_workspace, "last_active_workspace"
    if roots:
        return roots[0], "default_first_workspace"
    raise ToolError("No workspace roots configured")


def _cross_project_search(query: str, scope: str, limit: int) -> dict:
    q = query.lower()
    cfg = config_dir()
    hits: list[dict] = []

    def _add(source: str, path: str, snippet: str) -> None:
        if len(hits) < limit:
            hits.append({"source": source, "path": path, "snippet": snippet[:300]})

    if scope in ("all", "memory"):
        mem_dir = cfg / "workspace-memory"
        if mem_dir.is_dir():
            for fp in sorted(mem_dir.rglob("*.md"), key=lambda p: p.stat().st_mtime, reverse=True):
                try:
                    for ln, line in enumerate(fp.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                        if q in line.lower():
                            _add("memory", str(fp), f"L{ln}: {line.strip()}")
                            if len(hits) >= limit:
                                break
                except OSError:
                    continue

    if scope in ("all", "audit") and len(hits) < limit:
        aud_dir = cfg / "audit"
        if aud_dir.is_dir():
            for fp in sorted(aud_dir.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True):
                try:
                    for line in reversed(fp.read_text(encoding="utf-8", errors="replace").splitlines()):
                        if q in line.lower():
                            _add("audit", str(fp), line.strip())
                            if len(hits) >= limit:
                                break
                except OSError:
                    continue

    if scope in ("all", "sessions") and len(hits) < limit:
        sp = cfg / "web_sessions.json"
        if sp.is_file():
            try:
                rows = json.loads(sp.read_text(encoding="utf-8"))
                if isinstance(rows, list):
                    for r in reversed(rows):
                        blob = json.dumps(r, ensure_ascii=False)
                        if q in blob.lower():
                            _add("web_session", str(sp), blob)
                            if len(hits) >= limit:
                                break
            except (OSError, json.JSONDecodeError):
                pass

    if scope in ("all", "swarms") and len(hits) < limit:
        sw_dir = cfg / "swarms"
        if sw_dir.is_dir():
            for idx in sorted(sw_dir.glob("*.dir"), key=lambda p: p.stat().st_mtime, reverse=True):
                try:
                    bdir = os.path.join(idx.read_text(encoding="utf-8").strip(), "board.md")
                    if os.path.isfile(bdir):
                        with open(bdir, encoding="utf-8", errors="replace") as f:
                            for ln, line in enumerate(f, 1):
                                if q in line.lower():
                                    _add("swarm_board", bdir, f"L{ln}: {line.strip()}")
                                    if len(hits) >= limit:
                                        break
                except OSError:
                    continue

    return {"query": query, "scope": scope, "count": len(hits), "hits": hits}


async def _memory_read(ctx: AppContext, args: dict) -> list[dict]:
    query = args.get("Query") if "Query" in args else args.get("query")
    raw_scope = args.get("SearchScope") if "SearchScope" in args else args.get("search_scope")
    limit = opt_int(args, "Limit", 20) or 20
    limit = max(1, min(100, limit))
    if isinstance(query, str) and query.strip():
        scope = str(raw_scope or "all").strip().lower()
        if scope not in ("all", "memory", "audit", "sessions", "swarms"):
            raise ToolError("SearchScope must be one of: all, memory, audit, sessions, swarms")
        return [text(json.dumps(_cross_project_search(query.strip(), scope, limit), ensure_ascii=False, indent=2))]

    explicit_ws = args.get("Workspace") if "Workspace" in args else args.get("workspace")
    has_explicit_ws = isinstance(explicit_ws, str) and bool(explicit_ws.strip())
    if not has_explicit_ws and isinstance(raw_scope, str) and raw_scope.strip():
        scope = raw_scope.strip().lower()
        if scope not in ("all", "memory", "audit", "sessions", "swarms"):
            raise ToolError("SearchScope must be one of: all, memory, audit, sessions, swarms")
        items = memory.list_all_memories(config_dir(), ctx.guard.roots, limit=limit)
        if items:
            combined = "\n\n---\n\n".join(it["content"].strip() for it in items)
            return [
                text(
                    json.dumps(
                        {
                            "exists": True,
                            "scope": scope,
                            "count": len(items),
                            "workspace": items[0]["workspace"],
                            "last_updated": items[0]["last_updated"],
                            "next_step": items[0]["next_step"],
                            "memories": items,
                            "content": combined,
                            "resolved_by": "all_workspaces",
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                )
            ]

    ws, source = _resolve_memory_workspace(ctx, args)
    info = memory.read_memory(config_dir(), ws)
    if not info["exists"] and not has_explicit_ws and source == "default_first_workspace":
        existing = memory.list_all_memories(config_dir(), ctx.guard.roots, limit=1)
        if existing:
            top = dict(existing[0])
            top["resolved_by"] = "latest_existing_memory"
            return [text(json.dumps(top, ensure_ascii=False, indent=2))]
    info["resolved_by"] = source
    return [text(json.dumps(info, ensure_ascii=False, indent=2))]


async def _memory_update(ctx: AppContext, args: dict) -> list[dict]:
    if getattr(ctx.config, "emergency_readonly", False):
        raise ToolError("Emergency read-only stop is active; all writes are disabled.")
    ws, source = _resolve_memory_workspace(ctx, args)
    section = args.get("Section") if "Section" in args else args.get("section")
    content = args.get("Content") if "Content" in args else args.get("content")
    if not isinstance(section, str) or not section.strip():
        raise ToolError("Section is required")
    if not isinstance(content, str):
        raise ToolError("Content is required")
    changed = args.get("ChangedFiles") if "ChangedFiles" in args else args.get("changed_files")
    if changed is not None and (
        not isinstance(changed, list) or not all(isinstance(x, str) for x in changed)
    ):
        raise ToolError("ChangedFiles must be a list of strings")
    sid = current_session_id()
    res = memory.update_memory(
        config_dir(),
        ws,
        section,
        content,
        changed_files=changed,
        before_write=lambda p: record_snapshot(p, sid, "memory_update"),
    )
    ctx.sessions.record_workspace_activity(ws)
    res["resolved_by"] = source
    return [text(json.dumps(res, ensure_ascii=False, indent=2))]


def handlers() -> dict[str, Handler]:
    """The file tool handlers, keyed by tool name."""
    return {
        "read_file": _read_file,
        "write_file": _write_file,
        "edit_file": _edit_file,
        "apply_patch": _apply_patch,
        "list_dir": _list_dir,
        "read_files": _read_files,
        "code_outline": _code_outline,
        "project_summary": _project_summary,
        "memory_read": _memory_read,
        "memory_update": _memory_update,
    }
