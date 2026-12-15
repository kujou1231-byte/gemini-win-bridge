"""The owner web console: server-rendered pages and their routes (Task 25).

Everything here is deliberately plain: one HTML layout, tables for the
pending approvals / running tasks / recent activity, forms that post
back to fixed paths, no JavaScript, no external resources (the CSP
allows only inline styles).  Login is a single password checked against
the PBKDF2 hash from auth.json; the session is an HMAC-signed cookie
(:mod:`gwb.web.cookies`) and every state-changing form must echo the
CSRF token that the login handed out.  Wrong passwords are throttled
per client address (:mod:`gwb.web.throttle`).

This transport is owner-facing only: it never appears in stdio mode,
and the MCP endpoint does not share its cookies.
"""

from __future__ import annotations

import html
import os
import time
from pathlib import Path
from typing import Any

from starlette.requests import Request
from starlette.responses import (
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
)
from starlette.routing import Route

from gwb.auth.owner import verify_token
from gwb.commands.tasks import Task
from gwb.commands.terminate import has_console, terminate_tree
from gwb.config import PERMISSION_MODES, Config, config_dir, save_config
from gwb.constants import APPROVAL_TTL_S, INSTRUCTIONS_VERSION
from gwb.context import AppContext
from gwb.files.access import validate_workspace_root
from gwb.files.history import SnapshotEntry, list_snapshots, restore_snapshot
from gwb.files.paths import PathError, resolve_real
from gwb.i18n import t
from gwb.runtime.session import CONFINEMENT_MODES, Session
from gwb.security.approvals import Approval
import gwb.tools.dispatcher  # noqa: F401 -- break command_tools <-> dispatcher import order
from gwb.tools.command_tools import TURBO_TTL_S, _check_turbo_expiry
from gwb.web.notify import last_toast_error, notify_message
from gwb.web.cookies import (
    CSRF_COOKIE,
    OWNER_COOKIE,
    OWNER_MAX_AGE,
    cookie_header,
    make_csrf_token,
    make_owner_cookie,
    new_csrf_secret,
    verify_csrf_token,
    verify_owner_cookie,
)
from gwb.web.throttle import LoginThrottle

#: How many audit entries the home page shows.
_AUDIT_RECENT = 50
#: Characters kept of a task's command in the running table.
_TASK_CMD_CHARS = 120
#: The security header set every /web response carries (§5.9) — the
#: OAuth consent page (Task 26) shares the same set.
SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'",
}


def escape(s: Any) -> str:
    """HTML-escape *s* (quotes included), so command text can never break out."""
    return html.escape(str(s), quote=True)


def layout(title: str, body: str, lang: str) -> str:
    """The one page frame: doctype, charset, viewport, noindex, inline style.

    The style block is intentionally small — system fonts, wrapped
    ``pre`` for long commands, plain table borders and buttons — and is
    the only CSS the console may ever load.
    """
    return (
        "<!doctype html>\n"
        f'<html lang="{escape(lang)}">\n'
        "<head>\n"
        '<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        '<meta name="robots" content="noindex">\n'
        f"<title>{escape(title)}</title>\n"
        "<style>\n"
        ":root{color-scheme:light dark}\n"
        "body{font-family:system-ui,-apple-system,'Segoe UI',sans-serif;"
        "max-width:60em;margin:0 auto;padding:0 1rem;line-height:1.4}\n"
        "table{border-collapse:collapse;width:100%}\n"
        "th,td{border:1px solid #8884;padding:.25rem .5rem;"
        "text-align:left;vertical-align:top}\n"
        "pre{white-space:pre-wrap;word-break:break-all;margin:0}\n"
        "form{display:inline-block;margin:0 .25rem .25rem 0}\n"
        "button{cursor:pointer}\n"
        ".msg{color:#c00}\n"
        ".muted{color:#888}\n"
        "</style>\n"
        "</head>\n"
        f"<body>\n{body}</body>\n</html>\n"
    )


def _paras(messages, lang: str) -> str:
    """The *messages* (``(key, kwargs)`` pairs) as error paragraphs.

    Each paragraph carries its key in ``data-i18n`` so tests and future
    tooling can address the message kind, while the text itself is the
    localized, escaped rendering.
    """
    out = []
    for key, kw in messages:
        out.append(
            f'<p class="msg" data-i18n="{escape(key)}">'
            f"{escape(t(key, lang, **kw))}</p>"
        )
    return "\n".join(out)


def _title_h1(lang: str) -> str:
    return f"<h1>{escape(t('web.title', lang))}</h1>"


def render_login(
    msg: list[tuple[str, dict]] | None,
    next_url: str,
    csrf: str | None,
    lang: str,
    *,
    locked: bool = False,
) -> str:
    """The login page.

    *msg* renders zero or more message paragraphs (bad password,
    throttle countdown).  While *locked* there is no password field at
    all — a locked-out client is not even offered the form.  *csrf* is
    unused on the login form itself (no session exists yet) and only
    reserved for symmetry with the other forms.
    """
    parts = [_title_h1(lang), f"<h2>{escape(t('web.login_title', lang))}</h2>"]
    if msg:
        parts.append(_paras(msg, lang))
    if not locked:
        parts.append(
            '<form method="post" action="/web/login">\n'
            f'<input type="hidden" name="next" value="{escape(next_url)}">\n'
            f'<label for="password">{escape(t("web.login_password", lang))}</label>\n'
            '<input type="password" id="password" name="password" autocomplete="current-password">\n'
            f'<button type="submit">{escape(t("web.login_title", lang))}</button>\n'
            "</form>"
        )
    return layout(t("web.login_title", lang), "\n".join(parts), lang)


def _post_form(action: str, hidden: dict[str, str], label: str, **attrs: str) -> str:
    fields = "".join(
        f'<input type="hidden" name="{escape(k)}" value="{escape(v)}">'
        for k, v in hidden.items()
    )
    attr_s = "".join(f' {escape(k)}="{escape(v)}"' for k, v in attrs.items())
    return (
        f'<form method="post" action="{escape(action)}">{fields}'
        f"<button type=\"submit\"{attr_s}>{escape(label)}</button></form>"
    )


def render_home(
    pending: list[Approval],
    tasks: list[tuple[str, Task]],
    audit: list[dict],
    csrf: str,
    lang: str,
    now: float,
    *,
    permission_mode: str = "default",
    workspaces: list[str] | None = None,
    history_entries: list[SnapshotEntry] | None = None,
    toast_error: str | None = None,
    turbo_remaining: int | None = None,
    turbo_expired: bool = False,
    emergency_readonly: bool = False,
    sessions: list[Session] | None = None,
    audit_persist_error: str | None = None,
    workspace_claims: list | None = None,
    freshness: dict[str, Any] | None = None,
    instructions_version: str = INSTRUCTIONS_VERSION,
) -> str:
    """The console home: pending approvals, running tasks, recent activity.

    Every value is escaped; commands render inside ``<pre>`` so their
    shape survives; every form posts back with the *csrf* token and the
    row's id in hidden fields.
    """
    parts = [_title_h1(lang)]
    parts.append(
        _post_form(
            "/web/logout",
            {"csrf_token": csrf},
            t("web.logout", lang),
        )
    )
    if audit_persist_error:
        parts.append(
            '<p class="msg" data-i18n="web.audit_persist_error">'
            "<strong>Audit Disk Persist Error</strong>: "
            f"{escape(audit_persist_error)} (degraded to in-memory only)</p>"
        )
    if emergency_readonly:
        parts.append(
            '<p class="msg" style="color:#f85149"><strong>EMERGENCY READ-ONLY ACTIVE</strong>: '
            "all file writes and command executions are blocked.</p>"
        )
        parts.append(
            _post_form(
                "/web/emergency",
                {"action": "resume", "csrf_token": csrf},
                "Resume Writes",
            )
        )
    else:
        parts.append(
            _post_form(
                "/web/emergency",
                {"action": "stop", "csrf_token": csrf},
                "Emergency Read-Only Stop",
            )
        )
    # --- connection freshness (C-06) -----------------------------------------
    fresh = freshness or {}
    last_init_ts = fresh.get("last_initialize_ts")
    last_call_ts = fresh.get("last_call_ts")
    init_str = (
        time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(last_init_ts))
        if last_init_ts
        else "(none)"
    )
    call_str = (
        time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(last_call_ts))
        if last_call_ts
        else "(none)"
    )
    sess_count = len(sessions or ())
    stale_html = ""
    if fresh.get("stale"):
        stale_html = (
            ' <span class="msg" data-i18n="web.stale_connection">'
            "连接可能已过期，续聊前请先做一次小探测 "
            "(Connection may be stale after >30 min idle; run a small read_file probe first)</span>"
        )
    parts.append(
        "<h2>Connection Status</h2>"
        f"<p><strong>Last initialize:</strong> {escape(init_str)} | "
        f"<strong>Last tool call:</strong> {escape(call_str)} | "
        f"<strong>Transport sessions:</strong> {sess_count} | "
        f"<strong>Instructions:</strong> <code>{escape(instructions_version)}</code>"
        f'{stale_html} | <a href="/web/recovery">断连恢复操作单 / Recovery Runbook</a></p>'
    )
    if toast_error:
        parts.append(
            f'<p class="msg">Toast notification error: {escape(toast_error)}</p>'
        )
    if turbo_expired:
        parts.append(
            '<p class="msg">Turbo mode expired after 30 minutes and reverted to default.</p>'
        )

    # --- permission mode -----------------------------------------------------
    parts.append(f"<h2>{escape(t('web.permission_mode', lang))}</h2>")
    if permission_mode == "turbo" and turbo_remaining is not None:
        mins = max(1, (turbo_remaining + 59) // 60)
        parts.append(f'<p class="msg">Turbo active (~{mins} min remaining)</p>')
    options = "".join(
        f'<option value="{escape(m)}"'
        f'{" selected" if m == permission_mode else ""}>'
        f"{escape(t(f'web.perm_{m}', lang))}</option>"
        for m in PERMISSION_MODES
    )
    parts.append(
        '<form method="post" action="/web/permission">'
        f'<input type="hidden" name="csrf_token" value="{escape(csrf)}">'
        f'<select name="permission_mode">{options}</select> '
        f'<button type="submit">{escape(t("web.permission_save", lang))}</button>'
        "</form>"
    )

    # --- workspaces ----------------------------------------------------------
    parts.append(f"<h2>{escape(t('web.workspaces', lang))}</h2>")
    ws_list = list(workspaces or ())
    if ws_list:
        ws_rows = []
        for root in ws_list:
            rm_btn = (
                _post_form(
                    "/web/workspace",
                    {"action": "remove", "path": root, "csrf_token": csrf},
                    t("web.workspace_remove", lang),
                )
                if len(ws_list) > 1
                else ""
            )
            status_badge = (
                "<span>OK</span>"
                if os.path.isdir(root)
                else '<span style="color:#f85149">MISSING</span>'
            )
            ws_rows.append(
                f"<tr><td><pre>{escape(root)}</pre></td><td>{status_badge}</td><td>{rm_btn}</td></tr>"
            )
        parts.append("<table>" + "".join(ws_rows) + "</table>")
    parts.append(
        '<form method="post" action="/web/workspace">'
        f'<input type="hidden" name="csrf_token" value="{escape(csrf)}">'
        '<input type="hidden" name="action" value="add">'
        f'<input type="text" name="path" placeholder="{escape(t("web.workspace_placeholder", lang))}" size="40"> '
        f'<button type="submit">{escape(t("web.workspace_add", lang))}</button>'
        "</form>"
    )
    parts.append(
        '<p class="muted">Tip: add specific project folders (and remove broad parent '
        "directories) to isolate claims, memory, and tasks per project.</p>"
    )

    # --- workspace claims (C-02) ---------------------------------------------
    parts.append("<h2>Workspace Claims</h2>")
    claims_list = list(workspace_claims or ())
    if claims_list:
        crows = [
            "<tr><th>Workspace</th><th>Path</th><th>Claimed</th><th>Last Active</th><th></th></tr>"
        ]
        for cl in claims_list:
            c_time = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(cl.claimed_at))
            a_time = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(cl.last_active))
            crows.append(
                "<tr>"
                f"<td><pre>{escape(cl.workspace)}</pre></td>"
                f"<td><pre>{escape(cl.path)}</pre></td>"
                f"<td>{escape(c_time)}</td>"
                f"<td>{escape(a_time)}</td>"
                "<td>"
                + _post_form(
                    "/web/claims/release",
                    {"workspace": cl.workspace, "path": cl.path, "csrf_token": csrf},
                    "Release",
                )
                + "</td>"
                "</tr>"
            )
        parts.append("<table>" + "".join(crows) + "</table>")
    else:
        parts.append('<p class="muted">No active workspace claims.</p>')

    # --- sessions & confinement (B-07) ---------------------------------------
    parts.append("<h2>Sessions</h2>")
    sess_list = list(sessions or ())
    if sess_list:
        srows = [
            "<tr><th>Session</th><th>Confinement</th><th>Bound Root</th><th>Update</th></tr>"
        ]
        for s in sess_list:
            opts = "".join(
                f'<option value="{escape(m)}"{" selected" if m == s.confinement else ""}>{escape(m)}</option>'
                for m in CONFINEMENT_MODES
            )
            bound_val = s.bound_root or ""
            srows.append(
                "<tr>"
                f"<td>{escape(s.id)}</td>"
                f"<td>{escape(s.confinement)}</td>"
                f"<td><pre>{escape(bound_val or '-')}</pre></td>"
                "<td>"
                '<form method="post" action="/web/session">'
                f'<input type="hidden" name="csrf_token" value="{escape(csrf)}">'
                f'<input type="hidden" name="session_id" value="{escape(s.id)}">'
                f'<select name="confinement">{opts}</select> '
                f'<input type="text" name="bound_root" value="{escape(bound_val)}" placeholder="Bound root (optional)" size="28"> '
                '<button type="submit">Save</button>'
                "</form>"
                "</td>"
                "</tr>"
            )
        parts.append("<table>" + "".join(srows) + "</table>")
    else:
        parts.append('<p class="muted">No active sessions.</p>')

    # --- pending approvals ---------------------------------------------------
    parts.append(f"<h2>{escape(t('web.pending', lang))}</h2>")
    if pending:
        rows = [
            "<tr>"
            "<th>ID</th>"
            f"<th>{escape(t('web.session_col', lang))}</th>"
            f"<th>{escape(t('web.command', lang))}</th>"
            f"<th>{escape(t('web.reason', lang))}</th>"
            "<th>s</th>"
            "<th></th>"
            "</tr>"
        ]
        for approval in pending:
            left = max(0, int(approval.created + APPROVAL_TTL_S - now))
            rows.append(
                "<tr>"
                f"<td>{escape(approval.id[:8])}</td>"
                f"<td>{escape(approval.session_id)}</td>"
                f"<td><pre>{escape(approval.command)}</pre></td>"
                f"<td>{escape(approval.reason)}</td>"
                f"<td>{escape(t('web.remaining', lang, n=left))}</td>"
                "<td>"
                + _post_form(
                    "/web/approve",
                    {"approval_id": approval.id, "csrf_token": csrf},
                    t("web.approve", lang),
                )
                + _post_form(
                    "/web/deny",
                    {"approval_id": approval.id, "csrf_token": csrf},
                    t("web.deny", lang),
                )
                + "</td>"
                "</tr>"
            )
        parts.append("<table>" + "".join(rows) + "</table>")
    else:
        parts.append(
            f'<p class="muted" data-i18n="web.no_pending">'
            f"{escape(t('web.no_pending', lang))}</p>"
        )

    # --- running tasks ---------------------------------------------------------
    parts.append(f"<h2>{escape(t('web.running', lang))}</h2>")
    if tasks:
        rows = [
            "<tr>"
            "<th>ID</th>"
            f"<th>{escape(t('web.session_col', lang))}</th>"
            f"<th>{escape(t('web.command', lang))}</th>"
            "<th>s</th>"
            "<th></th>"
            "</tr>"
        ]
        for session_id, task in tasks:
            command = (task.summary or task.command)[:_TASK_CMD_CHARS]
            age = max(0, int(now - task.started))
            rows.append(
                "<tr>"
                f"<td>{escape(task.id)}</td>"
                f"<td>{escape(session_id)}</td>"
                f"<td><pre>{escape(command)}</pre></td>"
                f"<td>{age} s</td>"
                "<td>"
                + _post_form(
                    "/web/kill",
                    {"task_id": task.id, "csrf_token": csrf},
                    t("web.kill", lang),
                    title=t("web.confirm_kill", lang),
                )
                + "</td>"
                "</tr>"
            )
        parts.append("<table>" + "".join(rows) + "</table>")
    else:
        parts.append(
            f'<p class="muted" data-i18n="web.no_running">'
            f"{escape(t('web.no_running', lang))}</p>"
        )

    # --- recent activity ---------------------------------------------------------
    parts.append(
        f"<h2>{escape(t('web.activity', lang))} "
        '<small><a href="/web/audit">View Disk Audit / 按日期查看落盘记录</a></small></h2>'
    )
    if audit:
        rows = [
            "<tr>"
            f"<th>{escape(t('web.time_col', lang))}</th>"
            f"<th>{escape(t('web.session_col', lang))}</th>"
            f"<th>{escape(t('web.tool_col', lang))}</th>"
            f"<th>{escape(t('web.status_col', lang))}</th>"
            "</tr>"
        ]
        for entry in audit:
            stamp = time.strftime("%H:%M:%S", time.localtime(entry["ts"]))
            rows.append(
                "<tr>"
                f"<td>{escape(stamp)}</td>"
                f"<td>{escape(entry['session'])}</td>"
                f"<td>{escape(entry['tool'])}</td>"
                f"<td>{'ok' if entry['ok'] else 'ERR'}</td>"
                "</tr>"
            )
        parts.append("<table>" + "".join(rows) + "</table>")
    else:
        parts.append(
            f'<p class="muted" data-i18n="web.no_activity">'
            f"{escape(t('web.no_activity', lang))}</p>"
        )

    # --- file snapshot history (B-01) ----------------------------------------
    parts.append("<h2>File History / Snapshots</h2>")
    hist = list(history_entries or ())
    if hist:
        hrows = [
            "<tr>"
            "<th>Time</th>"
            "<th>Session</th>"
            "<th>Op</th>"
            "<th>Path</th>"
            "<th></th>"
            "</tr>"
        ]
        for item in hist:
            hrows.append(
                "<tr>"
                f"<td>{escape(item.timestamp)}</td>"
                f"<td>{escape(item.session_id)}</td>"
                f"<td>{escape(item.operation)}</td>"
                f"<td><pre>{escape(item.path)}</pre></td>"
                "<td>"
                + _post_form(
                    "/web/history/restore",
                    {"entry_id": item.id, "csrf_token": csrf},
                    "Restore",
                )
                + "</td>"
                "</tr>"
            )
        parts.append("<table>" + "".join(hrows) + "</table>")
    else:
        parts.append('<p class="muted">No snapshots recorded yet.</p>')

    return layout(t("web.title", lang), "\n".join(parts), lang)


def render_turbo_confirm(csrf: str, lang: str) -> str:
    """Two-step confirmation page before enabling Turbo mode (B-05)."""
    body = "\n".join(
        (
            _title_h1(lang),
            "<h2>Confirm Turbo Mode</h2>",
            "<p class=\"msg\">Turbo mode skips dangerous-command approval prompts for 30 minutes "
            "(all bypassed commands are still logged in the audit log; automatically reverts to default).</p>",
            _post_form(
                "/web/permission",
                {
                    "permission_mode": "turbo",
                    "confirm_turbo": "1",
                    "csrf_token": csrf,
                },
                "Confirm Enable Turbo (30 min)",
            ),
            '<p><a href="/web">Cancel</a></p>',
        )
    )
    return layout("Confirm Turbo Mode", body, lang)


def render_emergency_confirm(csrf: str, lang: str) -> str:
    """Two-step confirmation page before enabling global emergency stop (B-08)."""
    body = "\n".join(
        (
            _title_h1(lang),
            "<h2>Confirm Emergency Read-Only Stop</h2>",
            '<p class="msg">Enabling emergency read-only stop immediately blocks all file writes, '
            "edits, and command executions across every session (including turbo and auto) until "
            "you manually resume.</p>",
            _post_form(
                "/web/emergency",
                {
                    "action": "stop",
                    "confirm_emergency": "1",
                    "csrf_token": csrf,
                },
                "Confirm Emergency Stop",
            ),
            '<p><a href="/web">Cancel</a></p>',
        )
    )
    return layout("Confirm Emergency Stop", body, lang)


def _parse_day_hm(
    date_str: str, hm: str, *, end_of_minute: bool = False
) -> float | None:
    """Parse ``YYYY-MM-DD`` + ``HH:MM`` into local epoch seconds, or None."""
    try:
        sec = ":59" if end_of_minute else ":00"
        st = time.strptime(f"{date_str} {hm}{sec}", "%Y-%m-%d %H:%M:%S")
        return time.mktime(st)
    except ValueError:
        return None


def render_audit_page(
    entries: list[dict[str, Any]],
    dates: list[str],
    selected_date: str,
    from_hm: str,
    to_hm: str,
    lang: str,
    *,
    persist_error: str | None = None,
) -> str:
    """Read-only disk audit viewer filtered by date and optional HH:MM range."""
    parts = [
        _title_h1(lang),
        '<p><a href="/web">Back to /web</a></p>',
        "<h2>Disk Audit Log</h2>",
    ]
    if persist_error:
        parts.append(
            '<p class="msg" data-i18n="web.audit_persist_error">'
            "<strong>Audit Disk Persist Error</strong>: "
            f"{escape(persist_error)}</p>"
        )
    date_opts = "".join(
        f'<option value="{escape(d)}"'
        f'{" selected" if d == selected_date else ""}>{escape(d)}</option>'
        for d in (dates or [selected_date])
    )
    parts.append(
        '<form method="get" action="/web/audit">'
        f'<label>Date <select name="date">{date_opts}</select></label> '
        f'<label>From <input type="text" name="from" value="{escape(from_hm)}" '
        'placeholder="HH:MM" size="6"></label> '
        f'<label>To <input type="text" name="to" value="{escape(to_hm)}" '
        'placeholder="HH:MM" size="6"></label> '
        '<button type="submit">Filter</button>'
        "</form>"
    )
    if entries:
        rows = [
            "<tr>"
            "<th>Time</th>"
            "<th>Event</th>"
            "<th>Tool</th>"
            "<th>Status</th>"
            "<th>Reason</th>"
            "<th>Workspace</th>"
            "<th>Session</th>"
            "<th>Logical</th>"
            "<th>Result</th>"
            "</tr>"
        ]
        for item in entries:
            stamp = item.get("iso") or time.strftime(
                "%Y-%m-%d %H:%M:%S", time.localtime(item.get("ts", 0))
            )
            rows.append(
                "<tr>"
                f"<td>{escape(stamp)}</td>"
                f"<td>{escape(item.get('event') or 'tool_call')}</td>"
                f"<td>{escape(item.get('tool') or '')}</td>"
                f"<td>{'ok' if item.get('ok') else 'ERR'}</td>"
                f"<td>{escape(item.get('reason') or '')}</td>"
                f"<td><pre>{escape(item.get('workspace') or '')}</pre></td>"
                f"<td>{escape(item.get('session') or '')}</td>"
                f"<td>{escape(item.get('logical_session') or '')}</td>"
                f"<td><pre>{escape(item.get('result') or '')}</pre></td>"
                "</tr>"
            )
        parts.append("<table>" + "".join(rows) + "</table>")
    else:
        parts.append('<p class="muted">No audit entries for this filter.</p>')
    return layout("Disk Audit Log", "\n".join(parts), lang)


def render_recovery_page(lang: str) -> str:
    """Disconnect & stale-connection recovery runbook (C-06)."""
    parts = [
        _title_h1(lang),
        '<p><a href="/web">Back to /web</a></p>',
        "<h2>断连恢复操作单 / Reconnect Runbook</h2>",
        "<ol>"
        "<li><strong>重启 serve</strong>：停止旧的 <code>gwb serve</code> 后重新启动（确保加载最新配置与隧道）。</li>"
        "<li><strong>重连连接器</strong>：在 Gemini Web 中重新连接一次 Gemini Win Bridge 连接器，不要沿用重启前的旧连接状态。</li>"
        "<li><strong>先小探测</strong>：每轮对话开始先让模型用 <code>read_file</code> 读一个项目小文件；探测成功再继续设计或编码。</li>"
        "<li><strong>探测失败时回传信息</strong>：记录发生时间（精确到分钟）、模型回复截图、以及 <a href='/web/audit'>/web/audit</a> 对应时段的审计记录。</li>"
        "</ol>"
        "<p class='muted'>注意：服务端已按工作区键控认领与记忆；若 Gemini Web 本身未发出工具请求（第一层现象），请按以上步骤重连后让模型先调 <code>memory_read</code> 续作。</p>",
    ]
    return layout("Reconnect Runbook", "\n".join(parts), lang)


def no_password_page(lang: str) -> str:
    """The page every /web URL shows while no owner password exists."""
    body = "\n".join(
        (
            _title_h1(lang),
            f'<p class="msg" data-i18n="web.no_password_yet">'
            f"{escape(t('web.no_password_yet', lang))}</p>",
            "<p><code>gwb password</code></p>",
        )
    )
    return layout(t("web.title", lang), body, lang)


def web_routes(
    ctx: AppContext,
    cfg: Config,
    *,
    owner_hash: str | None,
    csrf_secret: bytes | None = None,
    throttle: LoginThrottle | None = None,
    auth_dir: Any = None,
) -> list[Route]:
    """The ``/web`` routes for *ctx*/*cfg*.

    *owner_hash* is the PBKDF2 hash from auth.json, read by the caller
    (``cli.cmd_serve``); ``None`` means no password is configured and
    every page degrades to the ``web.no_password_yet`` notice with the
    ``gwb password`` hint — there is no login to offer.  *csrf_secret*
    defaults to a fresh :func:`new_csrf_secret` when the caller does
    not pass one; *throttle* defaults to a fresh :class:`LoginThrottle`.
    """
    if csrf_secret is None:
        csrf_secret = new_csrf_secret()
    throttle = throttle if throttle is not None else LoginThrottle()
    lang = cfg.language
    # Only the HTTPS-tunneled modes may mark the cookies Secure; plain
    # local mode serves http://127.0.0.1, where Secure would drop them.
    secure = cfg.connect in ("tailscale", "cloudflare", "public")
    _cached_hash = owner_hash
    _cached_mtime: int | None = None

    def _current_owner_hash() -> str | None:
        nonlocal _cached_hash, _cached_mtime
        if auth_dir is None:
            return owner_hash
        from pathlib import Path
        from gwb.auth.owner import load_owner_hash

        auth_file = Path(auth_dir) / "auth.json"
        try:
            mtime = auth_file.stat().st_mtime_ns
        except OSError:
            mtime = None
        if mtime != _cached_mtime:
            _cached_mtime = mtime
            _cached_hash = load_owner_hash(Path(auth_dir))
        return _cached_hash

    def _headers() -> dict[str, str]:
        return dict(SECURITY_HEADERS)

    def _redirect(target: str) -> RedirectResponse:
        return RedirectResponse(target, status_code=303, headers=_headers())

    def _set_cookie(resp, name: str, value: str, max_age: int, *, delete: bool = False):
        resp.raw_headers.append(
            (
                b"set-cookie",
                cookie_header(name, value, max_age, secure=secure, delete=delete).encode(
                    "latin-1"
                ),
            )
        )
        return resp

    def _safe_next(value: Any) -> str:
        """*value* when it is a relative /web path, else ``/web``.

        Anything else — absolute URLs, scheme-relative, foreign paths —
        would turn the login redirect into an open redirect.
        """
        if isinstance(value, str) and value.startswith("/web"):
            return value
        return "/web"

    def _client_key(request: Request) -> str:
        return request.client.host if request.client else "unknown"

    def require_owner(request: Request) -> RedirectResponse | None:
        """A login redirect when the owner cookie is missing or stale.

        ``None`` means the request may proceed.  With no password
        configured there is nothing to verify and nobody can ever be
        logged in, so the redirect (to the notice page) always applies.
        Only a GET carries ``next`` — a POST target has no page to land
        on after logging in, so it just returns to the console home.
        """
        cur_hash = _current_owner_hash()
        if cur_hash is None or not verify_owner_cookie(
            request.cookies.get(OWNER_COOKIE), cur_hash
        ):
            if request.method == "GET":
                return _redirect(f"/web/login?next={request.url.path}")
            return _redirect("/web/login")
        return None

    def check_csrf(request: Request, form: Any, secret: bytes) -> PlainTextResponse | None:
        """A 403 response unless the form token and cookie agree and verify.

        Requiring both to be present, equal and correctly signed under
        the process secret means a form posted from another origin can
        neither reuse a guessed token nor ride on the cookie alone.
        """
        token = form.get("csrf_token")
        cookie = request.cookies.get(CSRF_COOKIE)
        if (
            isinstance(token, str)
            and token
            and token == cookie
            and verify_csrf_token(token, secret)
        ):
            return None
        return PlainTextResponse(
            t("web.bad_csrf", lang), status_code=403, headers=_headers()
        )

    def _not_found() -> PlainTextResponse:
        return PlainTextResponse(
            t("web.not_found", lang), status_code=404, headers=_headers()
        )

    def _throttled_login(messages: list[tuple[str, dict]], next_url: str, status: int):
        """The login page while the client address is locked out."""
        return HTMLResponse(
            render_login(messages, next_url, None, lang, locked=True),
            status_code=status,
            headers=_headers(),
        )

    async def home(request: Request):
        if _current_owner_hash() is None:
            return HTMLResponse(no_password_page(lang), headers=_headers())
        gate = require_owner(request)
        if gate is not None:
            return gate
        now = time.time()
        active_mode = _check_turbo_expiry(ctx, now=now)
        turbo_rem = (
            max(0, int(ctx.turbo_expires_at - now))
            if active_mode == "turbo" and ctx.turbo_expires_at is not None
            else None
        )
        pending = ctx.approvals.pending(now)
        seen_tasks: dict[str, tuple[str, Task]] = {}
        for session in ctx.sessions.all():
            for task in session.tasks.running():
                seen_tasks[task.id] = (session.id, task)
        for ws, reg in ctx.sessions.workspace_tasks.items():
            for task in reg.running():
                if task.id not in seen_tasks:
                    seen_tasks[task.id] = (ws, task)
        tasks = list(seen_tasks.values())
        audit = ctx.audit.recent(_AUDIT_RECENT)
        csrf = request.cookies.get(CSRF_COOKIE)
        reissue = not verify_csrf_token(csrf, csrf_secret)
        if reissue:
            # No usable token in the browser (expired cookie, cleared
            # jar): mint one so the forms below work after this load.
            csrf = make_csrf_token(csrf_secret)
        response = HTMLResponse(
            render_home(
                pending,
                tasks,
                audit,
                csrf,
                lang,
                now,
                permission_mode=ctx.config.permission_mode,
                workspaces=ctx.config.workspace,
                history_entries=list_snapshots(limit=20),
                toast_error=last_toast_error(),
                turbo_remaining=turbo_rem,
                turbo_expired=ctx.turbo_expired_notice,
                emergency_readonly=ctx.config.emergency_readonly,
                sessions=ctx.sessions.all(),
                audit_persist_error=ctx.audit.persist_error,
                workspace_claims=ctx.sessions.workspace_claims.list_active(now),
                freshness=ctx.audit.connection_freshness(now=now),
                instructions_version=INSTRUCTIONS_VERSION,
            ),
            headers=_headers(),
        )
        if reissue:
            _set_cookie(response, CSRF_COOKIE, csrf, OWNER_MAX_AGE)
        return response

    async def login_get(request: Request):
        if _current_owner_hash() is None:
            return HTMLResponse(no_password_page(lang), headers=_headers())
        next_url = _safe_next(request.query_params.get("next"))
        remaining = throttle.is_locked(_client_key(request))
        if remaining:
            # Viewing the page while locked out still answers 200 — the
            # throttle is about attempts, and the form is simply not
            # offered (no password field while locked).
            return _throttled_login(
                [
                    ("web.login_throttled", {}),
                    ("web.remaining", {"n": remaining}),
                ],
                next_url,
                200,
            )
        return HTMLResponse(
            render_login(None, next_url, None, lang), headers=_headers()
        )

    async def login_post(request: Request):
        cur_hash = _current_owner_hash()
        if cur_hash is None:
            return PlainTextResponse(
                t("web.no_password_yet", lang), status_code=403, headers=_headers()
            )
        form = await request.form()
        next_url = _safe_next(form.get("next"))
        key = _client_key(request)
        remaining = throttle.is_locked(key)
        if remaining:
            return _throttled_login(
                [
                    ("web.login_throttled", {}),
                    ("web.remaining", {"n": remaining}),
                ],
                next_url,
                429,
            )
        password = form.get("password")
        if not isinstance(password, str) or not verify_token(password, cur_hash):
            throttle.record_failure(key, time.time())
            return HTMLResponse(
                render_login([("web.login_bad", {})], next_url, None, lang),
                status_code=401,
                headers=_headers(),
            )
        throttle.reset(key)
        response = _redirect(next_url)
        now = time.time()
        _set_cookie(
            response, OWNER_COOKIE, make_owner_cookie(cur_hash, now), OWNER_MAX_AGE
        )
        _set_cookie(
            response, CSRF_COOKIE, make_csrf_token(csrf_secret), OWNER_MAX_AGE
        )
        return response

    async def approve(request: Request):
        gate = require_owner(request)
        if gate is not None:
            return gate
        form = await request.form()
        bad = check_csrf(request, form, csrf_secret)
        if bad is not None:
            return bad
        approval_id = str(form.get("approval_id") or "")
        if ctx.approvals.approve(approval_id) is None:
            return _not_found()
        ctx.audit.add(
            "owner",
            "approval",
            {"approval_id": approval_id, "decision": "approved"},
            True,
            "approved",
            event="approval",
        )
        return _redirect("/web")

    async def deny(request: Request):
        gate = require_owner(request)
        if gate is not None:
            return gate
        form = await request.form()
        bad = check_csrf(request, form, csrf_secret)
        if bad is not None:
            return bad
        approval_id = str(form.get("approval_id") or "")
        if not ctx.approvals.deny(approval_id):
            return _not_found()
        ctx.audit.add(
            "owner",
            "approval",
            {"approval_id": approval_id, "decision": "denied"},
            True,
            "denied",
            event="approval",
        )
        return _redirect("/web")

    async def kill(request: Request):
        gate = require_owner(request)
        if gate is not None:
            return gate
        form = await request.form()
        bad = check_csrf(request, form, csrf_secret)
        if bad is not None:
            return bad
        task_id = str(form.get("task_id") or "")
        for session in ctx.sessions.all():
            task = session.tasks.get(task_id)
            if task is not None and task.status == "running":
                task.killed = True
                await terminate_tree(
                    task.proc,
                    can_signal=not task.daemon and has_console(),
                    job=task.job,
                )
                return _redirect("/web")
        for reg in ctx.sessions.workspace_tasks.values():
            task = reg.get(task_id)
            if task is not None and task.status == "running":
                task.killed = True
                await terminate_tree(
                    task.proc,
                    can_signal=not task.daemon and has_console(),
                    job=task.job,
                )
                return _redirect("/web")
        return _not_found()

    async def permission(request: Request):
        gate = require_owner(request)
        if gate is not None:
            return gate
        form = await request.form()
        bad = check_csrf(request, form, csrf_secret)
        if bad is not None:
            return bad
        mode = str(form.get("permission_mode") or "")
        if mode not in PERMISSION_MODES:
            return PlainTextResponse(
                t("web.not_found", lang), status_code=400, headers=_headers()
            )
        if mode == "turbo" and str(form.get("confirm_turbo") or "") != "1":
            csrf = str(form.get("csrf_token") or "")
            return HTMLResponse(
                render_turbo_confirm(csrf, lang),
                headers=_headers(),
            )
        ctx.config.permission_mode = mode
        cfg.permission_mode = mode
        if mode == "turbo":
            ctx.turbo_expires_at = time.time() + TURBO_TTL_S
            ctx.turbo_expired_notice = False
        else:
            ctx.turbo_expires_at = None
            ctx.turbo_expired_notice = False
        ctx.audit.add("owner", "permission_mode", {"mode": mode}, True, f"set-{mode}")
        save_config(ctx.config)
        return _redirect("/web")

    async def history_restore(request: Request):
        gate = require_owner(request)
        if gate is not None:
            return gate
        form = await request.form()
        bad = check_csrf(request, form, csrf_secret)
        if bad is not None:
            return bad
        entry_id = str(form.get("entry_id") or "")
        try:
            msg = restore_snapshot(entry_id, guard=ctx.guard)
        except PathError as exc:
            return PlainTextResponse(str(exc), status_code=400, headers=_headers())
        ctx.audit.add("owner", "history_restore", {"entry_id": entry_id}, True, msg)
        return _redirect("/web")

    async def workspace(request: Request):
        gate = require_owner(request)
        if gate is not None:
            return gate
        form = await request.form()
        bad = check_csrf(request, form, csrf_secret)
        if bad is not None:
            return bad
        action = str(form.get("action") or "")
        raw_path = str(form.get("path") or "").strip()
        roots = list(ctx.config.workspace)
        if action == "add":
            try:
                resolved = validate_workspace_root(raw_path, config_dir())
            except ValueError as exc:
                return PlainTextResponse(
                    t("web.workspace_bad", lang, detail=str(exc)),
                    status_code=400,
                    headers=_headers(),
                )
            existing = {os.path.normcase(resolve_real(r)) for r in roots}
            if os.path.normcase(resolved) not in existing:
                roots.append(resolved)
        elif action == "remove":
            target_norm = os.path.normcase(resolve_real(raw_path)) if raw_path else ""
            filtered = [
                r
                for r in roots
                if r != raw_path and os.path.normcase(resolve_real(r)) != target_norm
            ]
            if not filtered or len(filtered) == len(roots):
                return PlainTextResponse(
                    t("web.workspace_bad", lang, detail=raw_path or "<empty>"),
                    status_code=400,
                    headers=_headers(),
                )
            roots = filtered
        else:
            return PlainTextResponse(
                t("web.not_found", lang), status_code=400, headers=_headers()
            )
        ctx.reload_workspace(roots)
        cfg.workspace = list(ctx.config.workspace)
        save_config(ctx.config)
        return _redirect("/web")

    async def emergency(request: Request):
        gate = require_owner(request)
        if gate is not None:
            return gate
        form = await request.form()
        bad = check_csrf(request, form, csrf_secret)
        if bad is not None:
            return bad
        action = str(form.get("action") or "")
        if action == "stop":
            if str(form.get("confirm_emergency") or "") != "1":
                csrf = str(form.get("csrf_token") or "")
                return HTMLResponse(
                    render_emergency_confirm(csrf, lang),
                    headers=_headers(),
                )
            active = True
        elif action == "resume":
            active = False
        else:
            return PlainTextResponse(
                t("web.not_found", lang), status_code=400, headers=_headers()
            )
        ctx.config.emergency_readonly = active
        cfg.emergency_readonly = active
        save_config(ctx.config)
        ctx.audit.add(
            "owner",
            "emergency_readonly",
            {"active": active},
            True,
            "enabled" if active else "resumed",
        )
        notify_message(
            "gwb: Emergency stop" if active else "gwb: Resumed",
            (
                "Emergency read-only stop enabled."
                if active
                else "Emergency read-only stop disabled."
            ),
            ctx.web_base,
            audit=ctx.audit,
        )
        return _redirect("/web")

    async def session_update(request: Request):
        gate = require_owner(request)
        if gate is not None:
            return gate
        form = await request.form()
        bad = check_csrf(request, form, csrf_secret)
        if bad is not None:
            return bad
        sid = str(form.get("session_id") or "")
        mode = str(form.get("confinement") or "")
        bound_raw = str(form.get("bound_root") or "").strip()
        if not sid or mode not in CONFINEMENT_MODES or not ctx.sessions.has(sid):
            return PlainTextResponse(
                t("web.not_found", lang), status_code=400, headers=_headers()
            )
        resolved_bound: str | None = None
        if bound_raw:
            try:
                resolved_bound = ctx.guard.resolve_read(bound_raw)
            except PathError as exc:
                return PlainTextResponse(str(exc), status_code=400, headers=_headers())
        session = ctx.sessions.get(sid)
        session.confinement = mode
        if resolved_bound is not None:
            session.bound_root = resolved_bound
        if session.bound_root:
            ws = ctx.guard.workspace_for(session.bound_root)
            if ws is not None:
                ctx.sessions.set_workspace_fence(ws, mode)
        ctx.audit.add(
            "owner",
            "session_confinement",
            {"session_id": sid, "confinement": mode, "bound_root": session.bound_root},
            True,
            f"{sid}:{mode}",
        )
        return _redirect("/web")

    async def logout(request: Request):
        gate = require_owner(request)
        if gate is not None:
            return gate
        form = await request.form()
        bad = check_csrf(request, form, csrf_secret)
        if bad is not None:
            return bad
        response = _redirect("/web/login")
        _set_cookie(response, OWNER_COOKIE, "", 0, delete=True)
        _set_cookie(response, CSRF_COOKIE, "", 0, delete=True)
        return response

    async def health(request: Request):
        # Tunnel self-check: no auth, no configuration, nothing but ok.
        return JSONResponse({"ok": True}, headers=_headers())

    async def audit_view(request: Request):
        gate = require_owner(request)
        if gate is not None:
            return gate
        dates = ctx.audit.available_dates()
        date_q = str(request.query_params.get("date") or "").strip()
        if not date_q:
            date_q = dates[0] if dates else time.strftime("%Y-%m-%d", time.localtime())
        from_q = str(request.query_params.get("from") or "").strip()
        to_q = str(request.query_params.get("to") or "").strip()
        start_ts = _parse_day_hm(date_q, from_q) if from_q else None
        end_ts = _parse_day_hm(date_q, to_q, end_of_minute=True) if to_q else None
        entries = ctx.audit.query_disk(
            date_str=date_q, start_ts=start_ts, end_ts=end_ts, limit=300
        )
        return HTMLResponse(
            render_audit_page(
                entries,
                dates,
                date_q,
                from_q,
                to_q,
                lang,
                persist_error=ctx.audit.persist_error,
            ),
            headers=_headers(),
        )

    async def claim_release(request: Request):
        gate = require_owner(request)
        if gate is not None:
            return gate
        form = await request.form()
        bad = check_csrf(request, form, csrf_secret)
        if bad is not None:
            return bad
        ws = str(form.get("workspace") or "")
        path = str(form.get("path") or "")
        if not ws or not path or not ctx.sessions.workspace_claims.release(ws, path):
            return _not_found()
        ctx.audit.add(
            "owner",
            "claim_release",
            {"workspace": ws, "path": path},
            True,
            "released",
            event="claim_release",
            workspace=ws,
        )
        return _redirect("/web")

    async def recovery_view(request: Request):
        gate = require_owner(request)
        if gate is not None:
            return gate
        return HTMLResponse(render_recovery_page(lang), headers=_headers())

    return [
        Route("/web", home, methods=["GET"]),
        Route("/web/audit", audit_view, methods=["GET"]),
        Route("/web/recovery", recovery_view, methods=["GET"]),
        Route("/web/claims/release", claim_release, methods=["POST"]),
        Route("/web/login", login_get, methods=["GET"]),
        Route("/web/login", login_post, methods=["POST"]),
        Route("/web/approve", approve, methods=["POST"]),
        Route("/web/deny", deny, methods=["POST"]),
        Route("/web/kill", kill, methods=["POST"]),
        Route("/web/permission", permission, methods=["POST"]),
        Route("/web/emergency", emergency, methods=["POST"]),
        Route("/web/session", session_update, methods=["POST"]),
        Route("/web/history/restore", history_restore, methods=["POST"]),
        Route("/web/workspace", workspace, methods=["POST"]),
        Route("/web/logout", logout, methods=["POST"]),
        Route("/web/health", health, methods=["GET"]),
    ]
