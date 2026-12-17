"""OAuth 2.1 authorization server provider (Task 26, design §5.8).

:class:`BridgeProvider` is the storage and policy behind the SDK's
authorization-server endpoints: dynamic client registration persisted
to ``clients.json`` (the only durable state — authorization codes,
pending consent requests, access and refresh tokens are memory-only by
design, so a restart makes every client re-authorize once, a known
and accepted limitation), PKCE-mandatory authorization, one-shot
authorization codes, rotating refresh exchanges and revocation.

The owner's actual decision happens on the consent page
(:mod:`gwb.web.oauth_pages`); ``authorize()`` only parks the request
as a :class:`PendingAuthorization` and hands its URL back.

One SDK contract deserves a note: ``load_refresh_token`` must return
something carrying ``client_id``/``scopes``/``expires_at`` — mcp
2.3.0's token and revocation handlers read those attributes off the
returned value.  The brief's ``RefreshTokenT = str`` therefore arrives
as :class:`_RefreshToken`: the original token *string*, with its
record attached, so both the string contract and the SDK's attribute
access hold.
"""

from __future__ import annotations

import json
import logging
import secrets
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import AnyUrl, ValidationError

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    OAuthAuthorizationServerProvider,
    OAuthClientInformationFull,
    OAuthToken,
    RegistrationError,
    TokenError,
)

from gwb.auth.dpapi import DPAPIError, protect, unprotect
from gwb.config import secure_dir
from gwb.files.paths import PathError
from gwb.files.write import atomic_write

#: The full-access scope this server grants (design §5.8).
SCOPE = "gemini-win-bridge"
#: Read-only endpoint scope (B-06).
READONLY_SCOPE = "server:read"
#: All scopes accepted by OAuth registration and authorization.
ALLOWED_SCOPES = frozenset({SCOPE, READONLY_SCOPE})
#: Seconds an authorization code lives.
CODE_TTL = 600
#: Seconds a parked consent request may wait for its answer — the
#: same lifetime as the code it would become.
PENDING_TTL = CODE_TTL
#: Seconds an access token is valid.
ACCESS_TTL = 3600
#: Seconds a refresh token is valid (30 days).
REFRESH_TTL = 30 * 86400
#: Seconds a rotated refresh token stays valid for distributed Google RPC nodes.
REFRESH_CONCURRENCY_GRACE_S = 86400.0
#: Seconds a replaced Google access token stays valid for in-flight /mcp & DELETE cleanup.
ACCESS_CONCURRENCY_GRACE_S = 600.0
#: Maximum persisted rotated-grace records kept in memory and tokens.dat.
MAX_ROTATED_GRACE = 512
#: Caps on unauthenticated OAuth in-memory/disk growth.
MAX_PENDING_AUTHS = 128
MAX_REGISTERED_CLIENTS = 100
MAX_OAUTH_PARAM_LEN = 2048
#: Grant types a registered client may ask for.
_ALLOWED_GRANTS = frozenset({"authorization_code", "refresh_token"})


def _is_distributed_google_client(client: OAuthClientInformationFull) -> bool:
    for uri in client.redirect_uris or []:
        parsed = urlsplit(str(uri))
        if parsed.scheme.lower() not in {"http", "https"}:
            continue
        host = (parsed.hostname or "").rstrip(".").lower()
        if (
            host in {"googleusercontent.com", "google.com"}
            or host.endswith(".googleusercontent.com")
            or host.endswith(".google.com")
        ):
            return True
    return False


def _new_token() -> str:
    """A fresh opaque token value: ``gwb_`` + 32 url-safe bytes."""
    return "gwb_" + secrets.token_urlsafe(32)


@dataclass
class PendingAuthorization:
    """An authorization request parked until the owner decides.

    ``authorize()`` stores this and redirects the client to the consent
    page; the page's POST turns it into an :class:`AuthorizationCode`
    (allow) or an ``access_denied`` redirect (deny).
    """

    id: str
    client_id: str
    redirect_uri: str
    state: str | None
    scopes: list[str]
    code_challenge: str
    resource: str | None
    created: float


class _RefreshToken(str):
    """The refresh token string carrying its own record.

    mcp 2.3.0's handlers read ``client_id``, ``scopes`` and
    ``expires_at`` off the value :meth:`load_refresh_token` returns,
    while the stored/returned token itself stays a plain string (the
    brief's ``RefreshTokenT = str``).  Subclassing keeps both: the
    value *is* the original token, the attributes are the record.
    """

    client_id: str
    scopes: list[str]
    expires_at: float


def _refresh_view(
    token: str, client_id: str, scopes: list[str], expires_at: float
) -> _RefreshToken:
    """The stored token string as a :class:`_RefreshToken` view."""
    view = _RefreshToken(token)
    view.client_id = client_id
    view.scopes = list(scopes)
    view.expires_at = expires_at
    return view


#: Current tokens.dat payload format version.
TOKENS_FORMAT_VERSION = 1


class BridgeProvider(OAuthAuthorizationServerProvider[AuthorizationCode, str, AccessToken]):
    """In-memory OAuth state with clients persisted to *clients_path*.

    Registration survives a restart; codes, pending consents, access
    and refresh tokens do not (design §5.8).  ``set_issuer`` must be
    called before the first ``authorize()`` — ``serve`` does that once
    the public URL is known (Task 27's tunnel for tailscale/cloudflare,
    ``publicBaseUrl`` for public mode).
    """

    def __init__(
        self,
        clients_path: Path | None = None,
        tokens_path: Path | None = None,
    ) -> None:
        self.clients_path = Path(clients_path) if clients_path else None
        if tokens_path is not None:
            self.tokens_path: Path | None = Path(tokens_path)
        elif self.clients_path is not None:
            self.tokens_path = self.clients_path.with_name("tokens.dat")
        else:
            self.tokens_path = None
        self._clients: dict[str, OAuthClientInformationFull] = {}
        self._pending: dict[str, PendingAuthorization] = {}
        self._codes: dict[str, AuthorizationCode] = {}
        self._access: dict[str, AccessToken] = {}
        #: refresh token -> (client_id, scopes, expires_at)
        self._refresh: dict[str, tuple[str, list[str], float]] = {}
        #: refresh token -> the access token issued with it
        self._refresh_access: dict[str, str] = {}
        #: refresh token -> resource URL (survives access token expiry/eviction)
        self._refresh_resource: dict[str, str | None] = {}
        #: old_refresh_token -> (client_id, old_scopes, issued_pair, grace_expires_at)
        self._rotated_grace: dict[str, tuple[str, list[str], OAuthToken, float]] = {}
        #: old_refresh_token -> resource URL preserved if grace must re-issue a pair
        self._rotated_resource: dict[str, str | None] = {}
        self._issuer: str | None = None
        self._tokens_existed_on_disk = bool(self.tokens_path and self.tokens_path.exists())
        self._auth_mtime_ns: int | None = self._read_auth_mtime_ns()
        if self.clients_path:
            self.load_clients()
        if self.tokens_path:
            self.load_tokens()

    def _read_auth_mtime_ns(self) -> int | None:
        base = self.tokens_path or self.clients_path
        if base is None:
            return None
        auth_path = base.with_name("auth.json")
        try:
            return auth_path.stat().st_mtime_ns
        except OSError:
            return None

    def _clear_memory_tokens(self) -> None:
        self._access.clear()
        self._refresh.clear()
        self._refresh_access.clear()
        self._refresh_resource.clear()
        self._rotated_grace.clear()
        self._rotated_resource.clear()
        self._codes.clear()
        self._pending.clear()

    def _prune_rotated_grace(self, now: float) -> None:
        for old_k in [k for k, (_, _, _, g_exp) in self._rotated_grace.items() if g_exp < now]:
            self._rotated_grace.pop(old_k, None)
            self._rotated_resource.pop(old_k, None)
        while len(self._rotated_grace) > MAX_ROTATED_GRACE:
            oldest = min(self._rotated_grace.items(), key=lambda item: item[1][3])[0]
            self._rotated_grace.pop(oldest, None)
            self._rotated_resource.pop(oldest, None)

    def sync_external_revocation(self) -> None:
        """Drop in-memory tokens immediately if `gwb password` rotated auth.json or deleted tokens.dat."""
        cur_mtime = self._read_auth_mtime_ns()
        tokens_missing = bool(
            self.tokens_path is not None
            and self._tokens_existed_on_disk
            and not self.tokens_path.exists()
        )
        if cur_mtime != self._auth_mtime_ns or tokens_missing:
            self._clear_memory_tokens()
            self._auth_mtime_ns = cur_mtime
            self._tokens_existed_on_disk = bool(
                self.tokens_path is not None and self.tokens_path.exists()
            )

    # --- client registration -------------------------------------------------

    def load_clients(self) -> None:
        """Read ``clients.json``; unreadable or malformed means no clients.

        A corrupt file must not take the server down: it is logged and
        treated as empty (the registrations were lost, not the server).
        """
        if self.clients_path is None:
            return
        try:
            data = json.loads(self.clients_path.read_text(encoding="utf-8"))
            records = data.get("clients") if isinstance(data, dict) else None
            if not isinstance(records, list):
                raise ValueError("clients.json must hold a 'clients' list")
            self._clients = {
                client.client_id: client
                for client in (
                    OAuthClientInformationFull.model_validate(record)
                    for record in records
                )
            }
        except (OSError, ValueError, ValidationError):
            logging.getLogger(__name__).warning(
                "clients.json at %s is unreadable; starting with no registered clients",
                self.clients_path,
            )
            self._clients = {}

    def save_clients(self) -> None:
        """Persist the registered clients atomically (secure dir first)."""
        if self.clients_path is None:
            return
        payload = (
            json.dumps(
                {"clients": [c.model_dump(mode="json") for c in self._clients.values()]},
                indent=2,
                ensure_ascii=False,
            )
            + "\n"
        )
        secure_dir(self.clients_path.parent)
        atomic_write(str(self.clients_path), payload.encode("utf-8"))

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        return self._clients.get(client_id)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        """Validate and store a dynamic registration, then persist it.

        The SDK's /register handler has already enforced its own
        metadata rules (grant/response types, scope against
        ``valid_scopes``); these checks are the server's own policy,
        stated independently of the handler that usually sits in front.
        """
        if not client_info.redirect_uris:
            raise RegistrationError(
                "invalid_redirect_uri", "redirect_uris required"
            )
        scopes = (client_info.scope or "").split()
        if any(scope not in ALLOWED_SCOPES for scope in scopes):
            raise RegistrationError(
                "invalid_client_metadata",
                f"only scopes {sorted(ALLOWED_SCOPES)} are allowed",
            )
        bad = [g for g in client_info.grant_types if g not in _ALLOWED_GRANTS]
        if bad:
            raise RegistrationError(
                "invalid_client_metadata",
                f"unsupported grant_types: {', '.join(bad)}",
            )
        if client_info.client_name and len(client_info.client_name) > 256:
            raise RegistrationError("invalid_client_metadata", "client_name too long")
        if client_info.client_id not in self._clients and len(self._clients) >= MAX_REGISTERED_CLIENTS:
            now = time.time()
            active_cids = {
                tok.client_id
                for tok in self._access.values()
                if tok.expires_at is None or tok.expires_at >= now
            } | {
                cid for cid, _, exp in self._refresh.values() if exp >= now
            }
            victim = next((cid for cid in self._clients if cid not in active_cids), None)
            if victim is None:
                raise RegistrationError(
                    "invalid_client_metadata", "too many active registered clients"
                )
            self._clients.pop(victim, None)
        self._clients[client_info.client_id] = client_info
        self.save_clients()

    def load_tokens(self) -> None:
        """Read DPAPI-encrypted ``tokens.dat``; unreadable/corrupt starts empty."""
        if self.tokens_path is None or not self.tokens_path.exists():
            return
        try:
            raw = unprotect(self.tokens_path.read_bytes())
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("tokens.dat must hold a JSON object")
            version = data.get("v", 1)
            if not isinstance(version, int) or isinstance(version, bool) or version > TOKENS_FORMAT_VERSION:
                logging.getLogger(__name__).warning(
                    "tokens.dat at %s has unsupported version %r (max %d); clearing persisted tokens",
                    self.tokens_path,
                    version,
                    TOKENS_FORMAT_VERSION,
                )
                self._access = {}
                self._refresh = {}
                self._refresh_access = {}
                self._refresh_resource = {}
                self._rotated_grace = {}
                self._rotated_resource = {}
                return
            now = time.time()
            access: dict[str, AccessToken] = {}
            for rec in data.get("access", []):
                tok = AccessToken.model_validate(rec)
                if tok.expires_at is None or tok.expires_at >= now:
                    access[tok.token] = tok
            refresh: dict[str, tuple[str, list[str], float]] = {}
            for rec in data.get("refresh", []):
                token = str(rec["token"])
                exp = float(rec["expires_at"])
                if exp >= now:
                    refresh[token] = (
                        str(rec["client_id"]),
                        [str(s) for s in rec["scopes"]],
                        exp,
                    )
            refresh_access: dict[str, str] = {
                str(k): str(v)
                for k, v in (data.get("refresh_access") or {}).items()
                if str(k) in refresh and str(v) in access
            }
            raw_rr = data.get("refresh_resource") or {}
            refresh_resource: dict[str, str | None] = {
                str(k): (str(v) if v is not None else None)
                for k, v in raw_rr.items()
                if str(k) in refresh
            }
            rotated_grace: dict[str, tuple[str, list[str], OAuthToken, float]] = {}
            rotated_resource: dict[str, str | None] = {}
            for rec in data.get("rotated_grace") or []:
                old_tok = str(rec["old_token"])
                g_exp = float(rec["expires_at"])
                if g_exp < now:
                    continue
                rotated_grace[old_tok] = (
                    str(rec["client_id"]),
                    [str(s) for s in rec["scopes"]],
                    OAuthToken.model_validate(rec["pair"]),
                    g_exp,
                )
                rotated_resource[old_tok] = (
                    str(rec["resource"]) if rec.get("resource") is not None else None
                )
            self._access = access
            self._refresh = refresh
            self._refresh_access = refresh_access
            self._refresh_resource = refresh_resource
            self._rotated_grace = rotated_grace
            self._rotated_resource = rotated_resource
            self._prune_rotated_grace(now)
        except (OSError, ValueError, KeyError, TypeError, ValidationError, DPAPIError):
            logging.getLogger(__name__).warning(
                "tokens.dat at %s is unreadable; starting with no persisted tokens",
                self.tokens_path,
            )
            self._access = {}
            self._refresh = {}
            self._refresh_access = {}
            self._refresh_resource = {}
            self._rotated_grace = {}
            self._rotated_resource = {}

    def save_tokens(self) -> None:
        """Persist active access/refresh tokens encrypted with Windows DPAPI."""
        if self.tokens_path is None:
            return
        now = time.time()
        payload = json.dumps(
            {
                "v": TOKENS_FORMAT_VERSION,
                "access": [
                    tok.model_dump(mode="json")
                    for tok in self._access.values()
                    if tok.expires_at is None or tok.expires_at >= now
                ],
                "refresh": [
                    {
                        "token": token,
                        "client_id": client_id,
                        "scopes": scopes,
                        "expires_at": exp,
                    }
                    for token, (client_id, scopes, exp) in self._refresh.items()
                    if exp >= now
                ],
                "refresh_access": {
                    k: v
                    for k, v in self._refresh_access.items()
                    if k in self._refresh and v in self._access
                },
                "refresh_resource": {
                    k: v
                    for k, v in self._refresh_resource.items()
                    if k in self._refresh
                },
                "rotated_grace": [
                    {
                        "old_token": old_tok,
                        "client_id": g_cid,
                        "scopes": g_scopes,
                        "pair": g_pair.model_dump(mode="json"),
                        "expires_at": g_exp,
                        "resource": self._rotated_resource.get(old_tok),
                    }
                    for old_tok, (g_cid, g_scopes, g_pair, g_exp) in self._rotated_grace.items()
                    if g_exp >= now
                ],
            },
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
        try:
            secure_dir(self.tokens_path.parent)
            atomic_write(str(self.tokens_path), protect(payload))
            self._tokens_existed_on_disk = True
        except (OSError, DPAPIError, PathError) as exc:
            logging.getLogger(__name__).warning(
                "Failed to persist tokens.dat at %s: %s", self.tokens_path, exc
            )

    # --- authorization --------------------------------------------------------

    def set_issuer(self, url: str) -> None:
        """Record the public issuer URL (``serve`` calls this once known)."""
        self._issuer = url.rstrip("/")

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        """Park the request and return the consent page URL.

        PKCE is mandatory (a 2025-03-26 MCP authorization server may
        not grant without it) and the redirect target must be one the
        client registered.  The SDK's /authorize handler validates both
        beforehand; these checks keep the policy true at the provider
        itself.
        """
        if not params.code_challenge:
            raise AuthorizeError("invalid_request", "PKCE required")
        registered = [str(uri) for uri in (client.redirect_uris or [])]
        if str(params.redirect_uri) not in registered:
            raise AuthorizeError("invalid_request", "redirect_uri not registered")
        if self._issuer is None:
            # A wiring bug, not a client error: serve must call
            # set_issuer() once the public URL is known.
            raise RuntimeError("set_issuer() was never called")
        self.sync_external_revocation()
        res_readonly = bool(
            params.resource
            and str(params.resource).rstrip("/").endswith("/mcp/readonly")
        )
        if params.scopes:
            if any(scope not in ALLOWED_SCOPES for scope in params.scopes):
                raise AuthorizeError("invalid_scope", "unsupported scope")
            granted_scopes = (
                [READONLY_SCOPE] if res_readonly else list(params.scopes)
            )
        else:
            granted_scopes = [READONLY_SCOPE] if res_readonly else [SCOPE]
        if params.state and len(params.state) > MAX_OAUTH_PARAM_LEN:
            raise AuthorizeError("invalid_request", "state too long")
        if params.resource and len(str(params.resource)) > MAX_OAUTH_PARAM_LEN:
            raise AuthorizeError("invalid_request", "resource too long")
        now = time.time()
        for pid in [k for k, v in self._pending.items() if now - v.created > PENDING_TTL]:
            self._pending.pop(pid, None)
        for cid in [k for k, v in self._codes.items() if v.expires_at < now]:
            self._codes.pop(cid, None)
        while len(self._pending) >= MAX_PENDING_AUTHS:
            oldest = min(self._pending.items(), key=lambda item: item[1].created)[0]
            self._pending.pop(oldest, None)
        request = PendingAuthorization(
            id="req_" + secrets.token_hex(8),
            client_id=client.client_id,
            redirect_uri=str(params.redirect_uri),
            state=params.state,
            scopes=granted_scopes,
            code_challenge=params.code_challenge,
            resource=params.resource,
            created=now,
        )
        self._pending[request.id] = request
        return f"{self._issuer}/web/authorize?req={request.id}"

    def get_pending(
        self, req_id: str, now: float | None = None
    ) -> PendingAuthorization | None:
        """The parked request *req_id* — a peek, nothing consumed.

        Nothing consumed *while it lives*: a request past
        :data:`PENDING_TTL` is evicted here and reported missing, so
        parked consents can never accumulate without bound (anyone can
        create one — dynamic registration is open and ``GET /authorize``
        is unauthenticated — but none outlives its TTL in memory).
        """
        request = self._pending.get(req_id)
        if request is None:
            return None
        now = time.time() if now is None else now
        if now - request.created > PENDING_TTL:
            self._pending.pop(req_id, None)
            return None
        return request

    def pop_pending(self, req_id: str) -> PendingAuthorization | None:
        """Take the parked request *req_id* out (a decision is final)."""
        return self._pending.pop(req_id, None)

    def issue_code(
        self, request: PendingAuthorization, now: float | None = None
    ) -> AuthorizationCode:
        """Turn an allowed request into a one-shot authorization code.

        The pending request is consumed here, so the consent form can
        never be answered twice.
        """
        now = time.time() if now is None else now
        code = AuthorizationCode(
            code=secrets.token_urlsafe(32),
            scopes=list(request.scopes),
            expires_at=now + CODE_TTL,
            client_id=request.client_id,
            code_challenge=request.code_challenge,
            redirect_uri=AnyUrl(request.redirect_uri),
            redirect_uri_provided_explicitly=True,
            resource=request.resource,
            subject="owner",
        )
        self._codes[code.code] = code
        self._pending.pop(request.id, None)
        return code

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, code: str
    ) -> AuthorizationCode | None:
        """The code's record — None when unknown, foreign or expired."""
        record = self._codes.get(code)
        if record is None:
            return None
        if record.client_id != client.client_id or record.expires_at < time.time():
            self._codes.pop(code, None)
            return None
        return record

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        """Burn the code (one-shot) and issue the access/refresh pair."""
        self._codes.pop(authorization_code.code, None)
        return self._issue_pair(
            client.client_id,
            authorization_code.scopes,
            authorization_code.resource,
        )

    # --- refresh --------------------------------------------------------------

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> str | None:
        """The token string, when it exists, belongs to *client* and lives.

        The SDK's handlers read ``client_id``/``scopes``/``expires_at``
        off the returned value, so it comes back as a
        :class:`_RefreshToken` — the original string, record attached.
        """
        self.sync_external_revocation()
        record = self._refresh.get(refresh_token)
        if record is None:
            grace = self._rotated_grace.get(refresh_token)
            if grace is not None:
                g_cid, g_scopes, _, g_exp = grace
                if g_exp >= time.time() and g_cid == client.client_id and _is_distributed_google_client(client):
                    return _refresh_view(refresh_token, g_cid, g_scopes, g_exp)
                if g_exp < time.time():
                    self._rotated_grace.pop(refresh_token, None)
                    self._rotated_resource.pop(refresh_token, None)
            return None
        client_id, scopes, expires_at = record
        if client_id != client.client_id or expires_at < time.time():
            return None
        return _refresh_view(refresh_token, client_id, scopes, expires_at)

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: str,
        scopes: list[str],
    ) -> OAuthToken:
        """Rotate: revoke the old pair, issue a fresh one.

        *scopes* may narrow (a subset) but never widen — a superset is
        ``invalid_scope``.  The new access token keeps the resource the
        original authorization named.
        """
        token = str(refresh_token)
        self.sync_external_revocation()
        now = time.time()
        self._prune_rotated_grace(now)

        record = self._refresh.get(token)
        if record is None:
            grace = self._rotated_grace.get(token)
            if grace is not None and grace[3] >= now and grace[0] == client.client_id and _is_distributed_google_client(client):
                _, g_old_scopes, g_pair, g_exp = grace
                req_scopes = list(scopes) if scopes else list(g_old_scopes)
                if any(scope not in g_old_scopes for scope in req_scopes):
                    raise TokenError(
                        "invalid_scope",
                        "cannot request a scope the refresh token does not carry",
                    )
                return self._resolve_google_grace_pair(
                    token, client.client_id, req_scopes, g_old_scopes, g_pair, g_exp, now
                )
            logging.getLogger(__name__).warning(
                "OAuth refresh rejected (invalid_grant): client=%s token=%s...",
                client.client_id[:8],
                token[:10],
            )
            raise TokenError("invalid_grant", "refresh token does not exist")
        client_id, old_scopes, expires_at = record
        new_scopes = list(scopes) if scopes else list(old_scopes)
        if any(scope not in old_scopes for scope in new_scopes):
            raise TokenError(
                "invalid_scope",
                "cannot request a scope the refresh token does not carry",
            )
        old_access = self._refresh_access.get(token)
        if token in self._refresh_resource:
            resource = self._refresh_resource.get(token)
        elif old_access is not None and old_access in self._access:
            resource = self._access[old_access].resource
        else:
            resource = None

        if _is_distributed_google_client(client):
            if old_access is not None and old_access in self._access:
                grace_exp = int(now + ACCESS_CONCURRENCY_GRACE_S)
                cur_exp = self._access[old_access].expires_at
                self._access[old_access].expires_at = min(cur_exp, grace_exp) if cur_exp is not None else grace_exp
            self._refresh.pop(token, None)
            self._refresh_access.pop(token, None)
            self._refresh_resource.pop(token, None)
            new_pair = self._issue_pair(
                client_id,
                new_scopes,
                resource,
                pre_grace=(
                    token,
                    list(old_scopes),
                    max(expires_at, now + REFRESH_CONCURRENCY_GRACE_S),
                ),
            )
            return new_pair

        self._revoke_refresh(token)
        return self._issue_pair(client_id, new_scopes, resource)

    def _resolve_google_grace_pair(
        self,
        token: str,
        client_id: str,
        req_scopes: list[str],
        old_scopes: list[str],
        g_pair: OAuthToken,
        g_exp: float,
        now: float,
    ) -> OAuthToken:
        """Serve the active pair for a delayed Google worker, or refresh if near/past expiry."""
        cur_pair = g_pair
        cur_resource = self._rotated_resource.get(token)
        seen = {token}
        while cur_pair.refresh_token in self._rotated_grace and cur_pair.refresh_token not in seen:
            nxt = self._rotated_grace[cur_pair.refresh_token]
            if nxt[3] < now or nxt[0] != client_id:
                break
            seen.add(cur_pair.refresh_token)
            cur_tok = cur_pair.refresh_token
            cur_pair = nxt[2]
            if cur_tok in self._rotated_resource:
                cur_resource = self._rotated_resource[cur_tok]

        active_access = self._access.get(cur_pair.access_token)
        if active_access is not None and active_access.resource is not None:
            cur_resource = active_access.resource
        elif cur_pair.refresh_token in self._refresh_resource:
            cur_resource = self._refresh_resource.get(cur_pair.refresh_token)

        new_g_exp = max(g_exp, now + REFRESH_TTL)
        cur_scopes = cur_pair.scope.split() if cur_pair.scope else list(old_scopes)
        if (
            active_access is not None
            and (active_access.expires_at is None or active_access.expires_at - now > 300)
            and set(req_scopes) == set(cur_scopes)
        ):
            if new_g_exp > g_exp:
                self._rotated_grace[token] = (client_id, list(old_scopes), g_pair, new_g_exp)
                self._prune_rotated_grace(now)
                self.save_tokens()
            logging.getLogger(__name__).info(
                "OAuth refresh grace hit (reuse active pair): client=%s token=%s...",
                client_id[:8],
                token[:10],
            )
            return cur_pair

        # Active pair expired/near-expiry or scope narrowed: rotate tail safely without invalidating callers.
        tail_rt = cur_pair.refresh_token
        tail_rec = self._refresh.pop(tail_rt, None)
        tail_access = self._refresh_access.pop(tail_rt, None)
        if tail_rt in self._refresh_resource:
            cur_resource = self._refresh_resource.pop(tail_rt, cur_resource)
        if tail_access is not None and tail_access in self._access:
            grace_exp = int(now + ACCESS_CONCURRENCY_GRACE_S)
            cur_exp = self._access[tail_access].expires_at
            self._access[tail_access].expires_at = min(cur_exp, grace_exp) if cur_exp is not None else grace_exp
        tail_scopes = tail_rec[1] if tail_rec is not None else cur_scopes
        tail_exp = tail_rec[2] if tail_rec is not None else new_g_exp
        pre_grace = (
            (tail_rt, list(tail_scopes), max(tail_exp, now + REFRESH_CONCURRENCY_GRACE_S))
            if tail_rt != token
            else None
        )
        new_pair = self._issue_pair(
            client_id, req_scopes, cur_resource, pre_grace=pre_grace, save=False
        )
        self._rotated_grace[token] = (client_id, list(old_scopes), new_pair, new_g_exp)
        self._rotated_resource[token] = cur_resource
        self._prune_rotated_grace(now)
        self.save_tokens()
        logging.getLogger(__name__).info(
            "OAuth refresh grace hit (minted fresh pair): client=%s token=%s...",
            client_id[:8],
            token[:10],
        )
        return new_pair

    # --- revocation / verification ---------------------------------------------

    async def revoke_token(self, token) -> None:
        """Revoke an access token, or a refresh token and its access.

        The SDK's handlers pass whichever token object they loaded; an
        :class:`AccessToken` revokes itself, a refresh token (the plain
        string — or the :class:`_RefreshToken` view of it) revokes both
        itself and the access token issued alongside it.
        """
        dead_access: set[str] = set()
        dead_refresh: set[str] = set()
        if isinstance(token, AccessToken):
            dead_access.add(token.token)
        else:
            dead_refresh.add(str(token))

        changed = True
        while changed:
            changed = False
            for old_tok, (_, _, g_pair, _) in self._rotated_grace.items():
                hit_forward = old_tok in dead_refresh
                hit_backward = (
                    g_pair.refresh_token in dead_refresh
                    or g_pair.access_token in dead_access
                )
                if hit_forward or hit_backward:
                    if old_tok not in dead_refresh:
                        dead_refresh.add(old_tok)
                        changed = True
                    if g_pair.refresh_token not in dead_refresh:
                        dead_refresh.add(g_pair.refresh_token)
                        changed = True
                    if g_pair.access_token not in dead_access:
                        dead_access.add(g_pair.access_token)
                        changed = True

        removed = False
        for old_tok in dead_refresh:
            if self._rotated_grace.pop(old_tok, None) is not None:
                removed = True
            self._rotated_resource.pop(old_tok, None)
            if old_tok in self._refresh:
                self._revoke_refresh(old_tok)
                removed = True
        for acc_tok in dead_access:
            if self._access.pop(acc_tok, None) is not None:
                removed = True
        if removed:
            self.save_tokens()

    def revoke_client(self, client_id: str) -> bool:
        """Remove *client_id* and invalidate every access/refresh token issued to it."""
        removed = self._clients.pop(client_id, None) is not None
        for k in [k for k, (g_cid, _, _, _) in self._rotated_grace.items() if g_cid == client_id]:
            self._rotated_grace.pop(k, None)
            self._rotated_resource.pop(k, None)
        for tok in [k for k, v in self._access.items() if v.client_id == client_id]:
            self._access.pop(tok, None)
            removed = True
        for rtok in [k for k, (cid, _, _) in self._refresh.items() if cid == client_id]:
            self._revoke_refresh(rtok)
            removed = True
        if removed:
            self.save_clients()
            self.save_tokens()
        return removed

    def _revoke_refresh(self, token: str) -> None:
        """Drop a refresh token and the access token issued with it."""
        self._refresh.pop(token, None)
        self._refresh_resource.pop(token, None)
        access = self._refresh_access.pop(token, None)
        if access is not None:
            self._access.pop(access, None)

    async def load_access_token(self, token: str) -> AccessToken | None:
        """The bearer's record — None when unknown or expired.

        An expired record is dropped on the way out: reads are the one
        cheap, always-available eviction point, so a token nobody may
        use anymore stops occupying memory the moment it is checked.
        """
        self.sync_external_revocation()
        record = self._access.get(token)
        if record is None:
            return None
        if record.expires_at is not None and record.expires_at < time.time():
            self._access.pop(token, None)
            return None
        return record

    # --- token issuing ----------------------------------------------------------

    def _issue_pair(
        self,
        client_id: str,
        scopes: list[str],
        resource: str | None,
        *,
        pre_grace: tuple[str, list[str], float] | None = None,
        save: bool = True,
    ) -> OAuthToken:
        """Mint one access/refresh pair and remember their kinship."""
        self.sync_external_revocation()
        now = time.time()
        access = _new_token()
        refresh = _new_token()
        self._access[access] = AccessToken(
            token=access,
            client_id=client_id,
            scopes=list(scopes),
            expires_at=int(now + ACCESS_TTL),
            resource=resource,
            subject="owner",
        )
        self._refresh[refresh] = (client_id, list(scopes), now + REFRESH_TTL)
        self._refresh_access[refresh] = access
        self._refresh_resource[refresh] = resource
        pair = OAuthToken(
            access_token=access,
            expires_in=ACCESS_TTL,
            scope=" ".join(scopes),
            refresh_token=refresh,
        )
        if pre_grace is not None:
            old_tok, old_scopes, grace_exp = pre_grace
            post_now = time.time()
            # Ensure DPAPI/save latency never shrinks the concurrency grace window.
            effective_exp = max(grace_exp, post_now + REFRESH_CONCURRENCY_GRACE_S)
            self._rotated_grace[old_tok] = (client_id, old_scopes, pair, effective_exp)
            self._rotated_resource[old_tok] = resource
            self._prune_rotated_grace(post_now)
        if save:
            self.save_tokens()
        return pair
