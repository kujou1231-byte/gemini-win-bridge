"""Windows desktop observation and input automation tools."""

from __future__ import annotations

import asyncio
import base64
import ctypes
import io
import time
from typing import Any

import win32con
import win32gui
from PIL import ImageGrab

from gwb.context import AppContext
from gwb.tools.dispatcher import Handler, ToolError, opt_bool, opt_int, text

_DPI_INITIALIZED = False

_MOUSEEVENTF_LEFTDOWN = 0x0002
_MOUSEEVENTF_LEFTUP = 0x0004
_MOUSEEVENTF_RIGHTDOWN = 0x0008
_MOUSEEVENTF_RIGHTUP = 0x0010
_MOUSEEVENTF_WHEEL = 0x0800
_KEYEVENTF_KEYUP = 0x0002

_VK_MAP: dict[str, int] = {
    "ctrl": 0x11,
    "control": 0x11,
    "alt": 0x12,
    "menu": 0x12,
    "shift": 0x10,
    "win": 0x5B,
    "lwin": 0x5B,
    "enter": 0x0D,
    "return": 0x0D,
    "tab": 0x09,
    "esc": 0x1B,
    "escape": 0x1B,
    "space": 0x20,
    "backspace": 0x08,
    "delete": 0x2E,
    "del": 0x2E,
    "insert": 0x2D,
    "home": 0x24,
    "end": 0x23,
    "pageup": 0x21,
    "pagedown": 0x22,
    "up": 0x26,
    "down": 0x28,
    "left": 0x25,
    "right": 0x27,
    "capslock": 0x14,
}
for _i in range(1, 13):
    _VK_MAP[f"f{_i}"] = 0x6F + _i


def _ensure_dpi_aware() -> None:
    """Enable Win32 DPI awareness once so screenshot pixels match cursor coords."""
    global _DPI_INITIALIZED
    if _DPI_INITIALIZED:
        return
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except (AttributeError, OSError):
        pass
    _DPI_INITIALIZED = True


def _list_windows(limit: int = 40) -> tuple[str, list[dict[str, Any]]]:
    """Return foreground window title and up to *limit* visible top-level windows."""
    fg_hwnd = win32gui.GetForegroundWindow()
    fg_title = win32gui.GetWindowText(fg_hwnd) if fg_hwnd else ""
    windows: list[dict[str, Any]] = []

    def _cb(hwnd: int, _extra: Any) -> bool:
        if len(windows) >= limit:
            return False
        if not win32gui.IsWindowVisible(hwnd):
            return True
        title = (win32gui.GetWindowText(hwnd) or "").strip()
        if not title:
            return True
        left, top, right, bottom = win32gui.GetWindowRect(hwnd)
        w, h = right - left, bottom - top
        if w <= 0 or h <= 0:
            return True
        windows.append(
            {
                "hwnd": hwnd,
                "title": title,
                "rect": [left, top, w, h],
                "foreground": hwnd == fg_hwnd,
            }
        )
        return True

    win32gui.EnumWindows(_cb, None)
    return fg_title, windows


def _capture_screen_jpeg(max_width: int = 1280, quality: int = 75) -> tuple[int, int, str]:
    """Capture primary screen, resize to *max_width*, and return (orig_w, orig_h, b64)."""
    _ensure_dpi_aware()
    img = ImageGrab.grab()
    orig_w, orig_h = img.size
    if orig_w > max_width:
        ratio = max_width / float(orig_w)
        img = img.resize((max_width, max(1, int(orig_h * ratio))))
    if img.mode != "RGB":
        img = img.convert("RGB")
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality, optimize=True)
    return orig_w, orig_h, base64.b64encode(buf.getvalue()).decode("ascii")


def _snapshot_blocks(max_width: int = 1280, quality: int = 75, include_windows: bool = True) -> list[dict]:
    orig_w, orig_h, b64 = _capture_screen_jpeg(max_width=max_width, quality=quality)
    lines = [
        f"Screen resolution: {orig_w}x{orig_h} (pass original {orig_w}x{orig_h} coordinates to desktop_act)."
    ]
    if include_windows:
        fg_title, windows = _list_windows()
        lines.append(f"Foreground window: {fg_title or '(none)'}")
        lines.append(f"Visible windows ({len(windows)}):")
        for win in windows:
            l, t_pos, w, h = win["rect"]
            mark = " *" if win["foreground"] else ""
            lines.append(f"- {win['title']}{mark} [{l}, {t_pos}, {w}x{h}]")
    return [
        text("\n".join(lines)),
        {"type": "image", "data": b64, "mimeType": "image/jpeg"},
    ]


def _vk_for(key: str) -> int:
    low = key.strip().lower()
    if low in _VK_MAP:
        return _VK_MAP[low]
    if len(low) == 1:
        vk = ctypes.windll.user32.VkKeyScanW(ord(low))
        if vk != -1:
            return vk & 0xFF
    raise ToolError(f"unsupported key: {key!r}")


def _send_shortcut(keys: str) -> None:
    parts = [p.strip() for p in keys.split("+") if p.strip()]
    if not parts:
        raise ToolError("Keys cannot be empty")
    vks = [_vk_for(p) for p in parts]
    user32 = ctypes.windll.user32
    pressed: list[int] = []
    try:
        for vk in vks:
            user32.keybd_event(vk, 0, 0, 0)
            pressed.append(vk)
            time.sleep(0.01)
    finally:
        for vk in reversed(pressed):
            user32.keybd_event(vk, 0, _KEYEVENTF_KEYUP, 0)
            time.sleep(0.01)


def _mouse_click(x: int, y: int, *, button: str = "left", clicks: int = 1) -> None:
    user32 = ctypes.windll.user32
    user32.SetCursorPos(int(x), int(y))
    time.sleep(0.02)
    if button == "right":
        down, up = _MOUSEEVENTF_RIGHTDOWN, _MOUSEEVENTF_RIGHTUP
    else:
        down, up = _MOUSEEVENTF_LEFTDOWN, _MOUSEEVENTF_LEFTUP
    for _ in range(clicks):
        user32.mouse_event(down, 0, 0, 0, 0)
        user32.mouse_event(up, 0, 0, 0, 0)
        time.sleep(0.03)


def _open_clipboard(win32clipboard: Any, retries: int = 5, delay_s: float = 0.02) -> bool:
    for _ in range(retries):
        try:
            win32clipboard.OpenClipboard()
            return True
        except Exception:
            time.sleep(delay_s)
    return False


def _paste_text(content: str) -> None:
    import win32clipboard

    old_text: str | None = None
    had_text = False
    if not _open_clipboard(win32clipboard):
        raise ToolError("Clipboard is busy; retry desktop_act type")
    try:
        if win32clipboard.IsClipboardFormatAvailable(win32con.CF_UNICODETEXT):
            old_text = win32clipboard.GetClipboardData(win32con.CF_UNICODETEXT)
            had_text = True
        win32clipboard.EmptyClipboard()
        win32clipboard.SetClipboardData(win32con.CF_UNICODETEXT, content)
    finally:
        win32clipboard.CloseClipboard()
    try:
        _send_shortcut("ctrl+v")
        time.sleep(0.08)
    finally:
        if _open_clipboard(win32clipboard):
            try:
                win32clipboard.EmptyClipboard()
                if had_text and old_text is not None:
                    win32clipboard.SetClipboardData(win32con.CF_UNICODETEXT, old_text)
            finally:
                win32clipboard.CloseClipboard()


def _require_xy(step: dict) -> tuple[int, int]:
    x = opt_int(step, "X", None)
    y = opt_int(step, "Y", None)
    if x is None or y is None:
        raise ToolError("X and Y are required for this action")
    return x, y


def _run_step(step: dict) -> str:
    action = str(step.get("Action") or "").strip().lower()
    if not action:
        raise ToolError("Action is required")
    user32 = ctypes.windll.user32

    if action == "move":
        x, y = _require_xy(step)
        user32.SetCursorPos(x, y)
        return f"moved to ({x}, {y})"
    if action == "click":
        x, y = _require_xy(step)
        _mouse_click(x, y, button="left", clicks=1)
        return f"clicked ({x}, {y})"
    if action == "double_click":
        x, y = _require_xy(step)
        _mouse_click(x, y, button="left", clicks=2)
        return f"double_clicked ({x}, {y})"
    if action == "right_click":
        x, y = _require_xy(step)
        _mouse_click(x, y, button="right", clicks=1)
        return f"right_clicked ({x}, {y})"
    if action == "scroll":
        x = opt_int(step, "X", None)
        y = opt_int(step, "Y", None)
        if x is not None and y is not None:
            user32.SetCursorPos(x, y)
            time.sleep(0.02)
        delta = step.get("Delta", -3)
        if isinstance(delta, bool) or not isinstance(delta, int):
            raise ToolError("Delta must be an integer")
        user32.mouse_event(_MOUSEEVENTF_WHEEL, 0, 0, delta * 120, 0)
        return f"scrolled delta={delta}"
    if action == "type":
        content = step.get("Text")
        if not isinstance(content, str):
            raise ToolError("Text is required for type")
        x = opt_int(step, "X", None)
        y = opt_int(step, "Y", None)
        if x is not None and y is not None:
            _mouse_click(x, y)
            time.sleep(0.05)
        if opt_bool(step, "Clear", False):
            _send_shortcut("ctrl+a")
            time.sleep(0.03)
            _send_shortcut("backspace")
            time.sleep(0.03)
        _paste_text(content)
        if opt_bool(step, "PressEnter", False):
            _send_shortcut("enter")
        return f"typed {len(content)} chars"
    if action == "shortcut":
        keys = step.get("Keys")
        if not isinstance(keys, str) or not keys.strip():
            raise ToolError("Keys is required for shortcut")
        _send_shortcut(keys)
        return f"shortcut {keys}"
    if action == "switch_window":
        needle = step.get("WindowTitle")
        if not isinstance(needle, str) or not needle.strip():
            raise ToolError("WindowTitle is required for switch_window")
        low = needle.strip().lower()
        _, windows = _list_windows(limit=80)
        match = next((w for w in windows if low in w["title"].lower()), None)
        if match is None:
            raise ToolError(f"window not found: {needle!r}")
        hwnd = match["hwnd"]
        win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        try:
            win32gui.SetForegroundWindow(hwnd)
        except Exception as exc:
            raise ToolError(f"cannot focus window {match['title']!r}: {exc}") from exc
        return f"switched to {match['title']!r}"
    if action == "wait":
        ms = opt_int(step, "WaitMs", 500) or 500
        if ms < 0 or ms > 10000:
            raise ToolError("WaitMs must be between 0 and 10000")
        time.sleep(ms / 1000.0)
        return f"waited {ms}ms"
    raise ToolError(f"unsupported Action: {action!r}")


async def _handle_desktop_snapshot(ctx: AppContext, args: dict) -> list[dict]:
    max_width = opt_int(args, "MaxWidth", 1280) or 1280
    quality = opt_int(args, "Quality", 75) or 75
    include_windows = opt_bool(args, "IncludeWindows", True)
    if not 320 <= max_width <= 1920:
        raise ToolError("MaxWidth must be between 320 and 1920")
    if not 30 <= quality <= 95:
        raise ToolError("Quality must be between 30 and 95")
    return await asyncio.to_thread(_snapshot_blocks, max_width, quality, include_windows)


async def _handle_desktop_act(ctx: AppContext, args: dict) -> list[dict]:
    if ctx.config.emergency_readonly:
        raise ToolError("emergency read-only mode is active")
    steps = args.get("Steps")
    if steps is None:
        steps = [args]
    if not isinstance(steps, list) or not steps:
        raise ToolError("Steps must be a non-empty list")
    if len(steps) > 30:
        raise ToolError("Steps cannot exceed 30 actions per call")
    for idx, item in enumerate(steps):
        if not isinstance(item, dict):
            raise ToolError(f"Steps[{idx}] must be an object")

    capture_after = opt_bool(args, "CaptureAfter", True)

    def _exec() -> list[dict]:
        _ensure_dpi_aware()
        logs = [_run_step(step) for step in steps]
        out = [text("Executed:\n" + "\n".join(f"- {entry}" for entry in logs))]
        if capture_after:
            time.sleep(0.3)
            out.extend(_snapshot_blocks())
        return out

    return await asyncio.to_thread(_exec)


def handlers() -> dict[str, Handler]:
    return {
        "desktop_snapshot": _handle_desktop_snapshot,
        "desktop_act": _handle_desktop_act,
    }
