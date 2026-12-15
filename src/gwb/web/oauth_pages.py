"""The OAuth owner-consent page and its routes (Task 26, design §5.9).

The SDK's ``/authorize`` redirects here through the provider; this page
is where a human decides.  The decision's credential is the owner
password, typed into this form — there is no login cookie to ride and
no session state to hijack, so the page deliberately takes neither
(Task 25's console has both; this flow does not need them).  Wrong
passwords are throttled per client address exactly like console
logins, under the key ``oauth:<ip>`` so the two counters never mix.

The page itself is as plain as the console: one layout, no JavaScript,
no external resources, and the same security headers.
"""

from __future__ import annotations

import time
from urllib.parse import urlencode, urlparse

from starlette.requests import Request
from starlette.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from starlette.routing import Route

from gwb.auth.owner import verify_token
from gwb.auth.provider import PENDING_TTL, BridgeProvider
from gwb.config import Config
from gwb.i18n import t
from gwb.web.pages import SECURITY_HEADERS, escape, layout
from gwb.web.throttle import LoginThrottle


def render_consent(
    client_name: str,
    scope: str,
    redirect_host: str,
    req: str,
    lang: str,
    msg: str | None = None,
) -> str:
    """The consent page: what asks, what it wants, where it goes, password.

    *msg* renders as one error paragraph — a wrong password re-renders
    the same form instead of a bare 401 body, so the owner can retry
    in place.
    """
    parts = [
        f"<h1>{escape(t('web.oauth_title', lang))}</h1>",
        f"<h2>{escape(t('web.oauth_client', lang))}</h2>",
        f"<p>{escape(client_name)}</p>",
        f"<h2>{escape(t('web.oauth_scope', lang))}</h2>",
        f"<p>{escape(scope)}</p>",
        f"<h2>{escape(t('web.oauth_redirect', lang))}</h2>",
        f"<p>{escape(redirect_host)}</p>",
    ]
    if msg:
        parts.append(f'<p class="msg" data-i18n="web.login_bad">{escape(msg)}</p>')
    parts.append(
        '<form method="post" action="/web/authorize">\n'
        f'<input type="hidden" name="req" value="{escape(req)}">\n'
        f'<label for="password">{escape(t("web.login_password", lang))}</label>\n'
        '<input type="password" id="password" name="password" '
        'autocomplete="current-password">\n'
        f'<button type="submit">{escape(t("web.oauth_allow", lang))}</button>\n'
        f'<button type="submit" name="action" value="deny">'
        f"{escape(t('web.oauth_deny', lang))}</button>\n"
        "</form>"
    )
    return layout(t("web.oauth_title", lang), "\n".join(parts), lang)


def _redirect_uri(redirect_uri: str, params: dict[str, str]) -> str:
    """*redirect_uri* with *params* appended (its own query preserved)."""
    sep = "&" if "?" in redirect_uri else "?"
    return f"{redirect_uri}{sep}{urlencode(params)}"


def oauth_routes(
    provider: BridgeProvider,
    cfg: Config,
    *,
    owner_hash: str | None,
    throttle: LoginThrottle | None = None,
    auth_dir: object = None,
) -> list[Route]:
    """The ``/web/authorize`` consent routes for *provider*/*cfg*.

    *owner_hash* is the PBKDF2 hash from auth.json (the caller reads
    it once, ``cli.cmd_serve``); ``None`` means no password is
    configured and allowing is impossible — every decision degrades
    to the ``web.no_password_yet`` notice, exactly like the console.
    *throttle* defaults to a fresh :class:`LoginThrottle`.
    """
    throttle = throttle if throttle is not None else LoginThrottle()
    lang = cfg.language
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

    def _text(message: str, status: int) -> PlainTextResponse:
        return PlainTextResponse(message, status_code=status, headers=_headers())

    def _not_found() -> PlainTextResponse:
        return _text(t("web.oauth_expired", lang), 404)

    def _client_key(request: Request) -> str:
        host = request.client.host if request.client else "unknown"
        return f"oauth:{host}"

    async def authorize_get(request: Request):
        pending = provider.get_pending(request.query_params.get("req") or "")
        if pending is None:
            # Unknown *or* expired — get_pending() evicts the expired
            # ones itself, so this one answer covers both.
            return _not_found()
        client = await provider.get_client(pending.client_id)
        if client is None:
            # The registration vanished (a restart since /authorize):
            # there is nobody to hand a code to.
            return _not_found()
        client_name = client.client_name or client.client_id
        return HTMLResponse(
            render_consent(
                client_name,
                " ".join(pending.scopes),
                urlparse(pending.redirect_uri).hostname or "",
                pending.id,
                lang,
            ),
            headers=_headers(),
        )

    async def authorize_post(request: Request):
        form = await request.form()
        # Peek first: a wrong password must not consume the request —
        # the owner can retry the very same consent form.  get_pending()
        # evicts anything past its TTL on the way out, so an expired
        # request is already gone here — before a password is read, a
        # throttle budget spent, or a code issued from it.
        pending = provider.get_pending(str(form.get("req") or ""))
        if pending is None:
            return _not_found()
        if time.time() - pending.created > PENDING_TTL:
            # Defense in depth for the one path that issues codes: even
            # if the entry slipped past eviction a tick ago, its
            # lifetime is the wall, not a suggestion.
            return _not_found()
        if form.get("action") == "deny":
            # Deny takes no password: rejecting is always available.
            provider.pop_pending(pending.id)
            params = {"error": "access_denied"}
            if pending.state is not None:
                params["state"] = pending.state
            return RedirectResponse(
                _redirect_uri(pending.redirect_uri, params),
                status_code=303,
                headers=_headers(),
            )
        cur_hash = _current_owner_hash()
        if cur_hash is None:
            return _text(t("web.no_password_yet", lang), 403)
        key = _client_key(request)
        remaining = throttle.is_locked(key)
        if remaining:
            return _text(
                f"{t('web.login_throttled', lang)}\n{t('web.remaining', lang, n=remaining)}",
                429,
            )
        password = form.get("password")
        if not isinstance(password, str) or not verify_token(password, cur_hash):
            throttle.record_failure(key, time.time())
            client = await provider.get_client(pending.client_id)
            if client is None:
                return _not_found()
            return HTMLResponse(
                render_consent(
                    client.client_name or client.client_id,
                    " ".join(pending.scopes),
                    urlparse(pending.redirect_uri).hostname or "",
                    pending.id,
                    lang,
                    msg=t("web.login_bad", lang),
                ),
                status_code=401,
                headers=_headers(),
            )
        throttle.reset(key)
        code = provider.issue_code(pending)
        params = {"code": code.code}
        if pending.state is not None:
            params["state"] = pending.state
        return RedirectResponse(
            _redirect_uri(pending.redirect_uri, params),
            status_code=303,
            headers=_headers(),
        )

    return [
        Route("/web/authorize", authorize_get, methods=["GET"]),
        Route("/web/authorize", authorize_post, methods=["POST"]),
    ]
