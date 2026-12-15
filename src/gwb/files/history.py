"""Pre-write file snapshots and single-step restore (B-01).

Before ``write_file`` or ``edit_file`` modifies a file on disk, the
original bytes (or a "did not exist" marker for new files) are saved
under ``<config_dir>/history/<session_id>/<timestamp>-<seq>/`` together
with a ``manifest.json`` record.

Retention is capped per session at 50 entries and 200 MiB total; oldest
snapshots are pruned without ever touching workspace files.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from gwb.config import config_dir
from gwb.files.paths import PathError
from gwb.files.write import atomic_write

if TYPE_CHECKING:
    from gwb.files.access import PathGuard

MAX_ENTRIES_PER_SESSION = 50
MAX_BYTES_PER_SESSION = 200 * 1024 * 1024
MAX_SESSION_DIRS = 30

_SAFE_SID_RE = re.compile(r"[^A-Za-z0-9_.-]+")


@dataclass(frozen=True)
class SnapshotEntry:
    """Metadata for one pre-write snapshot."""

    id: str
    seq: int
    session_id: str
    timestamp: str
    created_at: float
    path: str
    operation: str
    existed: bool
    size: int
    sha256: str
    entry_dir: Path


def _sanitize_sid(sid: str) -> str:
    cleaned = _SAFE_SID_RE.sub("_", (sid or "stateless").strip())
    return cleaned or "stateless"


def history_root(base_dir: Path | None = None) -> Path:
    """Return the root directory for pre-write snapshots."""
    return (base_dir or config_dir()) / "history"


def _next_seq(session_dir: Path) -> int:
    if not session_dir.is_dir():
        return 1
    max_seq = 0
    for child in session_dir.iterdir():
        if not child.is_dir():
            continue
        parts = child.name.rsplit("-", 1)
        if len(parts) == 2 and parts[1].isdigit():
            max_seq = max(max_seq, int(parts[1]))
    return max_seq + 1


def _dir_size(path: Path) -> int:
    total = 0
    for item in path.rglob("*"):
        if item.is_file():
            try:
                total += item.stat().st_size
            except OSError:
                pass
    return total


def _prune_session(session_dir: Path, *, keep: Path | None = None) -> None:
    if not session_dir.is_dir():
        return
    entries: list[tuple[float, int, Path, int]] = []
    for child in session_dir.iterdir():
        if not child.is_dir():
            continue
        manifest = child / "manifest.json"
        created = 0.0
        seq = 0
        if manifest.is_file():
            try:
                data = json.loads(manifest.read_text(encoding="utf-8"))
                created = float(data.get("created_at", 0.0))
                seq = int(data.get("seq", 0))
            except (OSError, ValueError, TypeError):
                pass
        if created == 0.0:
            try:
                created = child.stat().st_mtime
            except OSError:
                created = 0.0
        entries.append((created, seq, child, _dir_size(child)))

    # Oldest first so we can pop from index 0, never deleting the snapshot just written.
    entries.sort(key=lambda item: (item[0], item[1], item[2].name))
    total_bytes = sum(item[3] for item in entries)
    while entries and (
        len(entries) > MAX_ENTRIES_PER_SESSION or total_bytes > MAX_BYTES_PER_SESSION
    ):
        victim_idx = next((i for i, it in enumerate(entries) if it[2] != keep), None)
        if victim_idx is None:
            break
        _, _, victim, size = entries.pop(victim_idx)
        total_bytes -= size
        shutil.rmtree(victim, ignore_errors=True)


def _prune_old_sessions(root: Path, *, keep: Path) -> None:
    if not root.is_dir():
        return
    dirs = [d for d in root.iterdir() if d.is_dir() and d != keep]
    if len(dirs) + 1 <= MAX_SESSION_DIRS:
        return
    dirs.sort(key=lambda d: d.stat().st_mtime if d.exists() else 0.0)
    excess = len(dirs) + 1 - MAX_SESSION_DIRS
    for old_dir in dirs[:excess]:
        shutil.rmtree(old_dir, ignore_errors=True)


def record_snapshot(
    path: str,
    sid: str,
    operation: str,
    *,
    base_dir: Path | None = None,
) -> SnapshotEntry:
    """Capture the current state of *path* before a write/edit/restore."""
    safe_sid = _sanitize_sid(sid)
    session_dir = history_root(base_dir) / safe_sid
    session_dir.mkdir(parents=True, exist_ok=True)
    seq = _next_seq(session_dir)
    now = time.time()
    dt = datetime.fromtimestamp(now, tz=timezone.utc).astimezone()
    ts_slug = dt.strftime("%Y%m%dT%H%M%S")
    folder_name = f"{ts_slug}-{seq:04d}"
    entry_dir = session_dir / folder_name
    entry_dir.mkdir(parents=True, exist_ok=True)

    existed = os.path.isfile(path)
    raw = b""
    sha256 = ""
    if existed:
        with open(path, "rb") as f:
            raw = f.read()
        sha256 = hashlib.sha256(raw).hexdigest()
        (entry_dir / "original.bin").write_bytes(raw)

    entry_id = f"{safe_sid}/{folder_name}"
    manifest = {
        "id": entry_id,
        "seq": seq,
        "session_id": safe_sid,
        "timestamp": dt.isoformat(timespec="seconds"),
        "created_at": now,
        "path": path,
        "operation": operation,
        "existed": existed,
        "size": len(raw),
        "sha256": sha256,
    }
    (entry_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    _prune_session(session_dir, keep=entry_dir)
    _prune_old_sessions(session_dir.parent, keep=session_dir)
    return SnapshotEntry(
        id=entry_id,
        seq=seq,
        session_id=safe_sid,
        timestamp=manifest["timestamp"],
        created_at=now,
        path=path,
        operation=operation,
        existed=existed,
        size=len(raw),
        sha256=sha256,
        entry_dir=entry_dir,
    )


def _load_entry(entry_dir: Path) -> SnapshotEntry | None:
    manifest_path = entry_dir / "manifest.json"
    if not manifest_path.is_file():
        return None
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        return SnapshotEntry(
            id=str(data["id"]),
            seq=int(data["seq"]),
            session_id=str(data["session_id"]),
            timestamp=str(data["timestamp"]),
            created_at=float(data["created_at"]),
            path=str(data["path"]),
            operation=str(data["operation"]),
            existed=bool(data["existed"]),
            size=int(data["size"]),
            sha256=str(data.get("sha256", "")),
            entry_dir=entry_dir,
        )
    except (OSError, KeyError, ValueError, TypeError):
        return None


def list_snapshots(
    sid: str | None = None,
    *,
    limit: int = 50,
    base_dir: Path | None = None,
) -> list[SnapshotEntry]:
    """Return snapshots newest-first for *sid* (or all sessions if None)."""
    root = history_root(base_dir)
    if not root.is_dir():
        return []
    if sid is not None:
        session_dirs = [root / _sanitize_sid(sid)]
    else:
        session_dirs = [d for d in root.iterdir() if d.is_dir()]

    out: list[SnapshotEntry] = []
    for sdir in session_dirs:
        if not sdir.is_dir():
            continue
        for child in sdir.iterdir():
            if not child.is_dir():
                continue
            entry = _load_entry(child)
            if entry is not None:
                out.append(entry)
    out.sort(key=lambda e: (e.created_at, e.seq), reverse=True)
    return out[:limit]


def restore_snapshot(
    entry_id: str,
    guard: PathGuard | None = None,
    *,
    base_dir: Path | None = None,
) -> str:
    """Restore the file recorded in snapshot *entry_id* to its original path.

    Only accepts a snapshot id (``<session_id>/<folder>``); the target
    path always comes from the manifest and is validated through *guard*
    when provided.  Restoring also records a ``restore`` snapshot of the
    current state so the restore itself is reversible.
    """
    parts = entry_id.strip().split("/")
    if len(parts) != 2 or any(p in ("", ".", "..") or "\\" in p for p in parts):
        raise PathError(f"invalid snapshot id: {entry_id!r}")
    root = history_root(base_dir)
    entry_dir = root / parts[0] / parts[1]
    entry = _load_entry(entry_dir)
    if entry is None:
        raise PathError(f"snapshot not found: {entry_id}")

    target = guard.resolve_write(entry.path) if guard is not None else entry.path
    record_snapshot(target, entry.session_id, "restore", base_dir=base_dir)

    if entry.existed:
        blob_path = entry.entry_dir / "original.bin"
        if not blob_path.is_file():
            raise PathError(f"snapshot payload missing: {entry_id}")
        data = blob_path.read_bytes()
        parent = os.path.dirname(target)
        if parent:
            os.makedirs(parent, exist_ok=True)
        atomic_write(target, data)
        return f"restored {target} ({len(data)} bytes) from {entry.id}"

    if os.path.exists(target):
        try:
            os.unlink(target)
        except OSError as exc:
            raise PathError(f"cannot remove {target}: {exc.strerror or exc}") from exc
    return f"removed newly created {target} (restored from {entry.id})"
