"""OAuth 2.1 authorization server tests (Task 26, design §5.8/§5.9).

Every scenario drives the full app the way uvicorn would: one
``httpx2.ASGITransport`` client inside the test's own event loop while
``app.router.lifespan_context(app)`` stays open — the same harness
``tests/test_http_app.py`` established, because the SDK's session
manager and streamable client own task-bound anyio cancel scopes that
a ``TestClient`` portal would strand on another loop.  (The scenario
table's substance — issuer, Host header, lifespan mounted, endpoints
and outcomes — is unchanged.)

The one SDK-client full flow (W-08) at the bottom runs Gemini's own
``OAuthClientProvider`` against the in-process server: discovery,
dynamic registration, PKCE authorization, consent via the owner
password, token exchange, and ``initialize``/``list_tools`` on the
now-protected ``/mcp``.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import secrets
import time
from contextlib import asynccontextmanager
from urllib.parse import parse_qs, urlparse

import httpx2
import pytest
from mcp.client.auth import AuthorizationCodeResult, OAuthClientProvider
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.server.auth.provider import (
    AuthorizationParams,
    AuthorizeError,
    OAuthClientInformationFull,
    RegistrationError,
    TokenError,
)
from mcp.shared.auth import OAuthClientMetadata
from pydantic import AnyUrl

from gwb.auth.owner import hash_token
from gwb.auth.provider import ACCESS_TTL, PENDING_TTL, SCOPE, BridgeProvider
from gwb.config import Config
from gwb.context import make_context
from gwb.server.http_app import build_http_app
from gwb.web.oauth_pages import oauth_routes
from gwb.web.throttle import LoginThrottle

#: The tunnel-shaped identity of the test server (config: tailscale).
ISSUER = "https://box.tail1234.ts.net"
HOST = "box.tail1234.ts.net"
#: The owner password every consent form below types.
_PASSWORD = "s3cret"
_OWNER_HASH = hash_token(_PASSWORD)
#: Requests carry the tunnel hostname, exactly as through a funnel.
_HEADERS = {"Host": HOST}
#: The redirect target every registered client uses.
_CALLBACK = "https://client.example/cb"
#: What a streamable client must accept to talk to /mcp.
_MCP_HEADERS = {
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
}


def _verifier() -> str:
    """A PKCE code verifier (43+ chars, url-safe)."""
    return secrets.token_urlsafe(48)


def _challenge_of(verifier: str) -> str:
    """The S256 challenge of *verifier*."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


@asynccontextmanager
async def _remote(ws, tmp_path, monkeypatch, *, owner_hash=_OWNER_HASH):
    """The remote-mode app mounted live, plus its provider and client.

    ``connect="tailscale"``, issuer and hostname shaped like a funnel,
    clients persisted in the config dir, consent throttled per
    address — the same wiring ``cli.cmd_serve`` builds for a public
    URL, minus the process.
    """
    monkeypatch.setenv("GWB_CONFIG_DIR", str(tmp_path / "cfg"))
    cfg = Config(connect="tailscale", workspace=[str(ws)], language="en")
    ctx = make_context(cfg)
    provider = BridgeProvider(tmp_path / "cfg" / "clients.json")
    provider.set_issuer(ISSUER)
    app = build_http_app(
        ctx,
        cfg,
        issuer_url=ISSUER,
        provider=provider,
        hostnames=[HOST],
        extra_routes=oauth_routes(
            provider, cfg, owner_hash=owner_hash, throttle=LoginThrottle()
        ),
    )
    async with app.router.lifespan_context(app):
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app),
            base_url=ISSUER,
            headers=dict(_HEADERS),
        ) as hc:
            yield provider, hc


async def _register(hc) -> dict:
    """Register the standard confidential client; return its record."""
    res = await hc.post(
        "/register",
        json={
            "redirect_uris": [_CALLBACK],
            "client_name": "t",
            "token_endpoint_auth_method": "client_secret_post",
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
        },
    )
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["client_id"]
    assert body["client_secret"]
    return body


def _auth_params(
    client_id,
    *,
    challenge=None,
    state="s1",
    scope=None,
    resource=f"{ISSUER}/mcp",
    redirect_uri=_CALLBACK,
) -> dict:
    """The /authorize query for *client_id* with the usual shape."""
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "code_challenge_method": "S256",
    }
    if challenge is not None:
        params["code_challenge"] = challenge
    if state is not None:
        params["state"] = state
    if scope is not None:
        params["scope"] = scope
    if resource is not None:
        params["resource"] = resource
    return params


async def _park(hc, client_id, **kw) -> str:
    """Run /authorize and return the parked consent request's id."""
    res = await hc.get("/authorize", params=_auth_params(client_id, **kw))
    assert res.status_code == 302, res.text
    location = res.headers["location"]
    assert location.startswith(f"{ISSUER}/web/authorize?req=")
    return parse_qs(urlparse(location).query)["req"][0]


async def _grant(hc, client_id, verifier: str, *, state="s1") -> str:
    """authorize → consent page → password → the code out of the 303."""
    challenge = _challenge_of(verifier)
    res = await hc.get(
        "/authorize", params=_auth_params(client_id, challenge=challenge, state=state)
    )
    assert res.status_code == 302
    page = await hc.get(res.headers["location"])
    assert page.status_code == 200
    req_id = parse_qs(urlparse(res.headers["location"]).query)["req"][0]
    decision = await hc.post(
        "/web/authorize", data={"req": req_id, "password": _PASSWORD}
    )
    assert decision.status_code == 303, decision.text
    return parse_qs(urlparse(decision.headers["location"]).query)["code"][0]


async def _exchange(hc, client, code, verifier) -> dict:
    """POST /token grant_type=authorization_code."""
    res = await hc.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": _CALLBACK,
            "client_id": client["client_id"],
            "client_secret": client["client_secret"],
            "code_verifier": verifier,
        },
    )
    return res


async def _initialize(hc, token: str | None):
    """POST /mcp with an initialize request (bearer optional)."""
    headers = dict(_MCP_HEADERS)
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    return await hc.post(
        "/mcp",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "t", "version": "0"},
            },
        },
    )


# --- /mcp protection --------------------------------------------------------------


async def test_mcp_without_token_is_401_with_resource_metadata(ws, tmp_path, monkeypatch):
    async with _remote(ws, tmp_path, monkeypatch) as (provider, hc):
        res = await _initialize(hc, None)
        assert res.status_code == 401
        assert (
            'resource_metadata="https://box.tail1234.ts.net'
            '/.well-known/oauth-protected-resource/mcp"'
            in res.headers["www-authenticate"]
        )


async def test_forged_bearer_is_401(ws, tmp_path, monkeypatch):
    async with _remote(ws, tmp_path, monkeypatch) as (provider, hc):
        res = await _initialize(hc, "gwb_" + secrets.token_urlsafe(32))
        assert res.status_code == 401


# --- metadata documents ------------------------------------------------------------


async def test_protected_resource_metadata(ws, tmp_path, monkeypatch):
    async with _remote(ws, tmp_path, monkeypatch) as (provider, hc):
        res = await hc.get("/.well-known/oauth-protected-resource/mcp")
        assert res.status_code == 200
        body = res.json()
        assert str(body["authorization_servers"][0]) == ISSUER
        assert body["scopes_supported"] == [SCOPE]


async def test_authorization_server_metadata(ws, tmp_path, monkeypatch):
    async with _remote(ws, tmp_path, monkeypatch) as (provider, hc):
        res = await hc.get("/.well-known/oauth-authorization-server")
        assert res.status_code == 200
        body = res.json()
        for key in ("registration_endpoint", "authorization_endpoint", "token_endpoint"):
            assert str(body[key]).startswith(ISSUER), (key, body[key])
        assert "S256" in body["code_challenge_methods_supported"]
        assert "authorization_code" in body["grant_types_supported"]
        assert "refresh_token" in body["grant_types_supported"]


# --- dynamic client registration ----------------------------------------------------


async def test_register_persists_and_reloads(ws, tmp_path, monkeypatch):
    async with _remote(ws, tmp_path, monkeypatch) as (provider, hc):
        client = await _register(hc)
        path = tmp_path / "cfg" / "clients.json"
        assert path.is_file()
        saved = json.loads(path.read_text(encoding="utf-8"))
        assert saved["clients"][0]["client_id"] == client["client_id"]
        # A fresh provider over the same file knows the client again.
        reloaded = BridgeProvider(path)
        assert await reloaded.get_client(client["client_id"]) is not None
        assert reloaded.clients_path == path


async def test_tokens_persist_dpapi_across_provider_reload(ws, tmp_path, monkeypatch):
    async with _remote(ws, tmp_path, monkeypatch) as (provider, hc):
        client = await _register(hc)
        pair = provider._issue_pair(client["client_id"], [SCOPE], None)
        tokens_file = tmp_path / "cfg" / "tokens.dat"
        assert tokens_file.is_file()
        raw = tokens_file.read_bytes()
        assert pair.access_token.encode("utf-8") not in raw

        reloaded = BridgeProvider(tmp_path / "cfg" / "clients.json")
        loaded_access = await reloaded.load_access_token(pair.access_token)
        assert loaded_access is not None
        assert loaded_access.client_id == client["client_id"]
        c_obj = await reloaded.get_client(client["client_id"])
        assert await reloaded.load_refresh_token(c_obj, pair.refresh_token) is not None

        # Revoking removes from disk too.
        await reloaded.revoke_token(loaded_access)
        reloaded2 = BridgeProvider(tmp_path / "cfg" / "clients.json")
        assert await reloaded2.load_access_token(pair.access_token) is None


async def test_register_rejects_missing_redirect_uris(ws, tmp_path, monkeypatch):
    """No redirect_uris: the provider's own rule answers (§5.8).

    The SDK's registration handler hands a null redirect_uris through
    to the provider (its request model treats the absent key as a
    metadata error before that); the mandated outcome is the
    RFC 7591 invalid_redirect_uri.
    """
    async with _remote(ws, tmp_path, monkeypatch) as (provider, hc):
        res = await hc.post(
            "/register",
            json={
                "redirect_uris": None,
                "client_name": "t",
                "token_endpoint_auth_method": "client_secret_post",
                "grant_types": ["authorization_code"],
                "response_types": ["code"],
            },
        )
        assert res.status_code == 400
        assert res.json()["error"] == "invalid_redirect_uri"


async def test_register_rejects_foreign_scope(ws, tmp_path, monkeypatch):
    async with _remote(ws, tmp_path, monkeypatch) as (provider, hc):
        res = await hc.post(
            "/register",
            json={
                "redirect_uris": [_CALLBACK],
                "scope": "admin",
                "client_name": "t",
                "token_endpoint_auth_method": "client_secret_post",
                "grant_types": ["authorization_code"],
                "response_types": ["code"],
            },
        )
        assert res.status_code == 400
        assert res.json()["error"] == "invalid_client_metadata"


# --- /authorize → consent ------------------------------------------------------------


async def test_authorize_redirects_to_the_consent_page(ws, tmp_path, monkeypatch):
    async with _remote(ws, tmp_path, monkeypatch) as (provider, hc):
        client = await _register(hc)
        verifier = _verifier()
        res = await hc.get(
            "/authorize",
            params=_auth_params(client["client_id"], challenge=_challenge_of(verifier)),
        )
        assert res.status_code == 302
        assert res.headers["location"].startswith(f"{ISSUER}/web/authorize?req=")
        page = await hc.get(res.headers["location"])
        assert page.status_code == 200
        assert "client.example" in page.text
        assert ">t<" in page.text  # the registered client name


async def test_authorize_without_pkce_is_rejected(ws, tmp_path, monkeypatch):
    async with _remote(ws, tmp_path, monkeypatch) as (provider, hc):
        client = await _register(hc)
        res = await hc.get("/authorize", params=_auth_params(client["client_id"]))
        assert res.status_code == 302
        location = res.headers["location"]
        assert location.startswith(_CALLBACK)
        assert "error=invalid_request" in location


async def test_authorize_with_unregistered_redirect_uri_is_rejected(
    ws, tmp_path, monkeypatch
):
    async with _remote(ws, tmp_path, monkeypatch) as (provider, hc):
        client = await _register(hc)
        res = await hc.get(
            "/authorize",
            params=_auth_params(
                client["client_id"],
                challenge=_challenge_of(_verifier()),
                redirect_uri="https://evil.example/cb",
            ),
        )
        assert res.status_code == 400
        assert res.json()["error"] == "invalid_request"


async def test_authorize_with_foreign_scope_is_rejected(ws, tmp_path, monkeypatch):
    async with _remote(ws, tmp_path, monkeypatch) as (provider, hc):
        client = await _register(hc)
        res = await hc.get(
            "/authorize",
            params=_auth_params(
                client["client_id"],
                challenge=_challenge_of(_verifier()),
                scope="admin",
            ),
        )
        assert res.status_code == 302
        location = res.headers["location"]
        assert location.startswith(_CALLBACK)
        assert "error=invalid_scope" in location


# --- the owner's decision ------------------------------------------------------------


async def test_consent_wrong_then_correct_password(ws, tmp_path, monkeypatch):
    async with _remote(ws, tmp_path, monkeypatch) as (provider, hc):
        client = await _register(hc)
        verifier = _verifier()
        challenge = _challenge_of(verifier)
        res = await hc.get(
            "/authorize", params=_auth_params(client["client_id"], challenge=challenge)
        )
        req_id = parse_qs(urlparse(res.headers["location"]).query)["req"][0]
        # Wrong password: 401, and the request survives for a retry.
        bad = await hc.post(
            "/web/authorize", data={"req": req_id, "password": "wrong"}
        )
        assert bad.status_code == 401
        good = await hc.post(
            "/web/authorize", data={"req": req_id, "password": _PASSWORD}
        )
        assert good.status_code == 303
        location = good.headers["location"]
        assert location.startswith(f"{_CALLBACK}?code=")
        assert location.endswith("&state=s1")


async def test_consent_wrong_password_does_not_consume_the_request(
    ws, tmp_path, monkeypatch
):
    async with _remote(ws, tmp_path, monkeypatch) as (provider, hc):
        client = await _register(hc)
        req_id = await _park(hc, client["client_id"], challenge=_challenge_of(_verifier()))
        for _ in range(5):
            res = await hc.post(
                "/web/authorize", data={"req": req_id, "password": "wrong"}
            )
            assert res.status_code == 401
        # The request is still parked — only a decision (or its expiry)
        # consumes it, never a failed attempt.
        assert provider.get_pending(req_id) is not None


async def test_consent_deny_redirects_access_denied(ws, tmp_path, monkeypatch):
    async with _remote(ws, tmp_path, monkeypatch) as (provider, hc):
        client = await _register(hc)
        req_id = await _park(hc, client["client_id"], challenge=_challenge_of(_verifier()))
        res = await hc.post(
            "/web/authorize", data={"req": req_id, "action": "deny"}
        )
        assert res.status_code == 303
        location = res.headers["location"]
        assert location.startswith(_CALLBACK)
        assert "error=access_denied" in location
        assert "state=s1" in location
        assert provider.get_pending(req_id) is None


async def test_consent_without_owner_password_is_403(ws, tmp_path, monkeypatch):
    async with _remote(ws, tmp_path, monkeypatch, owner_hash=None) as (provider, hc):
        client = await _register(hc)
        req_id = await _park(hc, client["client_id"], challenge=_challenge_of(_verifier()))
        res = await hc.post(
            "/web/authorize", data={"req": req_id, "password": _PASSWORD}
        )
        assert res.status_code == 403


async def test_consent_throttles_after_five_failures(ws, tmp_path, monkeypatch):
    async with _remote(ws, tmp_path, monkeypatch) as (provider, hc):
        client = await _register(hc)
        req_id = await _park(hc, client["client_id"], challenge=_challenge_of(_verifier()))
        for _ in range(5):
            res = await hc.post(
                "/web/authorize", data={"req": req_id, "password": "wrong"}
            )
            assert res.status_code == 401
        locked = await hc.post(
            "/web/authorize", data={"req": req_id, "password": _PASSWORD}
        )
        assert locked.status_code == 429


async def test_expired_authorization_request_is_404(ws, tmp_path, monkeypatch):
    async with _remote(ws, tmp_path, monkeypatch) as (provider, hc):
        client = await _register(hc)
        req_id = await _park(hc, client["client_id"], challenge=_challenge_of(_verifier()))
        pending = provider.get_pending(req_id)
        pending.created = time.time() - PENDING_TTL - 5  # past the wall
        # The GET that peeks at it evicts and answers 404...
        res = await hc.get("/web/authorize", params={"req": req_id})
        assert res.status_code == 404
        # ...and the entry is really gone, not merely hidden.
        assert req_id not in provider._pending


async def test_expired_authorization_request_cannot_be_allowed(
    ws, tmp_path, monkeypatch
):
    """The review's scenario: a pending 10,000 s past its TTL still
    answered POST allow with a working code.

    Now the 404 comes before the password is read and before the
    throttle is consulted: no code is issued, the eviction itself
    consumes the pending, and an expired request spends none of the
    owner's throttle budget (a wrong password on one is a 404, not a
    401 re-render that counts as a failure).
    """
    async with _remote(ws, tmp_path, monkeypatch) as (provider, hc):
        client = await _register(hc)
        # Correct password, expired request: 404, and nothing issued.
        stale = await _park(
            hc, client["client_id"], challenge=_challenge_of(_verifier())
        )
        provider._pending[stale].created = time.time() - 10_000
        allowed = await hc.post(
            "/web/authorize", data={"req": stale, "password": _PASSWORD}
        )
        assert allowed.status_code == 404
        assert "Start again from the client" in allowed.text
        assert provider._pending == {}  # evicted, not parked
        assert provider._codes == {}  # no code was minted
        # Wrong password, expired request: 404 (the password is never
        # read), and it must not count as a throttle failure — four
        # real failures leave the owner one correct attempt away from
        # a code, where a consumed budget would have locked her out.
        stale2 = await _park(
            hc, client["client_id"], challenge=_challenge_of(_verifier())
        )
        provider._pending[stale2].created = time.time() - 10_000
        wrong = await hc.post(
            "/web/authorize", data={"req": stale2, "password": "wrong"}
        )
        assert wrong.status_code == 404  # not the 401 re-render
        fresh = await _park(
            hc, client["client_id"], challenge=_challenge_of(_verifier())
        )
        for _ in range(4):
            res = await hc.post(
                "/web/authorize", data={"req": fresh, "password": "wrong"}
            )
            assert res.status_code == 401
        good = await hc.post(
            "/web/authorize", data={"req": fresh, "password": _PASSWORD}
        )
        assert good.status_code == 303
        assert good.headers["location"].startswith(f"{_CALLBACK}?code=")


async def test_unknown_authorization_request_is_404(ws, tmp_path, monkeypatch):
    async with _remote(ws, tmp_path, monkeypatch) as (provider, hc):
        res = await hc.get("/web/authorize", params={"req": "req_nope"})
        assert res.status_code == 404


# --- token exchange -----------------------------------------------------------------


async def test_token_exchange_with_pkce(ws, tmp_path, monkeypatch):
    async with _remote(ws, tmp_path, monkeypatch) as (provider, hc):
        client = await _register(hc)
        verifier = _verifier()
        code = await _grant(hc, client["client_id"], verifier)
        res = await _exchange(hc, client, code, verifier)
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["access_token"]
        assert body["refresh_token"]
        assert body["token_type"] == "Bearer"
        assert body["expires_in"] == ACCESS_TTL == 3600
        assert body["scope"] == SCOPE


async def test_authorization_code_is_one_shot(ws, tmp_path, monkeypatch):
    async with _remote(ws, tmp_path, monkeypatch) as (provider, hc):
        client = await _register(hc)
        verifier = _verifier()
        code = await _grant(hc, client["client_id"], verifier)
        first = await _exchange(hc, client, code, verifier)
        assert first.status_code == 200
        replay = await _exchange(hc, client, code, verifier)
        assert replay.status_code == 400
        assert replay.json()["error"] == "invalid_grant"


async def test_wrong_code_verifier_is_invalid_grant(ws, tmp_path, monkeypatch):
    async with _remote(ws, tmp_path, monkeypatch) as (provider, hc):
        client = await _register(hc)
        verifier = _verifier()
        code = await _grant(hc, client["client_id"], verifier)
        res = await _exchange(hc, client, code, _verifier())
        assert res.status_code == 400
        assert res.json()["error"] == "invalid_grant"


# --- refresh rotation and revocation ---------------------------------------------------


async def _tokens(hc, client) -> tuple[str, str]:
    """A full authorization_code grant: (access, refresh)."""
    verifier = _verifier()
    code = await _grant(hc, client["client_id"], verifier)
    res = await _exchange(hc, client, code, verifier)
    assert res.status_code == 200, res.text
    body = res.json()
    return body["access_token"], body["refresh_token"]


async def test_refresh_rotates_tokens(ws, tmp_path, monkeypatch):
    async with _remote(ws, tmp_path, monkeypatch) as (provider, hc):
        client = await _register(hc)
        access, refresh = await _tokens(hc, client)
        res = await hc.post(
            "/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh,
                "client_id": client["client_id"],
                "client_secret": client["client_secret"],
            },
        )
        assert res.status_code == 200, res.text
        new_access = res.json()["access_token"]
        new_refresh = res.json()["refresh_token"]
        assert new_access != access
        assert new_refresh != refresh
        # The old refresh is dead, the old access with it.
        old = await hc.post(
            "/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh,
                "client_id": client["client_id"],
                "client_secret": client["client_secret"],
            },
        )
        assert old.status_code == 400
        assert old.json()["error"] == "invalid_grant"
        # Old access: rejected.  New access: initialize answers.
        assert (await _initialize(hc, access)).status_code == 401
        ok = await _initialize(hc, new_access)
        assert ok.status_code == 200
        assert "serverInfo" in ok.text


async def test_revoke_refresh_kills_its_access_too(ws, tmp_path, monkeypatch):
    async with _remote(ws, tmp_path, monkeypatch) as (provider, hc):
        client = await _register(hc)
        access, refresh = await _tokens(hc, client)
        assert (await _initialize(hc, access)).status_code == 200
        res = await hc.post(
            "/revoke",
            data={
                "token": refresh,
                "client_id": client["client_id"],
                "client_secret": client["client_secret"],
            },
        )
        assert res.status_code == 200
        # The refresh no longer exchanges, and the access it had issued
        # is gone with it (this plan's chosen revocation semantics).
        retry = await hc.post(
            "/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh,
                "client_id": client["client_id"],
                "client_secret": client["client_secret"],
            },
        )
        assert retry.status_code == 400
        assert (await _initialize(hc, access)).status_code == 401


async def test_valid_bearer_initialize_reaches_the_server(ws, tmp_path, monkeypatch):
    async with _remote(ws, tmp_path, monkeypatch) as (provider, hc):
        client = await _register(hc)
        access, _ = await _tokens(hc, client)
        res = await _initialize(hc, access)
        assert res.status_code == 200
        assert "serverInfo" in res.text


# --- provider contract, directly -----------------------------------------------------


def _client_info(**overrides) -> OAuthClientInformationFull:
    """A registered-client record with the standard shape."""
    data = {
        "client_id": "c1",
        "client_name": "t",
        "redirect_uris": [_CALLBACK],
        "token_endpoint_auth_method": "client_secret_post",
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
    }
    data.update(overrides)
    return OAuthClientInformationFull.model_validate(data)


async def test_provider_register_requires_redirect_uris():
    provider = BridgeProvider()
    with pytest.raises(RegistrationError) as excinfo:
        await provider.register_client(_client_info(redirect_uris=None))
    assert excinfo.value.error == "invalid_redirect_uri"


async def test_provider_register_requires_its_scope():
    provider = BridgeProvider()
    with pytest.raises(RegistrationError) as excinfo:
        await provider.register_client(_client_info(scope="admin"))
    assert excinfo.value.error == "invalid_client_metadata"


async def test_provider_register_rejects_foreign_grant_types():
    provider = BridgeProvider()
    with pytest.raises(RegistrationError) as excinfo:
        await provider.register_client(
            _client_info(grant_types=["authorization_code", "password"])
        )
    assert excinfo.value.error == "invalid_client_metadata"


def _auth_params_model(**overrides) -> AuthorizationParams:
    data = {
        "state": "s1",
        "scopes": [SCOPE],
        "code_challenge": _challenge_of(_verifier()),
        "redirect_uri": AnyUrl(_CALLBACK),
        "redirect_uri_provided_explicitly": True,
        "resource": f"{ISSUER}/mcp",
    }
    data.update(overrides)
    return AuthorizationParams(**data)


async def test_provider_authorize_requires_pkce():
    provider = BridgeProvider()
    provider.set_issuer(ISSUER)
    client = _client_info()
    await provider.register_client(client)
    with pytest.raises(AuthorizeError) as excinfo:
        await provider.authorize(client, _auth_params_model(code_challenge=""))
    assert excinfo.value.error == "invalid_request"


async def test_provider_authorize_requires_registered_redirect():
    provider = BridgeProvider()
    provider.set_issuer(ISSUER)
    client = _client_info()
    await provider.register_client(client)
    with pytest.raises(AuthorizeError) as excinfo:
        await provider.authorize(
            client,
            _auth_params_model(redirect_uri=AnyUrl("https://evil.example/cb")),
        )
    assert excinfo.value.error == "invalid_request"


async def test_provider_authorize_parks_the_request():
    provider = BridgeProvider()
    provider.set_issuer(ISSUER)
    client = _client_info()
    await provider.register_client(client)
    url = await provider.authorize(client, _auth_params_model())
    assert url.startswith(f"{ISSUER}/web/authorize?req=")
    req_id = parse_qs(urlparse(url).query)["req"][0]
    assert provider.get_pending(req_id) is not None


async def test_provider_get_pending_evicts_expired_on_access():
    """A parked request past PENDING_TTL is removed, not merely hidden.

    Reads are the eviction point: every peek at an expired entry
    drops it, so pendings (which anyone can create — /authorize is
    unauthenticated) can never outlive their TTL in memory.
    """
    provider = BridgeProvider()
    provider.set_issuer(ISSUER)
    client = _client_info()
    await provider.register_client(client)
    req_id = parse_qs(
        urlparse(await provider.authorize(client, _auth_params_model())).query
    )["req"][0]
    created = provider.get_pending(req_id).created
    # Alive inside the TTL, with an explicit clock (and by the wall
    # clock when the caller passes none — the GET handler's form).
    assert provider.get_pending(req_id, now=created + PENDING_TTL) is not None
    assert provider.get_pending(req_id) is not None
    # A tick past it: gone from the answer and from the dict.
    assert provider.get_pending(req_id, now=created + PENDING_TTL + 1) is None
    assert req_id not in provider._pending
    # And once evicted it stays gone (not resurrected by a later peek).
    assert provider.get_pending(req_id) is None


async def test_provider_load_access_token_evicts_expired_on_read():
    """An expired access token is dropped when it is checked.

    load_access_token is called on every bearer presentation, so the
    expired records are reaped exactly as fast as they age out.
    """
    provider = BridgeProvider()
    provider.set_issuer(ISSUER)
    client = _client_info()
    await provider.register_client(client)
    parked = provider.get_pending(
        parse_qs(
            urlparse(await provider.authorize(client, _auth_params_model())).query
        )["req"][0]
    )
    issued = await provider.exchange_authorization_code(
        client, provider.issue_code(parked)
    )
    token = issued.access_token
    assert token in provider._access
    assert await provider.load_access_token(token) is not None
    # Age it past its lifetime: the read evicts and reports None.
    provider._access[token].expires_at = int(time.time()) - 1
    assert await provider.load_access_token(token) is None
    assert token not in provider._access


async def test_provider_refresh_cannot_widen_scopes():
    provider = BridgeProvider()
    provider.set_issuer(ISSUER)
    client = _client_info()
    await provider.register_client(client)
    parked = provider.get_pending(
        parse_qs(
            urlparse(await provider.authorize(client, _auth_params_model())).query
        )["req"][0]
    )
    code = provider.issue_code(parked)
    issued = await provider.exchange_authorization_code(client, code)
    loaded = await provider.load_refresh_token(client, issued.refresh_token)
    assert loaded == issued.refresh_token  # the original token string
    with pytest.raises(TokenError) as excinfo:
        await provider.exchange_refresh_token(
            client, loaded, [SCOPE, "admin"]
        )
    assert excinfo.value.error == "invalid_scope"


# --- corrupt clients.json degrades, never crashes ------------------------------------


@pytest.mark.parametrize(
    "content",
    [
        None,  # no file at all
        "not json {",
        '{"something": "else"}',
        '{"clients": "not-a-list"}',
        '{"clients": [42]}',
    ],
)
async def test_corrupt_clients_json_means_no_clients(tmp_path, content):
    """A damaged clients.json never takes the server down (§5.8)."""
    path = tmp_path / "clients.json"
    if content is not None:
        path.write_text(content, encoding="utf-8")
    provider = BridgeProvider(path)
    assert provider._clients == {}
    assert await provider.get_client("anyone") is None
    # A fresh registration still works and rewrites the file whole.
    await provider.register_client(_client_info())
    assert path.is_file()
    assert len(BridgeProvider(path)._clients) == 1


# --- the SDK client full flow (W-08) ---------------------------------------------------


class _InMemoryTokenStorage:
    """``mcp.client.auth.oauth2.TokenStorage``, in memory (plus clear)."""

    def __init__(self):
        self._tokens = None
        self._client_info = None

    async def get_tokens(self):
        return self._tokens

    async def set_tokens(self, tokens):
        self._tokens = tokens

    async def get_client_info(self):
        return self._client_info

    async def set_client_info(self, client_info):
        self._client_info = client_info

    async def clear(self):
        self._tokens = None
        self._client_info = None


async def test_sdk_client_full_flow(ws, tmp_path, monkeypatch):
    """W-08 automated: Gemini's own client discovers, registers,
    authorizes against the owner's password, exchanges, and talks to
    the protected /mcp.

    The server rides a real uvicorn listener on loopback rather than
    ``ASGITransport``: httpx2's ASGI transport awaits the whole ASGI
    call, so the client's long-lived GET /mcp SSE listener would pin
    the OAuth provider's context lock (it spans the auth-flow
    generator) and every later request — ``tools/list`` here — would
    deadlock on that lock.  A real socket hands headers back as they
    arrive, the flow generator completes, the lock is released, and
    the session carries on.  The loopback http issuer is exactly the
    form RFC 8414 and the SDK's own issuer validation carve out for
    local testing; everything the scenario cares about — discovery,
    dynamic registration, PKCE + consent, token exchange, and the
    twelve tools — is unchanged.
    """
    import socket
    import threading

    import uvicorn

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    monkeypatch.setenv("GWB_CONFIG_DIR", str(tmp_path / "cfg"))
    cfg = Config(connect="tailscale", workspace=[str(ws)], language="en")
    ctx = make_context(cfg)
    issuer = f"http://127.0.0.1:{port}"
    provider = BridgeProvider(tmp_path / "cfg" / "clients.json")
    provider.set_issuer(issuer)
    app = build_http_app(
        ctx,
        cfg,
        issuer_url=issuer,
        provider=provider,
        extra_routes=oauth_routes(provider, cfg, owner_hash=_OWNER_HASH),
    )
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", access_log=False)
    )
    thread = threading.Thread(target=server.run, name="gwb-test-oauth", daemon=True)
    thread.start()
    deadline = time.monotonic() + 15.0
    while not server.started:
        if not thread.is_alive() or time.monotonic() > deadline:
            server.should_exit = True
            pytest.fail("the in-test uvicorn listener never started")
        await asyncio.sleep(0.05)
    answer: dict = {}

    async def consent(authorization_url: str) -> None:
        """The owner's browser: open /authorize, land on the consent
        page, type the password, take the code out of the redirect."""
        async with httpx2.AsyncClient(follow_redirects=False) as browser:
            redirected = await browser.get(authorization_url)
            assert redirected.status_code == 302
            page = await browser.get(redirected.headers["location"])
            assert page.status_code == 200
            req_id = parse_qs(urlparse(redirected.headers["location"]).query)["req"][0]
            decision = await browser.post(
                f"{issuer}/web/authorize",
                data={"req": req_id, "password": _PASSWORD},
            )
            assert decision.status_code == 303, decision.text
            query = parse_qs(urlparse(decision.headers["location"]).query)
            answer["code"] = query["code"][0]
            answer["state"] = query["state"][0]

    async def callback() -> AuthorizationCodeResult:
        return AuthorizationCodeResult(code=answer["code"], state=answer["state"])

    try:
        storage = _InMemoryTokenStorage()
        sdk_client = httpx2.AsyncClient(
            auth=OAuthClientProvider(
                server_url=f"{issuer}/mcp",
                client_metadata=OAuthClientMetadata(
                    client_name="gemini-sdk-test",
                    redirect_uris=[AnyUrl(_CALLBACK)],
                    grant_types=["authorization_code", "refresh_token"],
                    response_types=["code"],
                    token_endpoint_auth_method="client_secret_post",
                    scope=SCOPE,
                ),
                storage=storage,
                redirect_handler=consent,
                callback_handler=callback,
            )
        )
        async with sdk_client:
            async with streamable_http_client(
                f"{issuer}/mcp", http_client=sdk_client
            ) as (read, write):
                async with ClientSession(read, write) as session:
                    initialized = await session.initialize()
                    assert initialized.server_info.name == "gemini-win-bridge"
                    tools = await session.list_tools()
                    assert len(tools.tools) == 35
        # The authorization issued exactly one access token, still live in
        # the provider's registry, and the SDK client kept the tokens.
        assert len(provider._access) == 1
        assert await storage.get_tokens() is not None
        assert await storage.get_client_info() is not None
    finally:
        server.should_exit = True
        thread.join(5.0)
    # ...and the client registration persisted for the next restart.
    assert (tmp_path / "cfg" / "clients.json").is_file()
