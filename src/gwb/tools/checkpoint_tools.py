"""Directory-level snapshots and rollback for non-Git workspaces."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import time
import zipfile
from pathlib import Path
from typing import Any

from gwb.config import config_dir
from gwb.context import AppContext
from gwb.files.write import atomic_write
from gwb.tools.dispatcher import Handler, ToolError, opt_int, req, text
from gwb.tools.file_tools import check_confinement

_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,40}$")
_SKIP_DIRS = frozenset({".git", "node_modules", ".venv", "__pycache__", ".gwb-worktrees", ".gwb-swarm"})


def _dir_key(real_dir: str) -> str:
    return hashlib.sha256(real_dir.lower().encode("utf-8")).hexdigest()[:16]


def _ckpt_root(real_dir: str) -> Path:
    d = config_dir() / "checkpoints" / _dir_key(real_dir)
    d.mkdir(parents=True, exist_ok=True)
    return d


def _valid_name(raw: object) -> str:
    if not isinstance(raw, str) or not _NAME_RE.match(raw.strip()):
        raise ToolError("Name must match ^[A-Za-z0-9._-]{1,40}$")
    return raw.strip()


def _is_reparse(path: Path) -> bool:
    return path.is_symlink() or (hasattr(os.path, "isjunction") and os.path.isjunction(path))


def _scan_dir(base: Path, max_bytes: int) -> tuple[dict[str, str], list[str]]:
    manifest: dict[str, str] = {}
    skipped: list[str] = []
    for root, dirs, files in os.walk(base, followlinks=False):
        root_p = Path(root)
        dirs[:] = sorted(
            d for d in dirs if d not in _SKIP_DIRS and not _is_reparse(root_p / d)
        )
        for fname in sorted(files):
            fp = root_p / fname
            if _is_reparse(fp):
                continue
            rel = str(fp.relative_to(base)).replace("\\", "/")
            try:
                sz = fp.stat().st_size
                if sz > max_bytes:
                    skipped.append(f"{rel} ({sz} bytes > limit)")
                    continue
                with fp.open("rb") as fh:
                    h = hashlib.file_digest(fh, "sha256").hexdigest()
                manifest[rel] = h
            except OSError as exc:
                skipped.append(f"{rel} ({exc})")
    return manifest, skipped


def _create_checkpoint_sync(base: Path, name: str, max_file_mb: int) -> dict[str, Any]:
    root = _ckpt_root(str(base))
    zip_path = root / f"{name}.zip"
    meta_path = root / f"{name}.json"
    if zip_path.exists():
        raise ToolError(f"Checkpoint already exists: {name}")

    manifest, skipped = _scan_dir(base, max_file_mb * 1024 * 1024)
    tmp_zip = root / f".{name}.zip.tmp"
    actual_manifest: dict[str, str] = {}
    try:
        with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            for rel, h in sorted(manifest.items()):
                try:
                    zf.write(base / rel, rel)
                    actual_manifest[rel] = h
                except OSError as exc:
                    skipped.append(f"{rel} ({exc})")

        meta = {
            "name": name,
            "path": str(base),
            "createdAt": time.time(),
            "fileCount": len(actual_manifest),
            "skipped": skipped[:50],
            "manifest": actual_manifest,
        }
        meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp_zip, zip_path)
    finally:
        tmp_zip.unlink(missing_ok=True)
    return {
        "ok": True,
        "name": name,
        "path": str(base),
        "fileCount": len(actual_manifest),
        "skippedCount": len(skipped),
        "zipBytes": zip_path.stat().st_size,
    }


def _load_meta(base: Path, name: str) -> dict[str, Any]:
    meta_path = _ckpt_root(str(base)) / f"{name}.json"
    if not meta_path.is_file():
        raise ToolError(f"Checkpoint not found: {name}")
    return json.loads(meta_path.read_text(encoding="utf-8"))


def _diff_checkpoint_sync(base: Path, name: str, max_file_mb: int) -> dict[str, Any]:
    meta = _load_meta(base, name)
    old_m: dict[str, str] = meta.get("manifest") or {}
    cur_m, _ = _scan_dir(base, max_file_mb * 1024 * 1024)
    added = sorted(k for k in cur_m if k not in old_m)
    removed = sorted(k for k in old_m if k not in cur_m)
    modified = sorted(k for k in cur_m if k in old_m and cur_m[k] != old_m[k])
    return {
        "name": name,
        "added": added,
        "removed": removed,
        "modified": modified,
        "clean": not (added or removed or modified),
    }


def _restore_checkpoint_sync(base: Path, name: str, max_file_mb: int) -> dict[str, Any]:
    root = _ckpt_root(str(base))
    zip_path = root / f"{name}.zip"
    if not zip_path.is_file():
        raise ToolError(f"Checkpoint archive missing: {name}")
    meta = _load_meta(base, name)
    old_m: dict[str, str] = meta.get("manifest") or {}

    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            bad_member = zf.testzip()
            if bad_member is not None:
                raise ToolError(f"Checkpoint archive corrupted ({bad_member}): {name}")
    except zipfile.BadZipFile as exc:
        raise ToolError(f"Checkpoint archive corrupted: {name}") from exc

    backup_name = f"pre-restore-{int(time.time())}-{os.urandom(2).hex()}"
    backup = _create_checkpoint_sync(base, backup_name, max_file_mb)

    base_resolved = base.resolve()
    cur_m, _ = _scan_dir(base, max_file_mb * 1024 * 1024)
    removed_added = 0
    for rel in cur_m:
        if rel not in old_m:
            fp = (base / rel).resolve()
            if fp.is_relative_to(base_resolved) and fp.is_file() and not _is_reparse(fp):
                fp.unlink()
                removed_added += 1

    restored = 0
    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            member = info.filename
            if info.is_dir() or member.endswith(("/", "\\")):
                continue
            raw_target = base / member
            cur = raw_target
            has_reparse = False
            while True:
                if _is_reparse(cur):
                    has_reparse = True
                    break
                if cur == base or cur.parent == cur:
                    break
                cur = cur.parent
            if has_reparse:
                continue
            target = raw_target.resolve()
            if not target.is_relative_to(base_resolved):
                continue
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                atomic_write(str(target), zf.read(member))
            except Exception as exc:
                raise ToolError(
                    f"Checkpoint restore failed at {member}: {exc} "
                    f"(pre-restore safety backup preserved as {backup['name']})"
                ) from exc
            restored += 1

    return {
        "ok": True,
        "restoredFrom": name,
        "restoredFiles": restored,
        "removedExtraFiles": removed_added,
        "safetyBackup": backup["name"],
    }


async def _handle_workspace_checkpoint(ctx: AppContext, args: dict) -> list[dict]:
    action = str(args.get("Action") or "list").strip().lower()
    raw_path = req(args, "Path")
    max_mb = opt_int(args, "MaxFileMB", 20) or 20
    if not 1 <= max_mb <= 100:
        raise ToolError("MaxFileMB must be between 1 and 100")

    if action in ("list", "diff"):
        real = ctx.guard.resolve_read(raw_path)
        check_confinement(ctx, real, write=False)
        base = Path(real)
        if not base.is_dir():
            raise ToolError(f"Path must be an existing directory: {real}")
        if action == "list":
            root = _ckpt_root(real)
            items = []
            for mp in sorted(root.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
                try:
                    d = json.loads(mp.read_text(encoding="utf-8"))
                    items.append(
                        {
                            "name": d.get("name"),
                            "createdAt": d.get("createdAt"),
                            "fileCount": d.get("fileCount"),
                        }
                    )
                except (OSError, json.JSONDecodeError):
                    continue
            return [text(json.dumps({"path": real, "checkpoints": items}, ensure_ascii=False, indent=2))]
        name = _valid_name(args.get("Name"))
        diff = await asyncio.to_thread(_diff_checkpoint_sync, base, name, max_mb)
        return [text(json.dumps(diff, ensure_ascii=False, indent=2))]

    if ctx.config.emergency_readonly:
        raise ToolError("emergency read-only mode is active")

    real = ctx.guard.resolve_write(raw_path)
    check_confinement(ctx, real, write=True)
    base = Path(real)
    if not base.is_dir():
        raise ToolError(f"Path must be an existing directory: {real}")

    if action == "create":
        name = _valid_name(args.get("Name") or f"ckpt-{int(time.time())}")
        res = await asyncio.to_thread(_create_checkpoint_sync, base, name, max_mb)
        return [text(json.dumps(res, ensure_ascii=False, indent=2))]
    if action == "restore":
        name = _valid_name(args.get("Name"))
        res = await asyncio.to_thread(_restore_checkpoint_sync, base, name, max_mb)
        return [text(json.dumps(res, ensure_ascii=False, indent=2))]
    if action == "delete":
        name = _valid_name(args.get("Name"))
        root = _ckpt_root(real)
        removed = False
        for ext in (".zip", ".json"):
            fp = root / f"{name}{ext}"
            if fp.is_file():
                fp.unlink()
                removed = True
        if not removed:
            raise ToolError(f"Checkpoint not found: {name}")
        return [text(json.dumps({"ok": True, "deleted": name}, ensure_ascii=False))]

    raise ToolError("Action must be one of: create, list, diff, restore, delete")


def handlers() -> dict[str, Handler]:
    return {"workspace_checkpoint": _handle_workspace_checkpoint}
