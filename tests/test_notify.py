"""Tests for Windows Toast v2: AppId registration, dedup, throttle, and audit (B-04)."""

from __future__ import annotations

import subprocess
import sys

import pytest

from gwb.runtime.audit import AuditLog
from gwb.web import notify


@pytest.fixture(autouse=True)
def _reset():
    notify.reset_toast_state()
    yield
    notify.reset_toast_state()


def test_same_approval_id_deduplicates():
    sent: list[tuple[str, str]] = []
    r1 = notify.notify_approval(
        "app-1",
        "rm -rf foo",
        "http://127.0.0.1:7676/web",
        now=100.0,
        sender=lambda s, lbl: sent.append((s, lbl)),
        force=True,
    )
    r2 = notify.notify_approval(
        "app-1",
        "rm -rf foo",
        "http://127.0.0.1:7676/web",
        now=120.0,
        sender=lambda s, lbl: sent.append((s, lbl)),
        force=True,
    )
    assert r1 is not None and r1 != "throttled"
    assert r2 is None
    assert len(sent) == 1


def test_throttle_window_merges_three_approvals_into_first_plus_summary():
    sent: list[tuple[str, str]] = []
    sender = lambda s, lbl: sent.append((s, lbl))

    r1 = notify.notify_approval(
        "app-1", "cmd1", "http://127.0.0.1:7676/web", now=100.0, sender=sender, force=True
    )
    r2 = notify.notify_approval(
        "app-2", "cmd2", "http://127.0.0.1:7676/web", now=102.0, sender=sender, force=True
    )
    r3 = notify.notify_approval(
        "app-3", "cmd3", "http://127.0.0.1:7676/web", now=105.0, sender=sender, force=True
    )

    assert r1 != "throttled"
    assert r2 == "throttled"
    assert r3 == "throttled"
    assert len(sent) == 1

    summary_script = notify._flush_suppressed("http://127.0.0.1:7676/web", sender=sender)
    assert summary_script is not None
    assert "2 pending approvals" in summary_script
    assert len(sent) == 2
    assert sent[1][1] == "summary:2"


def test_appid_registry_failure_falls_back_to_powershell(monkeypatch):
    if sys.platform != "win32":
        pytest.skip("winreg is Windows-only")
    import winreg

    def _fail(*args, **kwargs):
        raise OSError("access denied")

    monkeypatch.setattr(winreg, "CreateKey", _fail)
    aid = notify.ensure_app_id()
    assert aid == notify._POWERSHELL_APP_ID
    assert notify.active_app_id() == notify._POWERSHELL_APP_ID


def test_toast_failure_and_success_recorded_in_audit(monkeypatch):
    audit = AuditLog(20)

    def _fail_run(*args, **kwargs):
        return subprocess.CompletedProcess(args[0], 1, stdout="", stderr="WinRT unavailable")

    monkeypatch.setattr(notify.subprocess, "run", _fail_run)
    notify._send_script("echo 1", label="app-x", audit=audit)
    assert notify.last_toast_error() == "WinRT unavailable"
    entries = audit.recent(5)
    assert len(entries) == 1
    assert entries[0]["ok"] is False
    assert "WinRT unavailable" in entries[0]["result"]

    def _ok_run(*args, **kwargs):
        return subprocess.CompletedProcess(args[0], 0, stdout="", stderr="")

    monkeypatch.setattr(notify.subprocess, "run", _ok_run)
    notify._send_script("echo 1", label="app-y", audit=audit)
    assert notify.last_toast_error() is None
    assert audit.recent(5)[-1]["ok"] is True


def test_notify_message_strips_web_launch_url(monkeypatch):
    plain = notify._build_ps_toast("T", "B", "", "gwb.bridge")
    assert "<toast><visual>" in plain
    assert "launch=" not in plain
    assert 'activationType="protocol"' not in plain

    captured: list[str] = []

    class FakeThread:
        def __init__(self, target=None, args=(), kwargs=None, **_kw):
            self._args = args

        def start(self):
            captured.append(str(self._args[0]))

    monkeypatch.setattr(notify.threading, "Thread", FakeThread)

    notify.notify_message("T", "B", "http://127.0.0.1:7676/web", force=True)
    notify.notify_message("T", "B", "https://bridge.example.com/web/", force=True)
    notify.notify_message("T", "B", "https://example.com/report", force=True)

    assert len(captured) == 3
    assert "launch=" not in captured[0]
    assert "launch=" not in captured[1]
    assert 'launch="https://example.com/report"' in captured[2]
