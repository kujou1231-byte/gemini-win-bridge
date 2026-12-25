"""Isolated Edge CDP browser inspection and automation tools (Playwright)."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import time
import urllib.request
import uuid
import weakref
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from PIL import Image
from playwright.async_api import Page, async_playwright

from gwb.config import config_dir
from gwb.context import AppContext
from gwb.tools._http_util import build_url_opener
from gwb.tools.dispatcher import Handler, ToolError, opt_bool, opt_int, text

DEFAULT_CDP_URL = "http://127.0.0.1:9222"
DEFAULT_BROWSER_ENGINE = "ego"
EGO_DEFAULT_SPACE = "gwb-browser"
_EGO_RESULT_MARKER = "__GWB_EGO_RESULT__"
_EGO_ALPHA_ONLY_PORT = 9223


def _resolve_ego_browser_exe() -> str | None:
    """Resolve the installed ego-browser CLI (env -> PATH -> stable active_version_dir)."""
    env_exe = os.environ.get("GWB_EGO_BROWSER_EXE", "").strip()
    if env_exe and Path(env_exe).is_file():
        return env_exe
    found = shutil.which("ego-browser")
    if found:
        return found
    stable = Path.home() / ".local" / "share" / "ego" / "active_version_dir" / "ego-browser.exe"
    if stable.is_file():
        return str(stable)
    return None


def _default_profile_dir() -> str:
    env_dir = os.environ.get("GWB_EDGE_PROFILE_DIR", "").strip()
    if env_dir:
        return env_dir
    return str(config_dir() / "edge-profile")


DEFAULT_PROFILE_DIR = _default_profile_dir()
class _LoopAwareLock:
    """FIFO asyncio.Lock scoped per running event loop (avoids cross-loop RuntimeError)."""

    def __init__(self) -> None:
        self._locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = weakref.WeakKeyDictionary()

    def _current(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        lock = self._locks.get(loop)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[loop] = lock
        return lock

    def locked(self) -> bool:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return any(lk.locked() for lk in self._locks.values())
        lock = self._locks.get(loop)
        return lock.locked() if lock is not None else False

    async def acquire(self) -> bool:
        return await self._current().acquire()

    def release(self) -> None:
        self._current().release()

    async def __aenter__(self) -> None:
        await self._current().acquire()

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self._current().release()


EDGE_EXE = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
_LEGACY_9222_PROFILE_DIR = r"D:\gemini\edge_test_profile"
_ALPHA_9223_PROFILE_DIR = r"D:\gemini\edge_alpha_9223_profile"


def _cdp_port(cdp_url: str = DEFAULT_CDP_URL) -> int:
    raw = str(cdp_url or "").strip()
    if not raw:
        return 9222
    if raw.isdigit():
        return int(raw)
    target = raw if "://" in raw else f"http://{raw}"
    try:
        parsed = urlparse(target)
        return parsed.port or 9222
    except ValueError:
        return 9222


def _profile_dir_for_port(port: int) -> str:
    """Return the isolated Edge user-data directory for *port*."""
    if port == 9222:
        if Path(_LEGACY_9222_PROFILE_DIR).exists():
            return _LEGACY_9222_PROFILE_DIR
        return _default_profile_dir()
    if port == 9223:
        return _ALPHA_9223_PROFILE_DIR
    return str(Path(_default_profile_dir()).parent / f"edge_profile_{port}")


_CDP_PORT_LOCKS: dict[int, _LoopAwareLock] = {}


def cdp_lock_for(cdp_url: str = DEFAULT_CDP_URL) -> _LoopAwareLock:
    """Return the per-port _LoopAwareLock for *cdp_url* (defaults to port 9222)."""
    port = _cdp_port(cdp_url)
    lock = _CDP_PORT_LOCKS.get(port)
    if lock is None:
        lock = _LoopAwareLock()
        _CDP_PORT_LOCKS[port] = lock
    return lock


CDP_PAGE_LOCK = cdp_lock_for(DEFAULT_CDP_URL)
EGO_TASK_LOCK = _LoopAwareLock()
_EGO_SPACE_LOCKS: dict[str, _LoopAwareLock] = {EGO_DEFAULT_SPACE: EGO_TASK_LOCK}


def ego_lock_for(space_name: str = EGO_DEFAULT_SPACE) -> _LoopAwareLock:
    """Return the per-TaskSpace _LoopAwareLock for *space_name* (defaults to gwb-browser)."""
    key = str(space_name or "").strip() or EGO_DEFAULT_SPACE
    lock = _EGO_SPACE_LOCKS.get(key)
    if lock is None:
        lock = _LoopAwareLock()
        _EGO_SPACE_LOCKS[key] = lock
    return lock
_CDP_UNREACHABLE_UNTIL: dict[int, float] = {}
_CDP_UNREACHABLE_COOLDOWN_S = 180.0


def is_cdp_port_open(cdp_url: str = DEFAULT_CDP_URL, timeout_s: float = 0.25) -> bool:
    """Fast TCP probe to avoid spawning Playwright against a closed CDP port."""
    raw = str(cdp_url or "").strip()
    target = raw if "://" in raw else f"http://{raw or '127.0.0.1:9222'}"
    try:
        host = urlparse(target).hostname or "127.0.0.1"
    except ValueError:
        host = "127.0.0.1"
    port = _cdp_port(cdp_url)
    try:
        conn = socket.create_connection((host, port), timeout=timeout_s)
    except OSError:
        return False
    conn.close()
    return True


def is_cdp_port_cooling_down(cdp_url: str = DEFAULT_CDP_URL) -> bool:
    return time.monotonic() < _CDP_UNREACHABLE_UNTIL.get(_cdp_port(cdp_url), 0.0)


def cdp_port_reachable_cached(cdp_url: str = DEFAULT_CDP_URL) -> tuple[bool, bool]:
    """Return ``(reachable, newly_tripped)`` with per-port unreachable cooldown."""
    port = _cdp_port(cdp_url)
    if time.monotonic() < _CDP_UNREACHABLE_UNTIL.get(port, 0.0):
        return False, False
    if is_cdp_port_open(cdp_url):
        _CDP_UNREACHABLE_UNTIL.pop(port, None)
        return True, False
    _CDP_UNREACHABLE_UNTIL[port] = time.monotonic() + _CDP_UNREACHABLE_COOLDOWN_S
    return False, True


def reset_cdp_probe_cache(cdp_url: str | None = None) -> None:
    if cdp_url is None:
        _CDP_UNREACHABLE_UNTIL.clear()
    else:
        _CDP_UNREACHABLE_UNTIL.pop(_cdp_port(cdp_url), None)
CDP_LEASE_DEFAULT_S = 60.0
CDP_LEASE_MAX_S = 300.0
_CDP_TOUCH_RE = re.compile(
    r"(?:127\.0\.0\.1|localhost):(92\d\d)(?!\d)|--remote-debugging-port\s*=\s*(92\d\d)(?!\d)|connect_over_cdp",
    re.IGNORECASE,
)
_CDP_LEASES: dict[int, dict[str, Any] | None] = {}
_CDP_WAITERS_BY_PORT: dict[int, list[dict[str, Any]]] = {}


def cdp_ports_touched(text_val: str) -> list[int]:
    """Extract sorted unique 92xx CDP ports targeted by *text_val* (falls back to [9222] on bare connect_over_cdp)."""
    if not text_val:
        return []
    ports: set[int] = set()
    matched = False
    for match in _CDP_TOUCH_RE.finditer(text_val):
        matched = True
        raw_port = match.group(1) or match.group(2)
        if raw_port:
            ports.add(int(raw_port))
    if ports:
        return sorted(ports)
    return [9222] if matched else []


def command_touches_cdp(text_val: str) -> bool:
    """True when *text_val* directly targets an Edge CDP port (92xx)."""
    return bool(text_val and _CDP_TOUCH_RE.search(text_val))


def cdp_queue_status(cdp_url: str = DEFAULT_CDP_URL) -> dict[str, Any]:
    """Return current FIFO CDP queue state (lock, active lease, waiters) for *cdp_url*'s port."""
    port = _cdp_port(cdp_url)
    cur_lease = _CDP_LEASES.get(port)
    waiters = _CDP_WAITERS_BY_PORT.get(port, [])
    lease = None
    if cur_lease is not None:
        lease = {
            "ticket": cur_lease["ticket"],
            "owner": cur_lease["owner"],
            "port": port,
            "acquiredAt": cur_lease["acquiredAt"],
            "expiresAt": cur_lease["expiresAt"],
        }
    return {
        "ok": True,
        "port": port,
        "locked": cdp_lock_for(cdp_url).locked(),
        "lease": lease,
        "waiting": len(waiters),
        "waiters": list(waiters),
    }


async def acquire_cdp_lease(
    owner: str = "external",
    ttl_s: float = CDP_LEASE_DEFAULT_S,
    wait_timeout_s: float = 120.0,
    cdp_url: str = DEFAULT_CDP_URL,
) -> dict[str, Any]:
    """Queue on *cdp_url*'s per-port lock in FIFO order and hold an auto-expiring lease ticket."""
    port = _cdp_port(cdp_url)
    lock = cdp_lock_for(cdp_url)
    waiters = _CDP_WAITERS_BY_PORT.setdefault(port, [])
    clean_owner = (str(owner or "external").strip() or "external")[:80]
    ttl = max(0.05, min(CDP_LEASE_MAX_S, float(ttl_s)))
    wait_s = max(0.05, min(300.0, float(wait_timeout_s)))
    ticket = f"cdp_{uuid.uuid4().hex[:12]}"
    waiter_info = {
        "ticket": ticket,
        "owner": clean_owner,
        "port": port,
        "enqueuedAt": round(time.time(), 3),
    }
    waiters.append(waiter_info)
    acquired = asyncio.Event()
    release_ev = asyncio.Event()

    async def _hold() -> None:
        try:
            async with lock:
                if waiter_info in waiters:
                    waiters.remove(waiter_info)
                now = time.time()
                _CDP_LEASES[port] = {
                    "ticket": ticket,
                    "owner": clean_owner,
                    "port": port,
                    "acquiredAt": round(now, 3),
                    "expiresAt": round(now + ttl, 3),
                    "_release_ev": release_ev,
                    "_holder_task": asyncio.current_task(),
                }
                acquired.set()
                try:
                    await asyncio.wait_for(release_ev.wait(), timeout=ttl)
                except asyncio.TimeoutError:
                    pass
                finally:
                    cur = _CDP_LEASES.get(port)
                    if cur is not None and cur.get("ticket") == ticket:
                        _CDP_LEASES[port] = None
        finally:
            if waiter_info in waiters:
                waiters.remove(waiter_info)

    holder = asyncio.create_task(_hold())
    try:
        await asyncio.wait_for(acquired.wait(), timeout=wait_s)
    except asyncio.TimeoutError as exc:
        holder.cancel()
        try:
            await holder
        except (asyncio.CancelledError, Exception):
            pass
        raise TimeoutError("cdp_queue_timeout") from exc
    lease_now = _CDP_LEASES.get(port) or {}
    return {
        "ok": True,
        "ticket": ticket,
        "owner": clean_owner,
        "port": port,
        "ttlSec": ttl,
        "expiresAt": lease_now.get("expiresAt"),
    }


async def release_cdp_lease(ticket: str, cdp_url: str | None = None) -> dict[str, Any]:
    """Release an active CDP lease early so the next queued waiter proceeds immediately."""
    tid = str(ticket or "").strip()
    if not tid:
        return {"ok": True, "released": False, "reason": "not_found_or_expired"}
    ports = [_cdp_port(cdp_url)] if cdp_url is not None else list(_CDP_LEASES.keys())
    cur: dict[str, Any] | None = None
    for port in ports:
        cand = _CDP_LEASES.get(port)
        if cand is not None and cand.get("ticket") == tid:
            cur = cand
            break
    if cur is None:
        return {"ok": True, "released": False, "reason": "not_found_or_expired"}
    cur["_release_ev"].set()
    holder = cur.get("_holder_task")
    if holder is not None and not holder.done():
        try:
            await asyncio.wait_for(holder, timeout=2.0)
        except Exception:
            pass
    return {"ok": True, "released": True, "ticket": tid, "port": cur.get("port")}

_CAPTCHA_MARKERS = (
    "recaptcha",
    "hcaptcha",
    "cf-turnstile",
    "verify you are human",
    "i'm not a robot",
    "请完成安全验证",
    "人机验证",
    "google.com/sorry",
    "/sorry/index",
    "unusual traffic",
    "异常流量",
    "不是机器人",
)

_INTERACTIVE_JS = """() => {
    const items = [];
    const nodes = document.querySelectorAll('button, a, input, textarea, select, [contenteditable="true"], [role="button"], [role="textbox"]');
    for (const el of nodes) {
        if (items.length >= 80) break;
        const rect = el.getBoundingClientRect();
        const isFile = el.tagName === 'INPUT' && el.type === 'file';
        if (!isFile && (rect.width === 0 || rect.height === 0)) continue;
        const tag = el.tagName.toLowerCase();
        const label = (el.getAttribute('aria-label') || el.getAttribute('placeholder') || el.innerText || el.value || '').trim().replace(/\\s+/g, ' ').slice(0, 60);
        const type = el.getAttribute('type') || '';
        const id = el.id ? '#' + el.id : '';
        items.push(`${tag}${id}${type ? '[' + type + ']' : ''}: ${label || '(no text)'}`);
    }
    const bodyText = (document.body && document.body.innerText ? document.body.innerText : '').trim().slice(0, 4000);
    return { items, bodyText };
}"""


def _detect_captcha_text(title: str, url: str, body_text: str) -> str | None:
    hay = f"{title}\n{url}\n{body_text[:2000]}".lower()
    for marker in _CAPTCHA_MARKERS:
        if marker in hay:
            return marker
    return None


async def _page_jpeg_b64(page: Page, max_width: int = 1280, quality: int = 75) -> str:
    raw = await page.screenshot(type="png")
    img = Image.open(io.BytesIO(raw))
    if img.width > max_width:
        ratio = max_width / float(img.width)
        img = img.resize((max_width, max(1, int(img.height * ratio))))
    if img.mode != "RGB":
        img = img.convert("RGB")
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality, optimize=True)
    return base64.b64encode(buf.getvalue()).decode("ascii")


async def _check_captcha(page: Page) -> str | None:
    try:
        title = await page.title()
        url = page.url
        body_text = await page.evaluate(
            "() => (document.body && document.body.innerText ? document.body.innerText.slice(0, 2000) : '')"
        )
    except Exception:
        return None
    return _detect_captcha_text(title, url, body_text or "")


_GEMINI_CHAT_URL_RE = re.compile(r"gemini\.google\.com/(?:u/\d+/)?app/[a-zA-Z0-9_-]{8,}", re.IGNORECASE)
_GEMINI_BLANK_URL_RE = re.compile(r"^https?://gemini\.google\.com/(?:u/\d+/)?app/?(?:\?.*)?$", re.IGNORECASE)


def _is_safe_zombie_page(target: dict[str, Any]) -> bool:
    if target.get("type") != "page":
        return False
    title = str(target.get("title") or "").strip().lower()
    url = str(target.get("url") or "").strip()
    low_url = url.lower()
    if _GEMINI_CHAT_URL_RE.search(url):
        return False
    return (
        title == "about:blank"
        or low_url.startswith(("about:blank", "edge://newtab"))
        or bool(_GEMINI_BLANK_URL_RE.match(low_url))
    )


def _cdp_page_responsive(ws_url: str, timeout_s: float = 2.0) -> bool:
    if not ws_url:
        return False
    u = urlparse(ws_url)
    if not u.hostname or not u.port:
        return False
    try:
        s = socket.create_connection((u.hostname, u.port), timeout=timeout_s)
    except OSError:
        return False
    s.settimeout(timeout_s)
    try:
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        path = u.path + (f"?{u.query}" if u.query else "")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {u.netloc}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        s.sendall(req.encode("ascii"))
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = s.recv(4096)
            if not chunk:
                return False
            buf += chunk
        payload = json.dumps({"id": 1, "method": "Page.getFrameTree", "params": {}}).encode("utf-8")
        mask = os.urandom(4)
        hdr = bytearray([0x81])
        n = len(payload)
        if n < 126:
            hdr.append(0x80 | n)
        else:
            hdr.append(0x80 | 126)
            hdr.extend(struct.pack("!H", n))
        hdr.extend(mask)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        s.sendall(bytes(hdr) + masked)
        return bool(s.recv(4096))
    except Exception:
        return False
    finally:
        s.close()


def _evict_hung_zombie_pages(cdp_url: str) -> list[str]:
    base = cdp_url.rstrip("/")
    opener = build_url_opener(urlparse(base).hostname or "", bypass_proxy=True)
    try:
        with opener.open(f"{base}/json/list", timeout=3) as resp:
            tabs = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return []
    if not isinstance(tabs, list):
        return []
    pages = [t for t in tabs if isinstance(t, dict) and t.get("type") == "page"]
    if len(pages) <= 1:
        return []
    remaining = len(pages)
    closed: list[str] = []
    for t in pages:
        if remaining <= 1:
            break
        if not _is_safe_zombie_page(t):
            continue
        tid = str(t.get("id") or "").strip()
        ws_url = str(t.get("webSocketDebuggerUrl") or "").strip()
        if not tid or _cdp_page_responsive(ws_url, timeout_s=2.0):
            continue
        try:
            with opener.open(f"{base}/json/close/{tid}", timeout=3):
                pass
            closed.append(tid)
            remaining -= 1
        except Exception:
            pass
    return closed


async def _connect_cdp(playwright: Any, cdp_url: str, launch_edge: bool):
    port = _cdp_port(cdp_url)
    if not launch_edge:
        if not await asyncio.to_thread(is_cdp_port_open, cdp_url):
            _CDP_UNREACHABLE_UNTIL[port] = time.monotonic() + _CDP_UNREACHABLE_COOLDOWN_S
            raise ToolError(
                f"显式 CDP 模式无法连接隔离 Edge ({cdp_url})：端口 {port} 未监听 (cdp_unavailable)。"
                f"默认走 ego lite (ego-browser) 无需 Edge 9222，请去掉 CdpUrl 参数；"
                f"如确需 Edge CDP，请先以 --remote-debugging-port={port} 启动隔离 Edge，或传 LaunchEdge=true。"
            )
        _CDP_UNREACHABLE_UNTIL.pop(port, None)
    try:
        return await playwright.chromium.connect_over_cdp(cdp_url, timeout=15000)
    except Exception as first_exc:
        low_exc = str(first_exc).lower()
        if "timeout" in low_exc or "ws connected" in low_exc:
            evicted = await asyncio.to_thread(_evict_hung_zombie_pages, cdp_url)
            if evicted:
                await asyncio.sleep(0.5)
                try:
                    return await playwright.chromium.connect_over_cdp(cdp_url, timeout=15000)
                except Exception as retry_exc:
                    first_exc = retry_exc
        if not launch_edge:
            raise ToolError(
                f"显式 CDP 模式无法连接隔离 Edge ({cdp_url})：默认走 ego lite (ego-browser) 无需 Edge 9222，"
                f"请去掉 CdpUrl 参数；如确需 Edge CDP，请先以 --remote-debugging-port={port} 启动隔离 Edge，"
                "或传 LaunchEdge=true。详情: " + str(first_exc)
            ) from first_exc
    if port != _EGO_ALPHA_ONLY_PORT and _resolve_ego_browser_exe():
        raise ToolError(
            "默认浏览器已切换为 ego lite (ego-browser)，禁止自动启动独立 Edge 实例；"
            "请去掉 CdpUrl 参数走默认 Ego 模式，或通过 ego-browser skill / ego-browser nodejs 操作。"
        )
    if not Path(EDGE_EXE).is_file():
        raise ToolError(f"未找到 Edge 可执行文件: {EDGE_EXE}")
    profile_dir = _profile_dir_for_port(port)
    Path(profile_dir).mkdir(parents=True, exist_ok=True)
    subprocess.Popen(
        [
            EDGE_EXE,
            f"--remote-debugging-port={port}",
            f"--user-data-dir={profile_dir}",
            "--no-first-run",
            "--disable-background-timer-throttling",
            "--disable-backgrounding-occluded-windows",
            "--disable-renderer-backgrounding",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    last_exc: Exception | None = None
    for _ in range(20):
        await asyncio.sleep(0.5)
        try:
            return await playwright.chromium.connect_over_cdp(cdp_url)
        except Exception as exc:
            last_exc = exc
    raise ToolError(f"已尝试启动隔离 Edge，但仍无法连接 {cdp_url}: {last_exc}")


_ORIG_CONNECT_CDP = _connect_cdp


def _use_ego_backend(args: dict) -> bool:
    """Route browser tools to ego-browser by default unless explicit CDP / mock override is active."""
    if str(args.get("CdpUrl") or "").strip():
        return False
    if opt_bool(args, "LaunchEdge", False):
        return False
    if _connect_cdp is not _ORIG_CONNECT_CDP:
        return False
    return _resolve_ego_browser_exe() is not None


async def _run_ego_script(
    js_body: str, payload: dict[str, Any], *, timeout_s: int = 90
) -> dict[str, Any]:
    """Run an ES module script via ego-browser nodejs using an absolute file URI."""
    ego_exe = _resolve_ego_browser_exe()
    if not ego_exe:
        raise ToolError("未找到本机 ego-browser 可执行文件，请先安装 ego lite 或设置 GWB_EGO_BROWSER_EXE。")
    scripts_dir = config_dir() / "ego-scripts"
    scripts_dir.mkdir(parents=True, exist_ok=True)
    script_path = scripts_dir / f"ego_{uuid.uuid4().hex[:12]}.mjs"
    source = (
        f"const PAYLOAD = {json.dumps(payload, ensure_ascii=False)};\n"
        f"const _MARK = {json.dumps(_EGO_RESULT_MARKER)};\n"
        "const _emit = (obj) => console.log(_MARK + JSON.stringify(obj));\n"
        "try {\n"
        f"{js_body}\n"
        "} catch (err) {\n"
        "  _emit({ ok: false, error: String(err && err.stack ? err.stack : err) });\n"
        "}\n"
    )
    script_path.write_text(source, encoding="utf-8")
    proc: asyncio.subprocess.Process | None = None
    try:
        proc = await asyncio.create_subprocess_exec(
            ego_exe,
            "nodejs",
            "-e",
            f"await import({json.dumps(script_path.as_uri())})",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
        except asyncio.TimeoutError as exc:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.communicate()
            raise ToolError(f"ego-browser 脚本执行超时 ({timeout_s}s)") from exc
    finally:
        script_path.unlink(missing_ok=True)

    stdout_txt = (stdout_b or b"").decode("utf-8", errors="replace")
    stderr_txt = (stderr_b or b"").decode("utf-8", errors="replace")
    parsed: dict[str, Any] | None = None
    # ego-browser nodejs emits console.log output to stderr on Windows.
    for line in reversed((stdout_txt + "\n" + stderr_txt).splitlines()):
        s = line.strip()
        if s.startswith(_EGO_RESULT_MARKER):
            try:
                cand = json.loads(s[len(_EGO_RESULT_MARKER) :])
                if isinstance(cand, dict):
                    parsed = cand
                    break
            except json.JSONDecodeError:
                continue
    if parsed is None:
        detail = (stderr_txt or stdout_txt).strip()[:600]
        raise ToolError(f"ego-browser 执行失败 (exit={proc.returncode}): {detail or '无结构化输出'}")
    if not parsed.get("ok", False):
        raise ToolError(f"ego-browser 操作失败: {str(parsed.get('error') or 'unknown error')[:600]}")
    return parsed


def _encode_png_to_jpeg_b64(png_path: Path, max_width: int = 1280, quality: int = 75) -> str:
    img = Image.open(png_path)
    if img.width > max_width:
        ratio = max_width / float(img.width)
        img = img.resize((max_width, max(1, int(img.height * ratio))))
    if img.mode != "RGB":
        img = img.convert("RGB")
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality, optimize=True)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _ego_step_target(step: dict) -> str | None:
    """Convert a gwb step dict into an ego-browser target selector string."""
    for key in ("Selector", "Placeholder", "Label", "Text"):
        val = step.get(key)
        if not isinstance(val, str) or not val.strip():
            continue
        s = val.strip()
        if key == "Selector":
            return s
        if key == "Placeholder":
            safe = s.replace("\\", "\\\\").replace('"', '\\"')
            return f'css=[placeholder*="{safe}"]'
        if key == "Label":
            if s.startswith(("@", "ref=", "loc=", "css=", "text=", "xpath=")):
                return s
            safe = s.replace("'", "\\'")
            return f"loc=role:button[name*='{safe}']"
        return f"text={s}"
    return None


async def _ego_browser_inspect(ctx: AppContext, args: dict) -> list[dict]:
    explicit_space = str(args.get("SpaceName") or "").strip()
    space_name = explicit_space or EGO_DEFAULT_SPACE
    tab_index = opt_int(args, "TabIndex", None)
    url = args.get("Url")
    nav_url = url.strip() if isinstance(url, str) and url.strip() else None
    screenshot = opt_bool(args, "Screenshot", True)
    include_storage = opt_bool(args, "IncludeStorage", False)

    shot_path: Path | None = None
    if screenshot:
        shots_dir = config_dir() / "ego-scripts"
        shots_dir.mkdir(parents=True, exist_ok=True)
        shot_path = shots_dir / f"shot_{uuid.uuid4().hex[:12]}.png"

    js_body = r"""
const spaces = await listTaskSpaces();
const found = spaces.find((s) => s.name === PAYLOAD.spaceName);
if (!PAYLOAD.navUrl && (!PAYLOAD.explicitSpace || !found)) {
  _emit({ ok: true, mode: "list_spaces", spaces });
} else {
  const task = !found
    ? await createTaskSpace(PAYLOAD.spaceName)
    : found.ownership === "user"
      ? await claimTaskSpace(PAYLOAD.spaceName)
      : found.ownership === "agentDelegatedToUser"
        ? await takeOverTaskSpace(PAYLOAD.spaceName)
        : await useTaskSpace(PAYLOAD.spaceName);
  const tabs = await task.tabs();
  let chosenTab = null;
  if (tabs.length > 0) {
    if (PAYLOAD.tabIndex !== null) {
      if (PAYLOAD.tabIndex < 0 || PAYLOAD.tabIndex >= tabs.length) {
        throw new Error(`TabIndex ${PAYLOAD.tabIndex} 超出范围 (0..${tabs.length - 1})`);
      }
      chosenTab = tabs[PAYLOAD.tabIndex];
    } else {
      chosenTab = tabs[tabs.length - 1];
    }
  }
  const page = chosenTab ? chosenTab.page : task.page("p1");
  if (PAYLOAD.navUrl) {
    await page.goto(PAYLOAD.navUrl);
  }
  const curUrl = await page.url();
  const curTitle = await page.title();
  const snap = await page.snapshot();
  let storageMeta = null;
  if (PAYLOAD.includeStorage) {
    storageMeta = await page.evaluate(() => ({
      localStorage: Object.keys(localStorage).slice(0, 30).map((k) => ({ key: k, len: String(localStorage.getItem(k) || "").length })),
      sessionStorage: Object.keys(sessionStorage).slice(0, 30).map((k) => ({ key: k, len: String(sessionStorage.getItem(k) || "").length })),
    }));
  }
  let shotSaved = false;
  if (PAYLOAD.shotPath) {
    await page.screenshot({ path: PAYLOAD.shotPath });
    shotSaved = true;
  }
  const tabSummary = tabs.map((t, i) => ({
    index: i,
    label: t.label || "",
    title: t.title || "",
    url: t.url || "",
    openedBy: t.openedBy || "",
    active: chosenTab ? t.targetId === chosenTab.targetId : false,
  }));
  _emit({
    ok: true,
    mode: "inspect",
    spaceName: PAYLOAD.spaceName,
    url: curUrl,
    title: curTitle,
    tabs: tabSummary,
    snapshot: String(snap || "").slice(0, 10000),
    storageMeta,
    shotSaved,
  });
}
"""
    async with EGO_TASK_LOCK:
        try:
            res = await _run_ego_script(
                js_body,
                {
                    "spaceName": space_name,
                    "explicitSpace": bool(explicit_space),
                    "tabIndex": tab_index,
                    "navUrl": nav_url,
                    "includeStorage": include_storage,
                    "shotPath": shot_path.resolve().as_posix() if shot_path else None,
                },
                timeout_s=90,
            )
            if res.get("mode") == "list_spaces":
                spaces = res.get("spaces") or []
                lines = [f"Ego TaskSpaces ({len(spaces)}):"]
                for sp in spaces:
                    titles = ", ".join(str(t) for t in (sp.get("recentTabTitles") or [])[:3])
                    lines.append(
                        f"- [{sp.get('id')}] {sp.get('name') or '(unnamed)'} "
                        f"ownership={sp.get('ownership')} tabs=[{titles}]"
                    )
                if not spaces:
                    lines.append("- (no active spaces)")
                lines.append("提示：传 SpaceName 或 Url 可进入/创建指定 TaskSpace（默认使用 ego-browser）。")
                return [text("\n".join(lines))]

            tabs = res.get("tabs") or []
            tab_lines = []
            for t in tabs:
                mark = " *" if t.get("active") else ""
                user_tag = " (user)" if t.get("openedBy") == "unknown" else ""
                tab_lines.append(
                    f"[{t.get('index')}]{mark} {t.get('title') or '(untitled)'}{user_tag} — {t.get('url')}"
                )
            lines = [
                f"Ego TaskSpace: {res.get('spaceName')} | Title: {res.get('title') or '(untitled)'} — {res.get('url')}",
                f"Tabs ({len(tabs)}):",
                *tab_lines,
                "",
                "Snapshot:",
                str(res.get("snapshot") or ""),
            ]
            if res.get("storageMeta"):
                sm = res["storageMeta"]
                lines.extend(
                    [
                        "",
                        f"Storage keys (values redacted): localStorage={sm.get('localStorage')} | sessionStorage={sm.get('sessionStorage')}",
                    ]
                )
            blocks: list[dict] = [text("\n".join(lines))]
            if shot_path and res.get("shotSaved") and shot_path.is_file():
                b64 = await asyncio.to_thread(_encode_png_to_jpeg_b64, shot_path)
                blocks.append({"type": "image", "data": b64, "mimeType": "image/jpeg"})
            return blocks
        finally:
            if shot_path is not None:
                shot_path.unlink(missing_ok=True)


async def _ego_browser_act(ctx: AppContext, args: dict) -> list[dict]:
    raw_steps = args.get("Steps")
    if raw_steps is None:
        raw_steps = [args]
    if not isinstance(raw_steps, list) or not raw_steps:
        raise ToolError("Steps must be a non-empty list")
    if len(raw_steps) > 25:
        raise ToolError("Steps cannot exceed 25 actions per call")

    clean_steps: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_steps):
        if not isinstance(item, dict):
            raise ToolError(f"Steps[{idx}] must be an object")
        action = str(item.get("Action") or "").strip().lower()
        if not action:
            raise ToolError("Action is required")
        entry: dict[str, Any] = {"action": action}
        if action == "goto":
            u = item.get("Url")
            if not isinstance(u, str) or not u.strip():
                raise ToolError("Url is required for goto")
            entry["url"] = u.strip()
        elif action == "new_tab":
            u = item.get("Url")
            entry["url"] = u.strip() if isinstance(u, str) and u.strip() else None
        elif action == "click":
            x = opt_int(item, "X", None)
            y = opt_int(item, "Y", None)
            if x is not None and y is not None:
                entry["x"] = x
                entry["y"] = y
            else:
                tgt = _ego_step_target(item)
                if not tgt:
                    raise ToolError("click requires Selector, Text, Placeholder, Label, or X/Y")
                entry["target"] = tgt
        elif action == "fill":
            val = item.get("Text")
            if not isinstance(val, str):
                raise ToolError("Text is required for fill")
            if _is_password_hint(item):
                raise ToolError("出于账号安全，禁止自动填写密码框；请用户直接在 ego lite 窗口中手动登录。")
            tgt = _ego_step_target(item)
            if not tgt:
                raise ToolError("fill requires Selector, Placeholder, Label, or Text")
            entry["target"] = tgt
            entry["text"] = val
            entry["pressEnter"] = opt_bool(item, "PressEnter", False)
        elif action == "upload_file":
            paths = item.get("FilePaths")
            if not isinstance(paths, list) or not paths or not all(isinstance(p, str) for p in paths):
                raise ToolError("FilePaths must be a non-empty list of file paths")
            abs_paths: list[str] = []
            for raw_p in paths:
                resolved = Path(raw_p).expanduser().resolve()
                if not resolved.is_file():
                    raise ToolError(f"file does not exist: {raw_p}")
                abs_paths.append(resolved.as_posix())
            sel = item.get("Selector")
            entry["selector"] = sel.strip() if isinstance(sel, str) and sel.strip() else 'input[type="file"]'
            entry["filePaths"] = abs_paths
        elif action == "press":
            keys = item.get("Keys")
            if not isinstance(keys, str) or not keys.strip():
                raise ToolError("Keys is required for press")
            entry["keys"] = keys.strip()
        elif action == "wait":
            sel = item.get("Selector")
            txt = item.get("Text")
            if isinstance(sel, str) and sel.strip():
                entry["target"] = sel.strip()
            elif isinstance(txt, str) and txt.strip():
                entry["target"] = f"text={txt.strip()}"
            else:
                ms = opt_int(item, "WaitMs", 1000) or 1000
                if ms < 0 or ms > 15000:
                    raise ToolError("WaitMs must be between 0 and 15000")
                entry["waitMs"] = ms
        elif action == "read_text":
            sel = item.get("Selector")
            entry["selector"] = sel.strip() if isinstance(sel, str) and sel.strip() else None
        elif action in ("snapshot", "hand_off", "finish"):
            pass
        else:
            raise ToolError(f"unsupported browser Action: {action!r}")
        clean_steps.append(entry)

    space_name = str(args.get("SpaceName") or EGO_DEFAULT_SPACE).strip() or EGO_DEFAULT_SPACE
    tab_index = opt_int(args, "TabIndex", None)
    capture_after = opt_bool(args, "CaptureAfter", True)

    shot_path: Path | None = None
    if capture_after:
        shots_dir = config_dir() / "ego-scripts"
        shots_dir.mkdir(parents=True, exist_ok=True)
        shot_path = shots_dir / f"act_{uuid.uuid4().hex[:12]}.png"

    js_body = r"""
const markers = PAYLOAD.captchaMarkers;
const checkCaptcha = async (pg) => {
  try {
    const info = await pg.evaluate(() => ({
      title: document.title || "",
      url: location.href || "",
      body: (document.body && document.body.innerText ? document.body.innerText.slice(0, 2000) : ""),
    }));
    const hay = `${info.title}\n${info.url}\n${info.body}`.toLowerCase();
    for (const m of markers) {
      if (hay.includes(m)) return m;
    }
  } catch (_e) {}
  return null;
};

const spaces = await listTaskSpaces();
const found = spaces.find((s) => s.name === PAYLOAD.spaceName);
const task = !found
  ? await createTaskSpace(PAYLOAD.spaceName)
  : found.ownership === "user"
    ? await claimTaskSpace(PAYLOAD.spaceName)
    : found.ownership === "agentDelegatedToUser"
      ? await takeOverTaskSpace(PAYLOAD.spaceName)
      : await useTaskSpace(PAYLOAD.spaceName);

const tabs = await task.tabs();
let page = null;
if (tabs.length > 0) {
  if (PAYLOAD.tabIndex !== null) {
    if (PAYLOAD.tabIndex < 0 || PAYLOAD.tabIndex >= tabs.length) {
      throw new Error(`TabIndex ${PAYLOAD.tabIndex} 超出范围 (0..${tabs.length - 1})`);
    }
    page = tabs[PAYLOAD.tabIndex].page;
  } else {
    page = tabs[tabs.length - 1].page;
  }
} else {
  page = task.page("p1");
}

const logs = [];
let finished = false;
let handedOff = false;
let captchaHit = null;

if (PAYLOAD.steps.length > 0 && !["goto", "new_tab", "finish", "hand_off"].includes(PAYLOAD.steps[0].action)) {
  const initHit = await checkCaptcha(page);
  if (initHit) {
    await task.handOff();
    captchaHit = initHit;
    handedOff = true;
  }
}

for (const st of PAYLOAD.steps) {
  if (handedOff || finished) break;
  if (st.action === "finish") {
    await task.finish({ keep: [] });
    logs.push("finished TaskSpace (keep: [])");
    finished = true;
    break;
  }
  if (st.action === "hand_off") {
    await task.handOff();
    logs.push("handed off control to user");
    handedOff = true;
    break;
  }
  if (st.action === "goto") {
    await page.goto(st.url);
    logs.push(`navigated to ${st.url}`);
  } else if (st.action === "new_tab") {
    page = await task.newPage();
    if (st.url) {
      await page.goto(st.url);
      logs.push(`opened tab at ${st.url}`);
    } else {
      logs.push("opened blank tab");
    }
  } else if (st.action === "click") {
    if (typeof st.x === "number" && typeof st.y === "number") {
      await page.mouse.click(st.x, st.y, { label: "gwb click" });
      logs.push(`clicked (${st.x}, ${st.y})`);
    } else {
      await page.click(st.target);
      logs.push("clicked element");
    }
  } else if (st.action === "fill") {
    if (/password/i.test(st.target)) {
      throw new Error("出于账号安全，禁止自动填写密码框；请用户直接在 ego lite 窗口中手动登录。");
    }
    await page.fill(st.target, st.text);
    if (st.pressEnter) {
      await page.keyboard.press("Enter");
    }
    logs.push(`filled ${st.text.length} chars`);
  } else if (st.action === "upload_file") {
    await page.setInputFiles(st.selector, st.filePaths);
    logs.push(`uploaded ${st.filePaths.length} file(s)`);
  } else if (st.action === "press") {
    await page.keyboard.press(st.keys);
    logs.push(`pressed ${st.keys}`);
  } else if (st.action === "wait") {
    if (st.target) {
      await page.waitForSelector(st.target, { state: "visible", timeout: 15000 });
      logs.push(`waited for ${st.target}`);
    } else {
      await page.waitForTimeout(st.waitMs);
      logs.push(`waited ${st.waitMs}ms`);
    }
  } else if (st.action === "read_text") {
    const content = await page.evaluate((sel) => {
      if (sel) {
        const el = document.querySelector(sel);
        return el ? (el.innerText || el.textContent || "") : "";
      }
      return (document.body && document.body.innerText) ? document.body.innerText : "";
    }, st.selector);
    logs.push("read_text:\n" + String(content || "").slice(0, 6000));
  } else if (st.action === "snapshot") {
    const snap = await page.snapshot();
    logs.push("snapshot:\n" + String(snap || "").slice(0, 8000));
  }

  if (
    st.action === "goto" ||
    st.action === "new_tab" ||
    st.action === "click" ||
    st.action === "press" ||
    (st.action === "fill" && st.pressEnter)
  ) {
    const afterHit = await checkCaptcha(page);
    if (afterHit) {
      await task.handOff();
      captchaHit = afterHit;
      handedOff = true;
      break;
    }
  }
}

let shotSaved = false;
if (!finished && PAYLOAD.shotPath) {
  try {
    await page.screenshot({ path: PAYLOAD.shotPath });
    shotSaved = true;
  } catch (_e) {}
}
_emit({ ok: true, logs, finished, handedOff, captchaHit, shotSaved });
"""
    async with EGO_TASK_LOCK:
        try:
            res = await _run_ego_script(
                js_body,
                {
                    "spaceName": space_name,
                    "tabIndex": tab_index,
                    "steps": clean_steps,
                    "captchaMarkers": list(_CAPTCHA_MARKERS),
                    "shotPath": shot_path.resolve().as_posix() if shot_path else None,
                },
                timeout_s=120,
            )
            blocks: list[dict] = []
            if res.get("captchaHit"):
                blocks.append(
                    text(
                        f"已停止并调用 task.handOff()：检测到人机验证/验证码 ({res['captchaHit']})。"
                        "请用户直接在 ego lite 窗口中手动完成验证后再继续。"
                    )
                )
            elif res.get("handedOff"):
                blocks.append(text("已调用 task.handOff()，将浏览器控制权交给用户处理。"))
            else:
                logs = res.get("logs") or []
                blocks.append(text("Executed (ego-browser):\n" + "\n".join(f"- {entry}" for entry in logs)))
            if shot_path and res.get("shotSaved") and shot_path.is_file():
                b64 = await asyncio.to_thread(_encode_png_to_jpeg_b64, shot_path)
                blocks.append({"type": "image", "data": b64, "mimeType": "image/jpeg"})
            return blocks
        finally:
            if shot_path is not None:
                shot_path.unlink(missing_ok=True)


def _all_pages(browser: Any) -> list[Page]:
    pages: list[Page] = []
    for ctx in browser.contexts:
        pages.extend(ctx.pages)
    return pages


def _pick_page(browser: Any, tab_index: int | None) -> tuple[list[Page], Page]:
    pages = _all_pages(browser)
    if not pages:
        raise ToolError("Edge 中没有打开任何标签页")
    if tab_index is None:
        return pages, pages[-1]
    if tab_index < 0 or tab_index >= len(pages):
        raise ToolError(f"TabIndex {tab_index} 超出范围 (0..{len(pages) - 1})")
    return pages, pages[tab_index]


async def _inspect_page_blocks(pages: list[Page], page: Page, include_shot: bool) -> list[dict]:
    tabs_desc = []
    for idx, p in enumerate(pages):
        try:
            t_title = await p.title()
        except Exception:
            t_title = ""
        mark = " *" if p is page else ""
        tabs_desc.append(f"[{idx}]{mark} {t_title or '(untitled)'} — {p.url}")
    data = await page.evaluate(_INTERACTIVE_JS)
    items = data.get("items") or []
    body_text = data.get("bodyText") or ""
    lines = [
        f"Tabs ({len(pages)}):",
        *tabs_desc,
        "",
        f"Interactive elements ({len(items)}):",
        *[f"- {item}" for item in items],
        "",
        "Visible text (truncated):",
        body_text,
    ]
    blocks: list[dict] = [text("\n".join(lines))]
    if include_shot:
        b64 = await _page_jpeg_b64(page)
        blocks.append({"type": "image", "data": b64, "mimeType": "image/jpeg"})
    return blocks


async def _find_target(page: Page, step: dict):
    selector = step.get("Selector")
    if isinstance(selector, str) and selector.strip():
        return page.locator(selector.strip()).first
    placeholder = step.get("Placeholder")
    if isinstance(placeholder, str) and placeholder.strip():
        return page.get_by_placeholder(placeholder.strip()).first
    label = step.get("Label")
    if isinstance(label, str) and label.strip():
        return page.get_by_label(label.strip()).first
    target_text = step.get("Text")
    if isinstance(target_text, str) and target_text.strip():
        return page.get_by_text(target_text.strip()).first
    return None


def _is_password_hint(step: dict) -> bool:
    for key in ("Selector", "Placeholder", "Label"):
        raw = step.get(key)
        if isinstance(raw, str) and ("password" in raw.lower() or "密码" in raw):
            return True
    return False


async def _run_browser_step(browser: Any, page: Page, step: dict) -> tuple[Page, str]:
    action = str(step.get("Action") or "").strip().lower()
    if not action:
        raise ToolError("Action is required")

    if action == "goto":
        url = step.get("Url")
        if not isinstance(url, str) or not url.strip():
            raise ToolError("Url is required for goto")
        await page.goto(url.strip(), wait_until="domcontentloaded", timeout=30000)
        return page, f"navigated to {url.strip()}"

    if action == "new_tab":
        ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
        new_page = await ctx.new_page()
        url = step.get("Url")
        if isinstance(url, str) and url.strip():
            await new_page.goto(url.strip(), wait_until="domcontentloaded", timeout=30000)
            return new_page, f"opened tab at {url.strip()}"
        return new_page, "opened blank tab"

    if action == "click":
        x = opt_int(step, "X", None)
        y = opt_int(step, "Y", None)
        if x is not None and y is not None:
            await page.mouse.click(x, y)
            return page, f"clicked ({x}, {y})"
        loc = await _find_target(page, step)
        if loc is None:
            raise ToolError("click requires Selector, Text, Placeholder, Label, or X/Y")
        await loc.click(timeout=15000)
        return page, "clicked element"

    if action == "fill":
        val = step.get("Text")
        if not isinstance(val, str):
            raise ToolError("Text is required for fill")
        if _is_password_hint(step):
            raise ToolError("出于账号安全，禁止自动填写密码框；请用户直接在 Edge 窗口中手动登录。")
        loc = await _find_target(page, step)
        if loc is None:
            raise ToolError("fill requires Selector, Placeholder, Label, or Text")
        try:
            input_type = await loc.get_attribute("type", timeout=3000)
        except Exception:
            input_type = None
        if isinstance(input_type, str) and input_type.strip().lower() == "password":
            raise ToolError("出于账号安全，禁止自动填写密码框；请用户直接在 Edge 窗口中手动登录。")
        await loc.click(timeout=15000)
        if opt_bool(step, "Clear", True):
            try:
                await loc.fill("")
            except Exception:
                await page.keyboard.press("Control+a")
                await page.keyboard.press("Backspace")
        try:
            await loc.fill(val, timeout=15000)
        except Exception:
            await page.keyboard.insert_text(val)
        if opt_bool(step, "PressEnter", False):
            await page.keyboard.press("Enter")
        return page, f"filled {len(val)} chars"

    if action == "upload_file":
        paths = step.get("FilePaths")
        if not isinstance(paths, list) or not paths or not all(isinstance(p, str) for p in paths):
            raise ToolError("FilePaths must be a non-empty list of file paths")
        for raw_p in paths:
            if not Path(raw_p).is_file():
                raise ToolError(f"file does not exist: {raw_p}")
        sel = step.get("Selector")
        selector = sel.strip() if isinstance(sel, str) and sel.strip() else 'input[type="file"]'
        loc = page.locator(selector).first
        await loc.set_input_files(paths, timeout=15000)
        return page, f"uploaded {len(paths)} file(s)"

    if action == "press":
        keys = step.get("Keys")
        if not isinstance(keys, str) or not keys.strip():
            raise ToolError("Keys is required for press")
        await page.keyboard.press(keys.strip())
        return page, f"pressed {keys.strip()}"

    if action == "wait":
        sel = step.get("Selector")
        txt = step.get("Text")
        if isinstance(sel, str) and sel.strip():
            await page.locator(sel.strip()).first.wait_for(state="visible", timeout=15000)
            return page, f"waited for selector {sel.strip()}"
        if isinstance(txt, str) and txt.strip():
            await page.get_by_text(txt.strip()).first.wait_for(state="visible", timeout=15000)
            return page, f"waited for text {txt.strip()!r}"
        ms = opt_int(step, "WaitMs", 1000) or 1000
        if ms < 0 or ms > 15000:
            raise ToolError("WaitMs must be between 0 and 15000")
        await asyncio.sleep(ms / 1000.0)
        return page, f"waited {ms}ms"

    if action == "read_text":
        sel = step.get("Selector")
        if isinstance(sel, str) and sel.strip():
            content = await page.locator(sel.strip()).first.inner_text(timeout=15000)
        else:
            content = await page.evaluate(
                "() => (document.body && document.body.innerText ? document.body.innerText : '')"
            )
        return page, "read_text:\n" + (content or "")[:6000]

    raise ToolError(f"unsupported browser Action: {action!r}")


async def _collect_devtools_sections(
    page: Page,
    *,
    include_console: bool,
    include_network: bool,
    include_storage: bool,
    listen_ms: int,
) -> list[str]:
    sections: list[str] = []
    console_logs: list[str] = []
    net_logs: list[str] = []

    def _on_console(msg: Any) -> None:
        if len(console_logs) < 40:
            try:
                console_logs.append(f"[{msg.type}] {str(msg.text)[:240]}")
            except Exception:
                pass

    def _on_pageerror(err: Any) -> None:
        if len(console_logs) < 40:
            console_logs.append(f"[pageerror] {str(err)[:240]}")

    def _on_response(resp: Any) -> None:
        if len(net_logs) < 40:
            try:
                req = resp.request
                net_logs.append(f"{resp.status} {req.method} {str(resp.url)[:180]}")
            except Exception:
                pass

    if include_console:
        page.on("console", _on_console)
        page.on("pageerror", _on_pageerror)
    if include_network:
        page.on("response", _on_response)

    if include_console or include_network:
        try:
            await asyncio.sleep(max(0.2, min(8.0, listen_ms / 1000.0)))
        finally:
            if include_console:
                try:
                    page.remove_listener("console", _on_console)
                    page.remove_listener("pageerror", _on_pageerror)
                except Exception:
                    pass
            if include_network:
                try:
                    page.remove_listener("response", _on_response)
                except Exception:
                    pass

    if include_console:
        sections.append(f"Console ({len(console_logs)}):")
        sections.extend(f"- {line}" for line in (console_logs or ["(none captured during listen window)"]))

    if include_network:
        try:
            perf_entries = await page.evaluate(
                """() => performance.getEntriesByType('resource').slice(-25).map(e => ({
                    name: String(e.name || '').slice(0, 180),
                    initiator: e.initiatorType || '',
                    status: e.responseStatus || 0,
                    ms: Math.round(e.duration || 0)
                }))"""
            )
        except Exception:
            perf_entries = []
        sections.append(f"Network live ({len(net_logs)}) & recent resources ({len(perf_entries or [])}):")
        sections.extend(f"- {line}" for line in net_logs)
        for item in perf_entries or []:
            sections.append(
                f"- [{item.get('initiator')}] status={item.get('status')} {item.get('ms')}ms {item.get('name')}"
            )

    if include_storage:
        try:
            cookies = await page.context.cookies(page.url)
        except Exception:
            cookies = []
        cookie_rows = [
            f"- {c.get('name')} (domain={c.get('domain')}, httpOnly={c.get('httpOnly')}, secure={c.get('secure')})"
            for c in (cookies or [])[:30]
        ]
        try:
            storage_meta = await page.evaluate(
                """() => ({
                    localStorage: Object.keys(localStorage).slice(0, 30).map(k => ({key: k, len: String(localStorage.getItem(k)||'').length})),
                    sessionStorage: Object.keys(sessionStorage).slice(0, 30).map(k => ({key: k, len: String(sessionStorage.getItem(k)||'').length}))
                })"""
            )
        except Exception:
            storage_meta = {"localStorage": [], "sessionStorage": []}
        sections.append(f"Cookies metadata ({len(cookies or [])}, values redacted):")
        sections.extend(cookie_rows or ["- (none)"])
        sections.append(
            f"Storage keys: localStorage={storage_meta.get('localStorage')} | sessionStorage={storage_meta.get('sessionStorage')}"
        )

    return sections


async def _handle_browser_inspect(ctx: AppContext, args: dict) -> list[dict]:
    cdp_url = str(args.get("CdpUrl") or DEFAULT_CDP_URL).strip()
    tab_index = opt_int(args, "TabIndex", None)
    url = args.get("Url")
    screenshot = opt_bool(args, "Screenshot", True)
    launch_edge = opt_bool(args, "LaunchEdge", False)
    include_console = opt_bool(args, "IncludeConsole", False)
    include_network = opt_bool(args, "IncludeNetwork", False)
    include_storage = opt_bool(args, "IncludeStorage", False)
    listen_ms = opt_int(args, "ListenMs", 1500) or 1500
    if not 200 <= listen_ms <= 8000:
        raise ToolError("ListenMs must be between 200 and 8000")

    if isinstance(url, str) and url.strip() and ctx.config.emergency_readonly:
        raise ToolError("emergency read-only mode is active")

    if _use_ego_backend(args):
        return await _ego_browser_inspect(ctx, args)

    async with cdp_lock_for(cdp_url):
        async with async_playwright() as p:
            browser = await _connect_cdp(p, cdp_url, launch_edge)
            try:
                pages, page = _pick_page(browser, tab_index)
                if isinstance(url, str) and url.strip():
                    await page.goto(url.strip(), wait_until="domcontentloaded", timeout=30000)
                extra = await _collect_devtools_sections(
                    page,
                    include_console=include_console,
                    include_network=include_network,
                    include_storage=include_storage,
                    listen_ms=listen_ms,
                )
                blocks = await _inspect_page_blocks(pages, page, screenshot)
                if extra:
                    blocks[0] = text(blocks[0]["text"] + "\n\n" + "\n".join(extra))
                return blocks
            finally:
                await browser.close()


async def _handle_browser_act(ctx: AppContext, args: dict) -> list[dict]:
    if ctx.config.emergency_readonly:
        raise ToolError("emergency read-only mode is active")
    steps = args.get("Steps")
    if steps is None:
        steps = [args]
    if not isinstance(steps, list) or not steps:
        raise ToolError("Steps must be a non-empty list")
    if len(steps) > 25:
        raise ToolError("Steps cannot exceed 25 actions per call")
    for idx, item in enumerate(steps):
        if not isinstance(item, dict):
            raise ToolError(f"Steps[{idx}] must be an object")

    if _use_ego_backend(args):
        return await _ego_browser_act(ctx, args)

    cdp_url = str(args.get("CdpUrl") or DEFAULT_CDP_URL).strip()
    tab_index = opt_int(args, "TabIndex", None)
    launch_edge = opt_bool(args, "LaunchEdge", False)
    capture_after = opt_bool(args, "CaptureAfter", True)

    async with cdp_lock_for(cdp_url):
        async with async_playwright() as p:
            browser = await _connect_cdp(p, cdp_url, launch_edge)
            try:
                _, page = _pick_page(browser, tab_index)
                logs: list[str] = []
                for step in steps:
                    marker = await _check_captcha(page)
                    if marker:
                        b64 = await _page_jpeg_b64(page)
                        return [
                            text(
                                f"已停止：检测到人机验证/验证码 ({marker})。请用户直接在 Edge 窗口中手动完成验证后再继续。"
                            ),
                            {"type": "image", "data": b64, "mimeType": "image/jpeg"},
                        ]
                    page, msg = await _run_browser_step(browser, page, step)
                    logs.append(msg)
                    marker = await _check_captcha(page)
                    if marker:
                        b64 = await _page_jpeg_b64(page)
                        return [
                            text(
                                f"已停止：执行后页面出现人机验证/验证码 ({marker})。请用户直接在 Edge 窗口中手动完成验证后再继续。"
                            ),
                            {"type": "image", "data": b64, "mimeType": "image/jpeg"},
                        ]
                out: list[dict] = [text("Executed:\n" + "\n".join(f"- {entry}" for entry in logs))]
                if capture_after:
                    b64 = await _page_jpeg_b64(page)
                    out.append({"type": "image", "data": b64, "mimeType": "image/jpeg"})
                return out
            finally:
                await browser.close()


def handlers() -> dict[str, Handler]:
    return {
        "browser_inspect": _handle_browser_inspect,
        "browser_act": _handle_browser_act,
    }
