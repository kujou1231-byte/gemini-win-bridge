"""Shared background Task holder and bounded JSON state persistence."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, Coroutine

from gwb.config import config_dir
from gwb.files.write import atomic_write

_BG_TASKS: set[asyncio.Task[Any]] = set()
_TRANSIENT_WEB_MARKERS = (
    "driver_busy",
    "still generating",
    "occupied",
    "busy",
    "timeout",
    "timed out",
    "超时",
    "mcp_chip_missing",
)


def is_transient_web_error(exc: BaseException) -> bool:
    """Return True for transient browser/chat contention errors safe to retry."""
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return True
    msg = str(exc).lower()
    return any(m in msg for m in _TRANSIENT_WEB_MARKERS)


def spawn_bg(coro: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
    """Create a background task and retain a strong reference until completion."""
    task = asyncio.create_task(coro)
    _BG_TASKS.add(task)
    task.add_done_callback(_BG_TASKS.discard)
    return task


class JsonStateStore:
    """In-memory cache + bounded JSON file store under ``config_dir()/<subdir>``."""

    def __init__(
        self,
        subdir: str,
        id_key: str,
        *,
        active_statuses: tuple[str, ...] = ("running",),
        max_saved: int = 50,
    ) -> None:
        self.subdir = subdir
        self.id_key = id_key
        self.active_statuses = active_statuses
        self.max_saved = max_saved
        self.cache: dict[str, dict[str, Any]] = {}

    def dir(self) -> Path:
        d = config_dir() / self.subdir
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _prune(self) -> None:
        finished = [
            (float(st.get("startedAt") or 0.0), item_id)
            for item_id, st in self.cache.items()
            if st.get("status") not in self.active_statuses
        ]
        if len(finished) > self.max_saved:
            finished.sort()
            for _, item_id in finished[: len(finished) - self.max_saved]:
                self.cache.pop(item_id, None)
        try:
            files = sorted(self.dir().glob("*.json"), key=lambda p: p.stat().st_mtime)
            if len(files) > self.max_saved:
                for old_f in files[: len(files) - self.max_saved]:
                    old_f.unlink(missing_ok=True)
        except OSError:
            pass

    def save(self, state: dict[str, Any], *, persist: bool = True) -> None:
        if not persist:
            return
        item_id = state[self.id_key]
        self.cache[item_id] = state
        try:
            atomic_write(
                str(self.dir() / f"{item_id}.json"),
                json.dumps(state, ensure_ascii=False, indent=2).encode("utf-8"),
            )
        except OSError:
            pass
        if state.get("status") not in self.active_statuses:
            self._prune()

    def _normalize_disk_record(self, data: dict[str, Any]) -> dict[str, Any]:
        item_id = str(data.get(self.id_key) or "")
        if item_id and item_id in self.cache:
            return self.cache[item_id]
        if data.get("status") in self.active_statuses:
            copy = dict(data)
            copy["status"] = "interrupted"
            copy.setdefault("interruptedReason", "server restarted while task was active")
            return copy
        return data

    def load(self, item_id: str) -> dict[str, Any] | None:
        if item_id in self.cache:
            return self.cache[item_id]
        path = self.dir() / f"{item_id}.json"
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return self._normalize_disk_record(data) if isinstance(data, dict) else None

    def list_recent(self, limit: int = 10) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for f in sorted(self.dir().glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)[:limit]:
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    items.append(self._normalize_disk_record(data))
            except (OSError, json.JSONDecodeError):
                continue
        return items
