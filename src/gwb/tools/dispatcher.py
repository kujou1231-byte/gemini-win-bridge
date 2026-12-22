"""The tool dispatcher: session binding, audit and error normalization.

Every tool call — whether it arrives over HTTP, stdio, or as a callback
from a Code Mode subprocess — goes through :meth:`Dispatcher.call`.  The
dispatcher binds the caller's session id, invokes the handler, converts
exceptions into model-facing error blocks and records every call in the
audit log with a compact result summary.  Handlers therefore never wrap
their own work in ``try/except``: they raise :class:`ToolError` (or let
``PathError``/``ValueError``/``ConfigError`` escape) and the dispatcher
does the rest.

Content blocks handed back to callers are only ever ``text`` or
``image``; the audit log stores a summarized copy of them (first
:data:`AUDIT_SUMMARY_CHARS` characters per text block, and the base64
*length* instead of the image body), so the log never grows with a
large read.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import inspect
import json
import os
from pathlib import Path
import re
import time
from typing import Awaitable, Callable

from gwb.config import ConfigError, config_dir
from gwb.constants import (
    AUDIT_SUMMARY_CHARS,
    TURN_AUTO_CONTINUE_AT,
    TURN_AUTO_CONTINUE_MAX_HOPS,
    TURN_AUTO_CONTINUE_RETRY_DELAYS_S,
    TURN_BG_POLL_S,
    TURN_BG_WAIT_MAX_S,
    TURN_CALL_WARN_AT,
    TURN_WINDOW_GAP_S,
)
from gwb.context import AppContext
from gwb.files.paths import PathError
from gwb.i18n import t
from gwb.runtime.session import (
    bind_readonly,
    bind_session,
    current_session_id,
    reset_readonly,
    reset_session,
)

#: What a tool handler looks like: async, receives the app context and
#: the call's arguments, and returns a list of content blocks.
Handler = Callable[[AppContext, dict], Awaitable[list[dict]]]
_SUPPRESS_TURN_COUNT: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "gwb_suppress_turn_count", default=False
)


@contextlib.contextmanager
def suppress_turn_count():
    tok = _SUPPRESS_TURN_COUNT.set(True)
    try:
        yield
    finally:
        _SUPPRESS_TURN_COUNT.reset(tok)


class ToolError(Exception):
    """A user-facing tool failure; ``str(e)`` is shown to the model."""


def text(s: str) -> dict:
    """Build a text content block."""
    return {"type": "text", "text": s}


_OUTBOUND_REDACT_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"),
        "[REDACTED_PRIVATE_KEY]",
    ),
    (
        re.compile(r"(?im)^((?:set-)?cookie\s*:\s*)(?=[^\r\n]*=)[^\r\n]{16,}"),
        r"\1[REDACTED_COOKIE]",
    ),
    (
        re.compile(
            r"(?i)\b(sessionid|sessionid_ss|sid_tt|sid_guard|ttwid|passport_csrf_token|odin_tt|csrf_session_id)\s*=\s*([A-Za-z0-9._~%+-]{12,})"
        ),
        r"\1=[REDACTED]",
    ),
    (
        re.compile(r"(?i)\b(authorization\s*:\s*(?:bearer|basic)\s+)([A-Za-z0-9._~+/=-]{16,})"),
        r"\1[REDACTED_TOKEN]",
    ),
    (
        re.compile(
            r"""(?i)(["'](?:cookie|cookies|sessionid|sid_tt|ttwid|access_token|refresh_token|private_key)["']\s*:\s*["'])([^"'\r\n]{24,})(["'])"""
        ),
        r"\1[REDACTED]\3",
    ),
    (
        re.compile(
            r"\b(?:sk-[A-Za-z0-9_-]{20,}|(?:ghp|gho|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_]{20,}|AIza[0-9A-Za-z_-]{30,})\b"
        ),
        "[REDACTED_SECRET]",
    ),
)


def redact_secrets(text_val: str) -> str:
    """Redact credential literals from outbound MCP tool text without touching local files."""
    out = text_val
    for pattern, repl in _OUTBOUND_REDACT_RULES:
        out = pattern.sub(repl, out)
    return out


def redact_output_blocks(blocks: list[dict]) -> list[dict]:
    """Return a copy of *blocks* with text blocks redacted when secrets appear."""
    res: list[dict] = []
    changed = False
    for b in blocks:
        if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str):
            red = redact_secrets(b["text"])
            if red != b["text"]:
                nb = dict(b)
                nb["text"] = red
                res.append(nb)
                changed = True
                continue
        res.append(b)
    return res if changed else blocks


def req(args: dict, key: str) -> str:
    """The required argument *key* as a string.

    Strings pass through; numbers (bools excluded) are stringified.
    A missing, ``None`` or otherwise unconvertible value raises
    ``ToolError("<key> is required")``.
    """
    value = args.get(key)
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    raise ToolError(f"{key} is required")


def opt_int(args: dict, key: str, default: int | None) -> int | None:
    """Optional integer argument *key*, defaulting to *default*.

    Accepts a real ``int`` or a pure-digit string; anything else
    (including booleans and floats) raises
    ``ToolError("<key> must be an integer")``.
    """
    value = args.get(key)
    if value is None:
        return default
    if isinstance(value, bool):
        raise ToolError(f"{key} must be an integer")
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isascii() and value.isdigit():
        return int(value)
    raise ToolError(f"{key} must be an integer")


def opt_bool(args: dict, key: str, default: bool) -> bool:
    """Optional boolean argument *key*, defaulting to *default*.

    Accepts a real ``bool`` or the strings ``"true"``/``"false"``
    (case-insensitive); anything else raises
    ``ToolError("<key> must be a boolean")``.
    """
    value = args.get(key)
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low == "true":
            return True
        if low == "false":
            return False
    raise ToolError(f"{key} must be a boolean")


def summarize(blocks: list[dict]) -> list[dict]:
    """A log-safe copy of *blocks*.

    Text blocks keep only their first ``AUDIT_SUMMARY_CHARS``
    characters; image blocks are reduced to their base64 length, so the
    image body never enters the audit log.
    """
    out: list[dict] = []
    for block in blocks:
        if block.get("type") == "text":
            out.append(
                {"type": "text", "text": str(block.get("text", ""))[:AUDIT_SUMMARY_CHARS]}
            )
        elif block.get("type") == "image":
            out.append({"type": "image", "bytes": len(block.get("data") or "")})
        else:
            out.append({"type": block.get("type")})
    return out


_HINT_STOPWORDS = frozenset(
    {
        "src",
        "bin",
        "tmp",
        "txt",
        "json",
        "status",
        "true",
        "false",
        "list",
        "done",
        "none",
        "null",
        "path",
        "paths",
        "file",
        "files",
        "read",
        "write",
        "edit",
        "python",
        "powershell",
        "cmd",
        "exe",
        "utf",
        "utf8",
        "line",
        "lines",
        "start",
        "end",
        "action",
        "query",
        "pattern",
        "users",
        "appdata",
        "local",
        "roaming",
        "program",
        "windows",
        "下载",
        "documents",
        "desktop",
        "gemini",
        "scripts",
        "script",
        "artifacts",
        "artifact",
        "output",
        "outputs",
        "logs",
        "log",
        "data",
        "tools",
        "config",
        "programs",
        "python.exe",
        "python3.exe",
        "node.exe",
        "pwsh.exe",
        "powershell.exe",
        "cmd.exe",
        "git.exe",
        "cargo.exe",
        "bash.exe",
    }
)

_INTERPRETER_EXES = frozenset(
    {
        "python.exe",
        "python3.exe",
        "node.exe",
        "powershell.exe",
        "pwsh.exe",
        "cmd.exe",
        "bash.exe",
    }
)
_PY_VER_RE = re.compile(r"^python3\d*$", re.IGNORECASE)


_PATH_IN_TEXT_RE = re.compile(r"(?:[A-Za-z]:[\\/]+|/)[^\s\"'<>|;,()`]+")
_QUOTED_PATH_RE = re.compile(r"""['"]([A-Za-z]:[\\/][^'"\r\n]+)['"]""")
_INTERPRETER_EXE_RE = re.compile(
    r"(?:^|[\\/])(?:python\d*(?:\.\d+)?|node|pwsh|powershell|cmd|git|bash|sh)(?:\.exe)?$",
    re.IGNORECASE,
)
_TOOL_PATH_MARKERS = ("\\appdata\\local\\programs\\", "\\program files", "\\windows\\", "\\pnpm-node", "\\.venv\\")


def _is_tool_or_interpreter_path(p: str) -> bool:
    norm = p.replace("/", "\\").strip()
    if not norm or _INTERPRETER_EXE_RE.search(norm):
        return True
    low = norm.lower()
    return any(m in low for m in _TOOL_PATH_MARKERS)


def _extract_command_project_path(text_val: str) -> str | None:
    """Pick the first business/project path from shell/code text, skipping interpreters."""
    snippet = text_val[:4000]
    candidates = [*_QUOTED_PATH_RE.findall(snippet), *_PATH_IN_TEXT_RE.findall(snippet)]
    for cand in candidates:
        cleaned = cand.strip().rstrip(".,;:")
        if not cleaned or _is_tool_or_interpreter_path(cleaned):
            continue
        segs = [s for s in re.split(r"[\\/]+", cleaned.strip("\\/ ")) if s and not s.endswith(":")]
        if not segs or (len(segs) == 1 and len(segs[0]) <= 2 and not os.path.isdir(cleaned)):
            continue
        return cleaned
    return None


def _iter_autopilot_step_args(args: dict) -> list[dict]:
    """Extract nested step arg dicts from ``autopilot_run`` ``Steps`` (dict or JSON string)."""
    steps = args.get("Steps") or args.get("steps")
    if not isinstance(steps, list):
        return []
    out: list[dict] = []
    for item in steps[:20]:
        if not isinstance(item, dict):
            continue
        raw = item.get("Args")
        if raw is None:
            raw = item.get("args")
        if isinstance(raw, dict):
            out.append(raw)
        elif isinstance(raw, str) and raw.strip():
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    out.append(parsed)
            except ValueError:
                pass
    return out


def _extract_explicit_chat_id(name: str, args: dict) -> str | None:
    """Extract an explicit Gemini Web chat id from direct or autopilot tool arguments."""
    if not isinstance(args, dict):
        return None
    for src in (args, *_iter_autopilot_step_args(args)):
        for key in ("ChatId", "chatId", "MainChatId", "mainChatId"):
            val = src.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        if name == "gemini_web_agents" or src.get("Tool") == "gemini_web_agents":
            prompt_val = src.get("Prompt") or src.get("prompt")
            if isinstance(prompt_val, str):
                m = re.search(r"(?:ChatId|chat_id|MainChatId)\s*[:=]\s*([A-Za-z0-9_-]{6,})", prompt_val)
                if m:
                    return m.group(1)
    return None


def _extract_explicit_cdp_url(args: dict) -> str | None:
    """Extract an explicit CDP URL from direct or autopilot tool arguments."""
    if not isinstance(args, dict):
        return None
    for src in (args, *_iter_autopilot_step_args(args)):
        for key in ("CdpUrl", "cdpUrl", "cdp_url"):
            val = src.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return None


def _extract_turn_hints(args: dict) -> list[str]:
    """Extract compact path/identifier hints from tool args for matching target web chat."""
    if not isinstance(args, dict):
        return []
    # Only path-like strings: generic code words (import/print/...) would match unrelated chats.
    paths: list[str] = []
    sources = [args, *_iter_autopilot_step_args(args)]
    for src in sources:
        for key in ("Path", "path", "Workspace", "workspace", "Workdir", "workdir", "RepoPath"):
            val = src.get(key)
            if isinstance(val, str) and val.strip():
                paths.append(val[:300])
        paths_val = src.get("Paths") or src.get("paths")
        if isinstance(paths_val, list):
            paths.extend(p[:300] for p in paths_val[:4] if isinstance(p, str) and p.strip())
        for key in ("CommandLine", "code"):
            val = src.get(key)
            if isinstance(val, str):
                paths.extend(_PATH_IN_TEXT_RE.findall(val[:4000]))
    hints: list[str] = []
    seen: set[str] = set()
    os_user = (os.environ.get("USERNAME") or os.environ.get("USER") or Path.home().name or "").strip().lower()

    def _add(tok: str) -> None:
        tok = tok.strip(".*+-")
        low = tok.lower()
        if (
            3 <= len(tok) <= 48
            and low not in _HINT_STOPWORDS
            and (not os_user or low != os_user)
            and not _PY_VER_RE.match(low)
            and not tok.isdigit()
            and low not in seen
        ):
            seen.add(low)
            hints.append(tok)

    for p in paths:
        segs = [s for s in re.split(r"[\\/]+", p.strip("\\/ ")) if s and not s.endswith(":")]
        if not segs or segs[-1].lower() in _INTERPRETER_EXES:
            continue
        for seg in [*segs[:3], *segs[-2:]]:
            _add(seg)
    for src in sources:
        for key in ("Pattern", "Query"):
            val = src.get(key)
            if isinstance(val, str):
                _add(val.strip()[:48])
    return hints[-12:]


class _TurnState:
    """Auto-continue bookkeeping for one workspace's web chat turn."""

    def __init__(self) -> None:
        self.calls = 0
        self.last_ts = 0.0
        self.hints: list[str] = []
        self.waiting: list = []
        self.hops = 0
        self.chat_id: str | None = None
        self.cdp_url: str | None = None
        self.task: asyncio.Task | None = None


class Dispatcher:
    """Routes tool calls to handlers with auditing and error handling."""

    def __init__(
        self, ctx: AppContext, handlers: dict[str, Handler], *, readonly: bool = False
    ) -> None:
        self._ctx = ctx
        self._handlers = handlers
        self._readonly = readonly
        # Turn state per workspace: parallel web chats on different projects must not cancel each other's
        # debounced continue check or mix their path hints.
        self._cur = _TurnState()
        self._cur_key = "_"
        self._turns: dict[str, _TurnState] = {"_": self._cur}
        self._auto_continue_fn: Callable[..., Awaitable[dict]] | None = None
        self._last_cleanup = 0.0

    # Back-compat views of the current (most recently active) turn state.
    _turn_calls = property(lambda s: s._cur.calls, lambda s, v: setattr(s._cur, "calls", v))
    _turn_last_ts = property(lambda s: s._cur.last_ts, lambda s, v: setattr(s._cur, "last_ts", v))
    _turn_hints = property(lambda s: s._cur.hints, lambda s, v: setattr(s._cur, "hints", v))
    _waiting = property(lambda s: s._cur.waiting, lambda s, v: setattr(s._cur, "waiting", v))
    _auto_hops = property(lambda s: s._cur.hops, lambda s, v: setattr(s._cur, "hops", v))
    _auto_task = property(lambda s: s._cur.task, lambda s, v: setattr(s._cur, "task", v))

    def tool_names(self) -> list[str]:
        """The registered tool names, in registration order."""
        return list(self._handlers)

    def _save_pending(
        self,
        pending: bool,
        hints: list[str] | None = None,
        bucket_key: str | None = None,
        chat_id: str | None = None,
        cdp_url: str | None = None,
    ) -> None:
        # Persisted per project bucket so parallel web chats never overwrite each other's pending state.
        try:
            path = config_dir() / "auto_continue_state.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            buckets: dict[str, dict] = {}
            try:
                old = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(old, dict) and isinstance(old.get("buckets"), dict):
                    buckets = {
                        str(k): v
                        for k, v in old["buckets"].items()
                        if isinstance(v, dict) and v.get("pending")
                    }
            except (OSError, ValueError):
                pass
            now = time.time()
            bkey = bucket_key or self._cur_key
            cur_hints = list(hints) if hints is not None else list(self._turn_hints)
            cur_cid = chat_id if chat_id is not None else getattr(self._turns.get(bkey, self._cur), "chat_id", None)
            cur_cdp = cdp_url if cdp_url is not None else getattr(self._turns.get(bkey, self._cur), "cdp_url", None)
            if pending:
                entry = {"pending": True, "last_call_wall": now, "hints": cur_hints}
                if cur_cid:
                    entry["chatId"] = cur_cid
                if cur_cdp:
                    entry["cdpUrl"] = cur_cdp
                buckets[bkey] = entry
            else:
                buckets.pop(bkey, None)
            if buckets:
                latest_key = max(buckets, key=lambda k: float(buckets[k].get("last_call_wall") or 0.0))
                top_hints = list(buckets[latest_key].get("hints") or [])
                top_wall = float(buckets[latest_key].get("last_call_wall") or now)
            else:
                top_hints = []
                top_wall = now
            path.write_text(
                json.dumps(
                    {
                        "pending": bool(buckets),
                        "last_call_wall": top_wall,
                        "hints": top_hints,
                        "buckets": buckets,
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
        except OSError:
            pass

    def resume_pending_auto_continue(self, max_age_s: float = 600.0) -> bool:
        """On startup, re-schedule continue checks that a previous process left pending."""
        if self._readonly or not self._ctx.config.auto_continue_on_turn_limit or self._ctx.config.emergency_readonly:
            return False
        try:
            data = json.loads((config_dir() / "auto_continue_state.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        if not isinstance(data, dict):
            return False
        now = time.time()
        buckets = data.get("buckets")
        if isinstance(buckets, dict):
            resumed = False
            for bkey, entry in list(buckets.items()):
                if not isinstance(entry, dict) or not entry.get("pending"):
                    continue
                if now - float(entry.get("last_call_wall") or 0) > max_age_s:
                    self._save_pending(False, [], bucket_key=str(bkey))
                    continue
                st = self._turns.setdefault(str(bkey), _TurnState())
                st.hints = [h for h in entry.get("hints") or [] if isinstance(h, str)][-12:]
                raw_cid = entry.get("chatId")
                st.chat_id = str(raw_cid).strip() if isinstance(raw_cid, str) and raw_cid.strip() else None
                raw_cdp = entry.get("cdpUrl")
                st.cdp_url = str(raw_cdp).strip() if isinstance(raw_cdp, str) and raw_cdp.strip() else None
                self._cur = st
                self._cur_key = str(bkey)
                self._schedule_auto_continue(bucket_key=str(bkey))
                resumed = True
            return resumed
        if not data.get("pending"):
            return False
        if now - float(data.get("last_call_wall") or 0) > max_age_s:
            self._save_pending(False)
            return False
        self._turn_hints = [h for h in data.get("hints") or [] if isinstance(h, str)][-12:]
        self._schedule_auto_continue()
        return True

    def _lookup_waitable(self, name: str, payload: dict):
        """The live Task/Execution behind a 'running' result (daemons excluded: they never finish)."""
        try:
            if name in ("run_command", "manage_task") and payload.get("taskId"):
                tid = str(payload["taskId"])
                task = self._ctx.session().tasks.get(tid)
                if task is None and getattr(self._ctx.config, "session_claims", "workspace") != "strict":
                    for reg in self._ctx.sessions.workspace_tasks.values():
                        task = reg.get(tid)
                        if task is not None:
                            break
                return task if task is not None and not task.daemon else None
            if payload.get("execution_id") and self._ctx.executions is not None:
                return self._ctx.executions.get(str(payload["execution_id"]))
        except Exception:
            return None
        return None

    def _schedule_auto_continue(self, bucket_key: str | None = None) -> None:
        bkey = bucket_key or self._cur_key
        st = self._turns.setdefault(bkey, self._cur)
        if st.task is not None and not st.task.done():
            st.task.cancel()
        hints_snapshot = list(st.hints)
        chat_id_snapshot = st.chat_id
        cdp_url_snapshot = st.cdp_url
        self._save_pending(
            True,
            hints_snapshot,
            bucket_key=bkey,
            chat_id=chat_id_snapshot,
            cdp_url=cdp_url_snapshot,
        )

        async def _runner() -> None:
            cancelled = False
            try:
                # Background task still running: wait for it to end, then wake the chat with the outcome.
                waited = [w for w in st.waiting if getattr(w, "status", "") == "running"]
                deadline = time.monotonic() + TURN_BG_WAIT_MAX_S
                while any(getattr(w, "status", "") == "running" for w in waited) and time.monotonic() < deadline:
                    await asyncio.sleep(TURN_BG_POLL_S)
                st.waiting = [w for w in st.waiting if getattr(w, "status", "") == "running"]
                fn = self._auto_continue_fn
                if fn is None:
                    from gwb.tools import gemini_web_tools

                    fn = gemini_web_tools.trigger_auto_continue
                kwargs: dict = {"require_incomplete_reply": True}
                supports_fallback = False
                supports_cdp_url = False
                latest_cid = st.chat_id or chat_id_snapshot
                latest_cdp = st.cdp_url or cdp_url_snapshot
                try:
                    sig = inspect.signature(fn)
                    any_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
                    if "context_hints" in sig.parameters or any_kw:
                        kwargs["context_hints"] = hints_snapshot
                    if latest_cid and ("chat_id" in sig.parameters or any_kw):
                        kwargs["chat_id"] = latest_cid
                    if "cdp_url" in sig.parameters or any_kw:
                        supports_cdp_url = True
                        if latest_cdp:
                            kwargs["cdp_url"] = latest_cdp
                    if "allow_unmatched_fallback" in sig.parameters or any_kw:
                        supports_fallback = True
                    if waited and ("prompt" in sig.parameters or any_kw):
                        done = "；".join(
                            f"{getattr(w, 'id', '?')} {getattr(w, 'status', '?')}"
                            + (f" exit={w.exit_code}" if getattr(w, "exit_code", None) is not None else "")
                            for w in waited
                        )
                        kwargs["prompt"] = f"后台任务已结束（{done}），继续。"
                except (TypeError, ValueError):
                    pass
                # The stopped reply may not be written/synced yet at the first look: re-check, never give up after one try.
                idx = 0
                busy_retries = 0
                next_delay: float | None = None
                while idx < len(TURN_AUTO_CONTINUE_RETRY_DELAYS_S):
                    delay = next_delay if next_delay is not None else TURN_AUTO_CONTINUE_RETRY_DELAYS_S[idx]
                    next_delay = None
                    call_kwargs = dict(kwargs)
                    cur_cid = st.chat_id or chat_id_snapshot
                    if cur_cid and "chat_id" in call_kwargs:
                        call_kwargs["chat_id"] = cur_cid
                    elif cur_cid and "chat_id" not in call_kwargs:
                        try:
                            sig = inspect.signature(fn)
                            any_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
                            if "chat_id" in sig.parameters or any_kw:
                                call_kwargs["chat_id"] = cur_cid
                        except (TypeError, ValueError):
                            pass
                    cur_cdp = st.cdp_url or cdp_url_snapshot
                    if cur_cdp and supports_cdp_url:
                        call_kwargs["cdp_url"] = cur_cdp
                    if supports_fallback:
                        call_kwargs["allow_unmatched_fallback"] = (
                            (not hints_snapshot)
                            and (not waited)
                            and (idx == len(TURN_AUTO_CONTINUE_RETRY_DELAYS_S) - 1)
                        )
                    if self._auto_continue_fn is None and browser_tools._connect_cdp is browser_tools._ORIG_CONNECT_CDP:
                        from gwb.tools import gemini_web_tools as _gwt

                        target_cdp = (
                            cur_cdp
                            or (_gwt.resolve_chat_cdp_url(cur_cid) if cur_cid else None)
                            or browser_tools.DEFAULT_CDP_URL
                        )
                        reachable, newly_tripped = await asyncio.to_thread(
                            browser_tools.cdp_port_reachable_cached, target_cdp
                        )
                        if not reachable:
                            if newly_tripped:
                                self._ctx.audit.add(
                                    "auto_continue",
                                    "auto_continue_skip",
                                    {"chatId": cur_cid, "cdpUrl": target_cdp},
                                    False,
                                    "cdp_unavailable",
                                    event="auto_continue_skip",
                                )
                            return
                    res = await fn(self._ctx, delay_s=delay, **call_kwargs)
                    if isinstance(res, dict) and res.get("sent"):
                        st.hops += 1
                        st.calls = 0
                        st.hints.clear()
                        return
                    skipped = res.get("skipped") if isinstance(res, dict) else None
                    if skipped == "driver_busy" and busy_retries < 3:
                        busy_retries += 1
                        next_delay = 15.0
                        continue
                    if skipped in (
                        "emergency_readonly",
                        "captcha_cooldown",
                        "awaiting_user_permission",
                        "chat_id_required_unmatched",
                        "cdp_port_mismatch",
                        "cdp_unavailable",
                    ) or (
                        isinstance(skipped, str) and skipped.startswith(("captcha:", "risk:", "not_logged_in"))
                    ):
                        return
                    idx += 1
            except asyncio.CancelledError:
                cancelled = True
                raise
            except Exception:
                pass
            finally:
                if not cancelled:
                    self._save_pending(False, [], bucket_key=bkey)

        st.task = asyncio.create_task(_runner())

    def _turn_bucket_for_args(self, name: str, call_args: dict) -> str | None:
        raw_p: str | None = None
        for src in (call_args, *_iter_autopilot_step_args(call_args)):
            for k in ("Path", "path", "Workspace", "workspace", "Workdir", "workdir", "RepoPath"):
                v = src.get(k)
                if isinstance(v, str) and v.strip():
                    raw_p = v.strip()
                    break
            if raw_p is None:
                for list_k in ("Paths", "paths"):
                    pv = src.get(list_k)
                    if isinstance(pv, list) and pv and isinstance(pv[0], str) and pv[0].strip():
                        raw_p = pv[0].strip()
                        break
            if raw_p is None:
                patches = src.get("Patches") or src.get("patches")
                if isinstance(patches, list) and patches and isinstance(patches[0], dict):
                    pv0 = patches[0].get("Path")
                    if isinstance(pv0, str) and pv0.strip():
                        raw_p = pv0.strip()
            if raw_p is None:
                for k in ("CommandLine", "code"):
                    v = src.get(k)
                    if isinstance(v, str) and v:
                        picked = _extract_command_project_path(v)
                        if picked:
                            raw_p = picked
                            break
            if raw_p is not None:
                break
        if raw_p is None:
            if name in ("poll_execution", "manage_task"):
                return None
            if (
                self._cur.task is not None
                and not self._cur.task.done()
                and time.monotonic() - self._cur.last_ts > 3.0
            ):
                return "_global"
            return None

        try:
            ws = self._ctx.guard.workspace_for(raw_p)
        except Exception:
            ws = None
        if not ws:
            return None
        # When roots are bare drive letters (C:\, D:\), bucket by top project folder so
        # two parallel chats on the same drive never cancel each other's auto-continue.
        if len(ws.rstrip("\\/")) <= 2:
            try:
                from gwb.files.paths import resolve_real

                real = resolve_real(os.path.expanduser(raw_p))
            except Exception:
                real = raw_p
            if os.path.isfile(real) or (not os.path.isdir(real) and "." in os.path.basename(real)):
                real = os.path.dirname(real)
            parts = [p for p in real.replace("/", "\\").split("\\") if p]
            if len(parts) >= 2:
                return "\\".join(parts[:3]).lower()
        return ws

    def _track_turn_call(self, name: str, call_args: dict, blocks: list[dict], ok: bool) -> None:
        if (
            self._readonly
            or _SUPPRESS_TURN_COUNT.get()
            or not self._ctx.config.auto_continue_on_turn_limit
            or self._ctx.config.emergency_readonly
        ):
            return
        explicit_cid = _extract_explicit_chat_id(name, call_args)
        explicit_cdp = _extract_explicit_cdp_url(call_args)
        if explicit_cid:
            try:
                setattr(self._ctx, "_last_bound_chat_id", explicit_cid)
                setattr(self._ctx, "_last_bound_chat_ts", time.monotonic())
            except Exception:
                pass
        if explicit_cdp:
            try:
                setattr(self._ctx, "_last_cdp_url", explicit_cdp)
            except Exception:
                pass
        if (
            name == "gemini_web_agents"
            and str(call_args.get("Action") or "").strip().lower() == "auto_continue"
        ):
            if self._auto_task is not None and not self._auto_task.done():
                self._auto_task.cancel()
            if explicit_cid:
                for bkey_other, st_other in list(self._turns.items()):
                    if st_other.chat_id == explicit_cid:
                        if st_other.task is not None and not st_other.task.done():
                            st_other.task.cancel()
                        self._save_pending(False, [], bucket_key=bkey_other, chat_id=explicit_cid)
            return

        ws_key = self._turn_bucket_for_args(name, call_args)
        if ws_key:
            self._cur = self._turns.setdefault(ws_key, _TurnState())
            self._cur_key = ws_key
        now = time.monotonic()
        if explicit_cdp:
            self._cur.cdp_url = explicit_cdp
        if explicit_cid:
            self._cur.chat_id = explicit_cid
            for st_other in self._turns.values():
                if st_other is not self._cur and st_other.chat_id is None and (now - st_other.last_ts) <= 90.0:
                    st_other.chat_id = explicit_cid
        if self._turn_last_ts > 0.0:
            gap = now - self._turn_last_ts
            if gap > 600.0:
                self._auto_hops = 0
            if gap > TURN_WINDOW_GAP_S:
                self._turn_calls = 0
                self._turn_hints.clear()
        self._turn_calls += 1
        self._turn_last_ts = now
        existing_low = {h.lower() for h in self._turn_hints}
        for h in _extract_turn_hints(call_args):
            if h.lower() not in existing_low:
                self._turn_hints.append(h)
                existing_low.add(h.lower())
        if len(self._turn_hints) > 12:
            self._turn_hints = self._turn_hints[-12:]

        if ok and self._turn_calls == TURN_CALL_WARN_AT:
            blocks.append(
                text(
                    f"[gwb] 本轮已连续调用 {TURN_CALL_WARN_AT} 次工具，临近网页端单轮上限：请把剩余多步合并进 1 次 "
                    "execute/autopilot_run，或调用 gemini_web_agents(Action='auto_continue')"
                    "（停止后本地也会自动防抖续跑）。"
                )
            )
        is_running_exec = False
        if ok and name in ("execute", "poll_execution", "run_command", "manage_task") and blocks:
            raw_txt = str(blocks[0].get("text") or "")
            try:
                payload = json.loads(raw_txt)
            except ValueError:
                payload = None
            if isinstance(payload, dict) and payload.get("status") == "running":
                waitable = self._lookup_waitable(name, payload)
                if name not in ("run_command", "manage_task") or waitable is not None:
                    is_running_exec = True
                if waitable is not None and all(w is not waitable for w in self._waiting):
                    self._waiting.append(waitable)
            elif name not in ("run_command", "manage_task") and ('"status": "running"' in raw_txt or '"status":"running"' in raw_txt):
                is_running_exec = True
        if (
            self._turn_calls >= TURN_AUTO_CONTINUE_AT or is_running_exec
        ) and self._auto_hops < TURN_AUTO_CONTINUE_MAX_HOPS:
            if self._auto_continue_fn is None and browser_tools._connect_cdp is browser_tools._ORIG_CONNECT_CDP:
                target_cdp = (
                    self._cur.cdp_url
                    or (gemini_web_tools.resolve_chat_cdp_url(self._cur.chat_id) if self._cur.chat_id else None)
                    or browser_tools.DEFAULT_CDP_URL
                )
                if browser_tools.is_cdp_port_cooling_down(target_cdp):
                    return
            self._schedule_auto_continue()

    async def call(
        self,
        name: str,
        args: dict | None,
        session_id: str | None = None,
        *,
        count_turn: bool = True,
    ) -> tuple[list[dict], bool]:
        """Invoke tool *name*; return ``(blocks, is_error)``.

        When *session_id* is non-empty it is bound for the duration of
        the call (and unbound again afterwards); otherwise the call runs
        under whatever session the current context already carries.
        Every outcome — including unknown tools — is audited under the
        effective session id.
        """
        call_args = args if args is not None else {}
        now_wall = time.time()
        if now_wall - self._last_cleanup >= 60.0:
            self._last_cleanup = now_wall
            self._ctx.sessions.cleanup(now_wall, is_busy=lambda s: bool(s.tasks.running()))
        effective_sid = session_id or current_session_id()
        is_new_session = bool(session_id and not self._ctx.sessions.has(effective_sid))
        token = bind_session(session_id) if session_id else None
        ro_token = bind_readonly(True) if self._readonly else None
        try:
            ws_hint = self._workspace_for_args(call_args)
            logical_key = (
                self._ctx.sessions.logical_key_for(ws_hint)
                if ws_hint and getattr(self._ctx.config, "logical_session", True)
                else None
            )
            if is_new_session:
                self._ctx.sessions.get(effective_sid)
                self._ctx.audit.add(
                    effective_sid,
                    "session_new",
                    {},
                    True,
                    "created",
                    event="session_new",
                    workspace=ws_hint,
                    logical_session=logical_key,
                )
            if ws_hint and getattr(self._ctx.config, "logical_session", True):
                persisted_fence = self._ctx.sessions.get_workspace_fence(ws_hint)
                if persisted_fence is not None:
                    sess = self._ctx.session()
                    sess.confinement = persisted_fence
                    if sess.bound_root is None:
                        sess.bound_root = ws_hint
            handler = self._handlers.get(name)
            if handler is None:
                blocks = [text(t("tool.unknown", self._ctx.lang))]
                self._record(name, call_args, blocks, ok=False, reason="unknown_tool")
                return blocks, True
            try:
                blocks = await handler(self._ctx, call_args)
            except PathError as e:
                blocks = [text(str(e))]
                self._record(name, call_args, blocks, ok=False, reason="path_denied")
                return blocks, True
            except (ToolError, ValueError, ConfigError) as e:
                msg = str(e)
                blocks = [text(msg)]
                if not _SUPPRESS_TURN_COUNT.get():
                    blocks = redact_output_blocks(blocks)
                reason = _classify_error_reason(msg)
                event = "claim_conflict" if reason == "claim_conflict" else "tool_call"
                self._record(
                    name, call_args, blocks, ok=False, event=event, reason=reason
                )
                if count_turn:
                    self._track_turn_call(name, call_args, blocks, ok=False)
                return blocks, True
            except Exception as e:
                # Unexpected failures surface as the exception type name
                # only: no message, no stack, nothing leaks to the model.
                blocks = [text(f"internal error: {type(e).__name__}")]
                self._record(
                    name, call_args, blocks, ok=False, reason=type(e).__name__
                )
                if count_turn:
                    self._track_turn_call(name, call_args, blocks, ok=False)
                return blocks, True
            if count_turn:
                self._track_turn_call(name, call_args, blocks, ok=True)
            if not _SUPPRESS_TURN_COUNT.get():
                blocks = redact_output_blocks(blocks)
            self._record(name, call_args, blocks, ok=True)
            return blocks, False
        finally:
            if ro_token is not None:
                reset_readonly(ro_token)
            if token is not None:
                reset_session(token)

    def _workspace_for_args(self, args: dict) -> str | None:
        candidates: list[str] = []
        for key in ("Path", "path", "Workspace", "workspace"):
            val = args.get(key)
            if isinstance(val, str) and val:
                candidates.append(val)
        paths_val = args.get("Paths") or args.get("paths")
        if isinstance(paths_val, list):
            for p in paths_val:
                if isinstance(p, str) and p:
                    candidates.append(p)
        patches_val = args.get("Patches") or args.get("patches")
        if isinstance(patches_val, list):
            for item in patches_val:
                if isinstance(item, dict) and isinstance(item.get("Path"), str):
                    candidates.append(item["Path"])
        for raw in candidates:
            ws = self._ctx.guard.workspace_for(raw)
            if ws is not None:
                return ws
        sid = current_session_id()
        if self._ctx.sessions.has(sid):
            bound = self._ctx.sessions.get(sid).bound_root
            if bound:
                return self._ctx.guard.workspace_for(bound) or bound
        return None

    def _record(
        self,
        name: str,
        args: dict,
        blocks: list[dict],
        ok: bool,
        *,
        event: str = "tool_call",
        reason: str | None = None,
    ) -> None:
        """Append the audit entry for this call under the live session."""
        ws = self._workspace_for_args(args)
        logical_key = (
            self._ctx.sessions.logical_key_for(ws)
            if ws and getattr(self._ctx.config, "logical_session", True)
            else None
        )
        self._ctx.audit.add(
            current_session_id(),
            name,
            args,
            ok,
            summarize(blocks),
            event=event,
            reason=reason,
            workspace=ws,
            logical_session=logical_key,
        )


def _classify_error_reason(msg: str) -> str:
    low = msg.lower()
    if "claimed by" in low or "claim conflict" in low or "已被" in msg and "认领" in msg:
        return "claim_conflict"
    if "emergency read-only" in low or "紧急只读" in msg:
        return "emergency_readonly"
    if "approval" in low or "审批" in msg:
        return "approval_required"
    if "confinement" in low or "围栏" in msg:
        return "confinement_denied"
    return "error"


# The handler modules import *this* module (ToolError, text, the
# parameter readers), so they can only be imported once everything above
# is defined.  HANDLERS therefore sits at the very end of the file, and
# importers should import ``gwb.tools.dispatcher`` first — which every
# consumer (Task 20's server assembly, the tests) does.  Task 19's
# command_tools is merged here; Task 22 adds codemode_tools the same way.
from gwb.tools import (  # noqa: E402
    autopilot_tools,
    browser_tools,
    checkpoint_tools,
    command_tools,
    desktop_tools,
    dual_pipeline_tools,
    file_tools,
    gemini_web_tools,
    goal_loop_tools,
    info_tools,
    mcp_bridge_tools,
    notify_tools,
    rules_tools,
    schedule_tools,
    search_tools,
    swarm_board_tools,
    watcher_tools,
    web_tools,
    worktree_tools,
)

HANDLERS: dict[str, Handler] = {
    **file_tools.handlers(),
    **search_tools.handlers(),
    **command_tools.handlers(),
    **info_tools.handlers(),
    **desktop_tools.handlers(),
    **browser_tools.handlers(),
    **schedule_tools.handlers(),
    **rules_tools.handlers(),
    **mcp_bridge_tools.handlers(),
    **web_tools.handlers(),
    **notify_tools.handlers(),
    **gemini_web_tools.handlers(),
    **worktree_tools.handlers(),
    **autopilot_tools.handlers(),
    **dual_pipeline_tools.handlers(),
    **goal_loop_tools.handlers(),
    **watcher_tools.handlers(),
    **swarm_board_tools.handlers(),
    **checkpoint_tools.handlers(),
}
