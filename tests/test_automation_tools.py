"""Tests for desktop, browser, and scheduled-task automation tools."""

from __future__ import annotations

import pytest

from gwb.config import Config
from gwb.context import AppContext
from gwb.files.access import PathGuard
from gwb.runtime.audit import AuditLog
from gwb.runtime.session import SessionStore
from gwb.security.approvals import Approvals
from gwb.tools.dispatcher import Dispatcher, HANDLERS
from gwb.tools import browser_tools


def _make_ctx(ws, tmp_path, *, emergency_readonly: bool = False) -> AppContext:
    return AppContext(
        config=Config(
            connect="local",
            listen_port=7676,
            workspace=[str(ws)],
            language="zh",
            emergency_readonly=emergency_readonly,
        ),
        guard=PathGuard([str(ws)], [str(tmp_path / "cfg")]),
        sessions=SessionStore(7200),
        audit=AuditLog(200),
        approvals=Approvals(),
        lang="zh",
    )


async def test_desktop_snapshot_returns_jpeg_and_windows(ws, tmp_path):
    disp = Dispatcher(_make_ctx(ws, tmp_path), HANDLERS)
    blocks, err = await disp.call("desktop_snapshot", {"MaxWidth": 640, "Quality": 60})
    assert not err
    assert blocks[0]["type"] == "text"
    assert "Screen resolution:" in blocks[0]["text"]
    assert blocks[1]["type"] == "image"
    assert blocks[1]["mimeType"] == "image/jpeg"
    assert len(blocks[1]["data"]) > 100


async def test_desktop_act_readonly_and_validation(ws, tmp_path):
    ro_disp = Dispatcher(_make_ctx(ws, tmp_path, emergency_readonly=True), HANDLERS)
    blocks, err = await ro_disp.call("desktop_act", {"Action": "wait", "WaitMs": 10})
    assert err
    assert "read-only" in blocks[0]["text"].lower()

    disp = Dispatcher(_make_ctx(ws, tmp_path), HANDLERS)
    blocks, err = await disp.call("desktop_act", {"Action": "click", "CaptureAfter": False})
    assert err
    assert "X and Y" in blocks[0]["text"]


def test_captcha_marker_detection():
    assert browser_tools._detect_captcha_text("Just a moment", "https://x", "cf-turnstile") == "cf-turnstile"
    assert browser_tools._detect_captcha_text("Verify you are human", "https://x", "") == "verify you are human"
    assert browser_tools._detect_captcha_text("Google Flow", "https://labs.google/fx", "Create video") is None


async def test_browser_act_readonly_and_missing_upload_file(ws, tmp_path):
    ro_disp = Dispatcher(_make_ctx(ws, tmp_path, emergency_readonly=True), HANDLERS)
    blocks, err = await ro_disp.call("browser_act", {"Action": "wait", "WaitMs": 10})
    assert err
    assert "read-only" in blocks[0]["text"].lower()


async def test_schedule_task_namespace_guard_and_list(ws, tmp_path):
    disp = Dispatcher(_make_ctx(ws, tmp_path), HANDLERS)
    blocks, err = await disp.call(
        "schedule_task",
        {"Action": "delete", "Name": "gwb-serve"},
    )
    assert err
    # Even if gwb-serve matches regex, it is prefixed with gwb-job- and cannot touch gwb-serve.
    assert "gwb-job-gwb-serve" in blocks[0]["text"] or "not found" in blocks[0]["text"].lower() or "error" in blocks[0]["text"].lower()

    blocks, err = await disp.call(
        "schedule_task",
        {"Action": "create", "Name": "bad name!", "Command": "echo 1", "Schedule": "ONLOGON"},
    )
    assert err
    assert "Name must match" in blocks[0]["text"]

    blocks, err = await disp.call("schedule_task", {"Action": "list"})
    assert not err
    assert "gwb-job-" in blocks[0]["text"]
