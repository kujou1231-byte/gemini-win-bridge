"""Application context: the one object that wires the runtime together.

Every transport (HTTP, stdio, a Code Mode subprocess callback) builds its
tool calls on the same :class:`AppContext`, so configuration, the path
guard, sessions, auditing and approvals behave identically no matter
which entrance a call came through.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from gwb.config import Config, config_dir, parse_config
from gwb.constants import AUDIT_MAX, SESSION_IDLE_S
from gwb.files.access import PathGuard, sensitive_paths
from gwb.runtime.audit import AuditLog
from gwb.runtime.session import Session, SessionStore, current_session_id
from gwb.security.approvals import Approvals


@dataclass
class AppContext:
    """Everything a tool handler needs, shared by the whole server."""

    config: Config
    guard: PathGuard
    sessions: SessionStore
    audit: AuditLog
    approvals: Approvals
    lang: str
    #: Whether ``Confirm=true`` may be honored for dangerous commands;
    #: stdio mode has no approval page, so it sets this to False.
    dangerous_ok: bool = True
    #: Approval page URL shown to the model (``tool.dangerous``).
    web_base: str = "http://127.0.0.1:7676/web"
    #: Public MCP address in remote mode; None while purely local.
    public_url: str | None = None
    #: ExecutionManager, injected in Task 22; None until then.
    executions: object | None = None
    #: The port the HTTP server actually bound to (W-10: serve may move
    #: off the configured one); ``server_info`` prefers it over the
    #: configured port, and None means "not serving / not picked yet".
    port: int | None = None
    #: Epoch timestamp when ``turbo`` permissionMode expires (B-05).
    turbo_expires_at: float | None = None
    #: Set True when ``turbo`` auto-reverts to ``default`` on expiry.
    turbo_expired_notice: bool = False

    def session(self) -> Session:
        """The session bound to the current context, created on demand.

        Uses the session id from the session contextvar, so a handler
        simply calls ``ctx.session()`` and lands in the session the
        dispatcher bound for this call (``"stateless"`` by default).
        """
        return self.sessions.get(current_session_id())

    def reload_workspace(self, roots: list[str]) -> list[str]:
        """Validate *roots*, update ``self.config.workspace``, and rebuild ``self.guard``."""
        validated = parse_config({**self.config.to_json(), "workspace": list(roots)})
        self.config.workspace = list(validated.workspace)
        self.guard = PathGuard(
            self.config.workspace,
            sensitive_paths(config_dir()),
            lang=self.lang,
            unrestricted=self.config.unrestricted_paths,
            default_base=_default_base_for(self.config.workspace),
        )
        return list(self.config.workspace)


def _default_base_for(roots: list[str]) -> str:
    """First existing non-drive-root workspace, or the user's home directory."""
    for root in roots:
        norm = os.path.normpath(root)
        if os.path.dirname(norm) != norm and os.path.isdir(norm):
            return root
    return str(Path.home())


def make_context(
    cfg: Config, *, dangerous_ok: bool = True, public_url: str | None = None
) -> AppContext:
    """Build the AppContext for *cfg* — the one factory every transport uses.

    ``serve`` and ``stdio`` (and the tests) all come through here, so the
    guard, sessions, audit and approvals are wired identically no matter
    which entrance a call arrives through.  ``executions`` stays None:
    :func:`gwb.server.app.build_server` attaches the ExecutionManager
    (Task 22), because it needs the dispatcher first.  ``public_url``
    stays None until a tunnel fills it in (Task 27).
    """
    return AppContext(
        config=cfg,
        guard=PathGuard(
            cfg.workspace,
            sensitive_paths(config_dir()),
            lang=cfg.language,
            unrestricted=cfg.unrestricted_paths,
            default_base=_default_base_for(cfg.workspace),
        ),
        sessions=SessionStore(
            SESSION_IDLE_S,
            claim_lease_s=cfg.claim_lease_s,
            fences_path=config_dir() / "workspace-fences.json",
        ),
        audit=AuditLog(
            AUDIT_MAX,
            audit_dir=config_dir() / "audit",
            retention_days=cfg.audit_retention_days,
        ),
        approvals=Approvals(),
        lang=cfg.language,
        dangerous_ok=dangerous_ok,
        web_base=f"http://127.0.0.1:{cfg.listen_port}/web",
        public_url=public_url,
    )

