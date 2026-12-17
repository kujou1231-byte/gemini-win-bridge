"""Tests for DPAPI token persistence, versioning, and invalidation (B-03)."""

from __future__ import annotations

import json
import sys
import time

import pytest
from mcp.server.auth.provider import AccessToken
from mcp.shared.auth import OAuthClientInformationFull

from gwb import cli
from gwb.auth.dpapi import protect
from gwb.auth.provider import BridgeProvider, TOKENS_FORMAT_VERSION
from gwb.doctor import run_doctor


pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="DPAPI is Windows-only")


def _register(provider: BridgeProvider, cid: str = "client-1") -> OAuthClientInformationFull:
    info = OAuthClientInformationFull(
        client_id=cid,
        redirect_uris=["https://example.com/cb"],
        grant_types=["authorization_code", "refresh_token"],
        scope="gemini-win-bridge",
    )
    provider._clients[cid] = info
    provider.save_clients()
    return info


@pytest.mark.asyncio
async def test_tokens_roundtrip_and_version_field(tmp_path):
    clients_path = tmp_path / "clients.json"
    p1 = BridgeProvider(clients_path)
    _register(p1)
    pair = p1._issue_pair("client-1", ["gemini-win-bridge"], "https://example.com/mcp")
    assert p1.tokens_path is not None and p1.tokens_path.is_file()

    # Reload in a fresh provider instance (simulating server restart).
    p2 = BridgeProvider(clients_path)
    loaded_access = await p2.load_access_token(pair.access_token)
    assert loaded_access is not None
    assert loaded_access.client_id == "client-1"
    assert pair.refresh_token in p2._refresh


@pytest.mark.asyncio
async def test_expired_tokens_are_not_loaded(tmp_path):
    clients_path = tmp_path / "clients.json"
    p1 = BridgeProvider(clients_path)
    p1._access["expired-tok"] = AccessToken(
        token="expired-tok",
        client_id="client-1",
        scopes=["gemini-win-bridge"],
        expires_at=int(time.time()) - 10,
    )
    p1._refresh["expired-ref"] = ("client-1", ["gemini-win-bridge"], time.time() - 10)
    p1.save_tokens()

    p2 = BridgeProvider(clients_path)
    assert await p2.load_access_token("expired-tok") is None
    assert "expired-ref" not in p2._refresh


def test_corrupt_tokens_file_does_not_crash(tmp_path):
    clients_path = tmp_path / "clients.json"
    tokens_path = tmp_path / "tokens.dat"
    tokens_path.write_bytes(b"not-valid-dpapi-ciphertext")

    p = BridgeProvider(clients_path)
    assert p._access == {}
    assert p._refresh == {}


def test_unsupported_future_version_clears_tokens(tmp_path):
    clients_path = tmp_path / "clients.json"
    tokens_path = tmp_path / "tokens.dat"
    payload = json.dumps(
        {
            "v": TOKENS_FORMAT_VERSION + 1,
            "access": [
                {
                    "token": "future-tok",
                    "client_id": "c1",
                    "scopes": ["gemini-win-bridge"],
                    "expires_at": int(time.time()) + 3600,
                }
            ],
        }
    ).encode("utf-8")
    tokens_path.write_bytes(protect(payload))

    p = BridgeProvider(clients_path)
    assert p._access == {}
    assert p._refresh == {}


@pytest.mark.asyncio
async def test_password_rotation_invalidates_persisted_tokens(tmp_path, monkeypatch):
    monkeypatch.setenv("GWB_CONFIG_DIR", str(tmp_path))
    clients_path = tmp_path / "clients.json"
    p1 = BridgeProvider(clients_path)
    _register(p1)
    pair = p1._issue_pair("client-1", ["gemini-win-bridge"], None)
    assert (tmp_path / "tokens.dat").is_file()

    rc = cli.main(["password", "--set", "new-strong-password-123"])
    assert rc == 0
    assert not (tmp_path / "tokens.dat").exists()

    p2 = BridgeProvider(clients_path)
    assert await p2.load_access_token(pair.access_token) is None


@pytest.mark.asyncio
async def test_revoke_token_and_revoke_client_persist_invalidation(tmp_path):
    clients_path = tmp_path / "clients.json"
    p1 = BridgeProvider(clients_path)
    _register(p1, "c1")
    _register(p1, "c2")
    pair1 = p1._issue_pair("c1", ["gemini-win-bridge"], None)
    pair2 = p1._issue_pair("c2", ["gemini-win-bridge"], None)

    # Revoke single refresh token for c1.
    await p1.revoke_token(pair1.refresh_token)
    p2 = BridgeProvider(clients_path)
    assert await p2.load_access_token(pair1.access_token) is None
    assert await p2.load_access_token(pair2.access_token) is not None

    # Revoke entire client c2.
    assert p2.revoke_client("c2") is True
    p3 = BridgeProvider(clients_path)
    assert await p3.get_client("c2") is None
    assert await p3.load_access_token(pair2.access_token) is None


def test_doctor_includes_dpapi_check(tmp_path, monkeypatch):
    monkeypatch.setenv("GWB_CONFIG_DIR", str(tmp_path))
    checks = {c.name: c for c in run_doctor(None)}
    assert "dpapi" in checks
    assert checks["dpapi"].ok is True


@pytest.mark.asyncio
async def test_google_client_concurrent_refresh_grace_and_resource_preserved(tmp_path):
    from mcp.server.auth.provider import TokenError

    clients_path = tmp_path / "clients.json"
    p1 = BridgeProvider(clients_path)
    g_client = OAuthClientInformationFull(
        client_id="g-client-1",
        redirect_uris=["https://oauth-redirect.googleusercontent.com/r/user_bound_custom-mcp-1"],
        grant_types=["authorization_code", "refresh_token"],
        scope="gemini-win-bridge",
    )
    p1._clients[g_client.client_id] = g_client
    p1.save_clients()

    pair1 = p1._issue_pair(g_client.client_id, ["gemini-win-bridge"], "https://bridge.example.com/mcp")
    # Simulate initial access_token expired and evicted before refresh
    p1._access[pair1.access_token].expires_at = int(time.time()) - 10
    assert await p1.load_access_token(pair1.access_token) is None

    # Concurrent Google RPC nodes hitting /token with the same old refresh_token
    loaded1 = await p1.load_refresh_token(g_client, pair1.refresh_token)
    assert loaded1 == pair1.refresh_token
    new_pair_a = await p1.exchange_refresh_token(g_client, loaded1, ["gemini-win-bridge"])

    loaded2 = await p1.load_refresh_token(g_client, pair1.refresh_token)
    assert loaded2 == pair1.refresh_token
    new_pair_b = await p1.exchange_refresh_token(g_client, loaded2, ["gemini-win-bridge"])

    assert new_pair_a.access_token == new_pair_b.access_token
    assert new_pair_a.refresh_token == new_pair_b.refresh_token
    assert p1._access[new_pair_a.access_token].resource == "https://bridge.example.com/mcp"

    # After explicit revocation, old refresh_token must fail immediately
    await p1.revoke_token(new_pair_a.refresh_token)
    with pytest.raises(TokenError) as exc:
        await p1.exchange_refresh_token(g_client, pair1.refresh_token, ["gemini-win-bridge"])
    assert exc.value.error == "invalid_grant"


async def test_authorize_evicts_expired_and_rejects_long_state(tmp_path):
    from mcp.server.auth.provider import AuthorizationParams, AuthorizeError
    from gwb.auth.provider import PENDING_TTL

    p = BridgeProvider(tmp_path / "clients.json", tmp_path / "tokens.dat")
    p.set_issuer("https://example.test")
    c = _register(p, "c1")

    with pytest.raises(AuthorizeError):
        await p.authorize(
            c,
            AuthorizationParams(
                state="x" * 3000,
                scopes=["gemini-win-bridge"],
                code_challenge="ch1",
                redirect_uri=c.redirect_uris[0],
                redirect_uri_provided_explicitly=True,
            ),
        )

    url1 = await p.authorize(
        c,
        AuthorizationParams(
            state="ok",
            scopes=["gemini-win-bridge"],
            code_challenge="ch1",
            redirect_uri=c.redirect_uris[0],
            redirect_uri_provided_explicitly=True,
        ),
    )
    req_id = url1.split("req=")[-1]
    p._pending[req_id].created -= PENDING_TTL + 10
    await p.authorize(
        c,
        AuthorizationParams(
            state="ok2",
            scopes=["gemini-win-bridge"],
            code_challenge="ch2",
            redirect_uri=c.redirect_uris[0],
            redirect_uri_provided_explicitly=True,
        ),
    )
    assert req_id not in p._pending


async def test_sync_external_revocation_on_tokens_deleted_or_auth_rotated(tmp_path):
    from gwb.auth import owner

    owner.save_owner_token(tmp_path, "first-pw")
    p = BridgeProvider(tmp_path / "clients.json", tmp_path / "tokens.dat")
    c = _register(p, "c1")
    pair = p._issue_pair(c.client_id, ["gemini-win-bridge"], None)
    assert await p.load_access_token(pair.access_token) is not None

    # Simulate `gwb password` deleting tokens.dat and rotating auth.json while server is running
    (tmp_path / "tokens.dat").unlink()
    owner.save_owner_token(tmp_path, "second-pw")
    assert await p.load_access_token(pair.access_token) is None
    assert not (tmp_path / "tokens.dat").exists()


async def test_reauth_after_password_rotation_keeps_new_token(tmp_path):
    from mcp.server.auth.provider import AuthorizationParams
    from gwb.auth import owner

    owner.save_owner_token(tmp_path, "pw-1")
    p = BridgeProvider(tmp_path / "clients.json", tmp_path / "tokens.dat")
    p.set_issuer("https://example.test")
    c = _register(p, "c1")
    old_pair = p._issue_pair(c.client_id, ["gemini-win-bridge"], None)
    assert await p.load_access_token(old_pair.access_token) is not None

    # Rotate password while running, then immediately authorize + issue new pair without hitting load_* first
    (tmp_path / "tokens.dat").unlink()
    owner.save_owner_token(tmp_path, "pw-2")
    url = await p.authorize(
        c,
        AuthorizationParams(
            state="s1",
            scopes=["gemini-win-bridge"],
            code_challenge="ch1",
            redirect_uri=c.redirect_uris[0],
            redirect_uri_provided_explicitly=True,
        ),
    )
    req_id = url.split("req=")[-1]
    code = p.issue_code(p.get_pending(req_id))
    new_pair = await p.exchange_authorization_code(c, code)
    # First MCP call after reconnect must keep the freshly issued access token!
    assert await p.load_access_token(new_pair.access_token) is not None


@pytest.mark.asyncio
async def test_google_grace_persists_across_reload_and_refreshes_expired_chain(tmp_path):
    from mcp.server.auth.provider import TokenError

    clients_path = tmp_path / "clients.json"
    tokens_path = tmp_path / "tokens.dat"
    p1 = BridgeProvider(clients_path, tokens_path)
    g_client = OAuthClientInformationFull(
        client_id="g-client-delayed",
        redirect_uris=["https://oauth-redirect.googleusercontent.com/r/user_bound_custom-mcp-1"],
        grant_types=["authorization_code", "refresh_token"],
        scope="gemini-win-bridge",
    )
    p1._clients[g_client.client_id] = g_client
    p1.save_clients()

    pair0 = p1._issue_pair(g_client.client_id, ["gemini-win-bridge"], "https://bridge.example.com/mcp")
    r0 = pair0.refresh_token

    # Node A rotates R0 -> R1
    pair1 = await p1.exchange_refresh_token(
        g_client, await p1.load_refresh_token(g_client, r0), ["gemini-win-bridge"]
    )
    assert pair1.refresh_token != r0

    # Simulate restart + delayed Node B replay (>60s) with R0 while pair1 access token is still fresh
    p2 = BridgeProvider(clients_path, tokens_path)
    loaded_r0 = await p2.load_refresh_token(g_client, r0)
    assert loaded_r0 == r0
    replay_fresh = await p2.exchange_refresh_token(g_client, loaded_r0, ["gemini-win-bridge"])
    assert replay_fresh.access_token == pair1.access_token
    assert replay_fresh.refresh_token == pair1.refresh_token

    # Simulate pair1 access token nearing/past expiry (>55m later), then stale Node C replays R0
    p2._access[pair1.access_token].expires_at = int(time.time()) + 120
    pair2 = await p2.exchange_refresh_token(
        g_client, await p2.load_refresh_token(g_client, r0), ["gemini-win-bridge"]
    )
    assert pair2.access_token != pair1.access_token
    acc2 = await p2.load_access_token(pair2.access_token)
    assert acc2 is not None
    assert acc2.resource == "https://bridge.example.com/mcp"

    # Chain revocation of R2 must immediately invalidate R0, R1, and R2
    await p2.revoke_token(pair2.refresh_token)
    for dead_rt in (r0, pair1.refresh_token, pair2.refresh_token):
        assert await p2.load_refresh_token(g_client, dead_rt) is None
        with pytest.raises(TokenError) as exc:
            await p2.exchange_refresh_token(g_client, dead_rt, ["gemini-win-bridge"])
        assert exc.value.error == "invalid_grant"


def test_is_distributed_google_client_strict_host_matching():
    from gwb.auth.provider import _is_distributed_google_client

    def _client_with(uri: str) -> OAuthClientInformationFull:
        return OAuthClientInformationFull(
            client_id="c-test",
            redirect_uris=[uri],
            grant_types=["authorization_code", "refresh_token"],
            scope="gemini-win-bridge",
        )

    for ok_uri in (
        "https://oauth-redirect.googleusercontent.com/r/user_bound_custom-mcp-1",
        "https://googleusercontent.com/cb",
        "https://gemini.google.com/u/1/app",
        "https://google.com/cb",
        "https://SUB.GOOGLE.COM.:8443/cb",
    ):
        assert _is_distributed_google_client(_client_with(ok_uri)) is True, ok_uri

    for bad_uri in (
        "https://evilgoogleusercontent.com/cb",
        "https://evilgoogle.com/cb",
        "https://google.com.evil.org/cb",
        "https://example.com/cb?next=https://google.com",
        "https://googleusercontent.com@evil.com/cb",
        "custom://google.com/cb",
    ):
        assert _is_distributed_google_client(_client_with(bad_uri)) is False, bad_uri


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "redirect_uri",
    [
        "https://oauth-redirect.googleusercontent.com/r/user_bound_custom-mcp-1",
        "https://gemini.google.com/cb",
    ],
)
async def test_google_grace_survives_past_24h_and_slides_to_30d(tmp_path, monkeypatch, redirect_uri):
    import gwb.auth.provider as provider_mod
    from gwb.auth.provider import (
        MAX_ROTATED_GRACE,
        REFRESH_CONCURRENCY_GRACE_S,
        REFRESH_TTL,
    )

    assert MAX_ROTATED_GRACE == 512

    clock = [1_800_000_000.0]
    monkeypatch.setattr(provider_mod.time, "time", lambda: clock[0])

    clients_path = tmp_path / "clients.json"
    tokens_path = tmp_path / "tokens.dat"
    p1 = BridgeProvider(clients_path, tokens_path)
    g_client = OAuthClientInformationFull(
        client_id="g-client-30d",
        redirect_uris=[redirect_uri],
        grant_types=["authorization_code", "refresh_token"],
        scope="gemini-win-bridge",
    )
    p1._clients[g_client.client_id] = g_client
    p1.save_clients()

    t0 = clock[0]
    pair0 = p1._issue_pair(g_client.client_id, ["gemini-win-bridge"], "https://bridge.example.com/mcp")
    r0 = pair0.refresh_token

    # Node A refreshes after 30 minutes -> grace must keep original 30-day expiry (~t0 + REFRESH_TTL).
    clock[0] = t0 + 1800.0
    pair1 = await p1.exchange_refresh_token(
        g_client, await p1.load_refresh_token(g_client, r0), ["gemini-win-bridge"]
    )
    assert pair1.refresh_token != r0
    assert p1._rotated_grace[r0][3] == pytest.approx(t0 + REFRESH_TTL, abs=5.0)
    assert p1._rotated_grace[r0][3] > clock[0] + REFRESH_CONCURRENCY_GRACE_S

    # Advance past 24 hours (e.g. 26h) and reload provider from tokens.dat.
    clock[0] = t0 + REFRESH_CONCURRENCY_GRACE_S + 7200.0
    p2 = BridgeProvider(clients_path, tokens_path)
    loaded_r0 = await p2.load_refresh_token(g_client, r0)
    assert loaded_r0 == r0

    # Concurrent delayed Node B hits grace refresh >24h later -> must succeed & slide g_exp to ~now + 30d.
    pair2 = await p2.exchange_refresh_token(g_client, loaded_r0, ["gemini-win-bridge"])
    assert pair2.access_token != pair1.access_token
    assert pair2.refresh_token != pair1.refresh_token
    acc2 = await p2.load_access_token(pair2.access_token)
    assert acc2 is not None
    assert acc2.resource == "https://bridge.example.com/mcp"
    assert p2._rotated_grace[r0][3] >= clock[0] + REFRESH_TTL - 1.0
    assert p2._rotated_grace[pair1.refresh_token][3] >= t0 + 1800.0 + REFRESH_TTL - 1.0

    # Delayed Node C hits reuse-active-pair branch 2 minutes later -> also slides g_exp forward.
    clock[0] += 120.0
    reused = await p2.exchange_refresh_token(
        g_client, await p2.load_refresh_token(g_client, r0), ["gemini-win-bridge"]
    )
    assert reused.access_token == pair2.access_token
    assert p2._rotated_grace[r0][3] >= clock[0] + REFRESH_TTL - 1.0

    # Persisted sliding expiry survives provider restart.
    p3 = BridgeProvider(clients_path, tokens_path)
    assert p3._rotated_grace[r0][3] >= clock[0] + REFRESH_TTL - 1.0


def test_rotated_grace_cap_is_512(tmp_path):
    p = BridgeProvider(tmp_path / "clients.json", tmp_path / "tokens.dat")
    pair = p._issue_pair("c1", ["gemini-win-bridge"], None, save=False)
    now = time.time()
    for i in range(600):
        p._rotated_grace[f"old-{i}"] = ("c1", ["gemini-win-bridge"], pair, now + 1000 + i)
    p._prune_rotated_grace(now)
    assert len(p._rotated_grace) == 512
    assert "old-0" not in p._rotated_grace
    assert "old-599" in p._rotated_grace

