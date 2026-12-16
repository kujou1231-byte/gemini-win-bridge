"""MCP Streamable HTTP application and the uvicorn lifecycle.

This is the local-mode wiring of Task 20's ``Server`` plus Task 26's
remote-mode OAuth: port selection (W-10), the ``/healthz`` probe, the
DNS-rebinding allowlist (loopback local mode leaves it to the SDK's
built-in protection, task brief §2.7's hostnames otherwise) and
:func:`serve_http` — uvicorn in a background thread so the main
thread stays the asyncio runner's, which is what lets a Ctrl+C arrive
as a task cancellation instead of a lost signal.

Remote modes (``provider`` + ``issuer_url``) assemble the SDK's
:class:`AuthSettings`: the authorization-server endpoints
(``/register``, ``/authorize``, ``/token``, ``/revoke`` and the
well-known metadata) mount alongside ``/mcp``, which then demands a
bearer token.  ``extra_routes`` carries the ``/web`` console and the
OAuth consent page that ``cli.cmd_serve`` passes in.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import socket
import threading
import time
from typing import Any, Callable

import anyio
from anyio.abc import TaskStatus
import uvicorn
from mcp.server.auth.middleware.auth_context import AuthContextMiddleware
from mcp.server.auth.middleware.bearer_auth import (
    AuthenticatedUser,
    RequireAuthMiddleware,
)
from mcp.server.auth.routes import (
    build_resource_metadata_url,
    create_protected_resource_routes,
)
from mcp.server.auth.settings import (
    AuthSettings,
    ClientRegistrationOptions,
    RevocationOptions,
)
from mcp.server.streamable_http import SESSION_ID_PATTERN, StreamableHTTPServerTransport
from mcp.server.streamable_http_manager import (
    Connection,
    JSONRPCDispatcher,
    MCP_SESSION_ID_HEADER,
    StreamableHTTPASGIApp,
    StreamableHTTPSessionManager,
    authorization_context,
    serve_connection,
)
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from gwb.auth.provider import READONLY_SCOPE, SCOPE
from gwb.auth.verifier import BridgeTokenVerifier
from gwb.config import Config, ConfigError
from gwb.constants import MAX_PORT_ATTEMPTS
from gwb.context import AppContext
from gwb.i18n import t
from gwb.server.app import build_server, version

#: Seconds :func:`serve_http` waits for uvicorn's ``started`` flag.
_START_TIMEOUT_S = 10.0
#: Poll interval while waiting for that flag.
_START_POLL_S = 0.05
#: Poll interval of the responsive join loop.
_JOIN_POLL_S = 0.2
#: Seconds a Ctrl+C shutdown gives uvicorn to exit on its own.
_SHUTDOWN_JOIN_S = 5.0


def pick_port(cfg: Config, attempts: int = MAX_PORT_ATTEMPTS) -> int:
    """The first bindable port from ``cfg.listen_port`` upward (W-10).

    Each candidate is bound on ``cfg.bind_host()`` and closed again;
    ``SO_EXCLUSIVEADDRUSE`` (Windows) keeps a port in TIME_WAIT from
    counting as free, so a restarting server never picks its own
    lingering socket.  All *attempts* busy raise :class:`ConfigError`.
    """
    host = cfg.bind_host()
    if cfg.connect == "public":
        # Fixed public port: retry brief TIME_WAIT on restarts, never drift silently to +1.
        for idx in range(6):
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                try:
                    sock.bind((host, cfg.listen_port))
                except OSError:
                    if idx < 5:
                        time.sleep(0.25)
                    continue
                return cfg.listen_port
        raise ConfigError(
            t(
                "serve.all_ports_busy",
                cfg.language,
                start=cfg.listen_port,
                end=cfg.listen_port,
            )
        )
    for port in range(cfg.listen_port, cfg.listen_port + attempts):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            try:
                sock.bind((host, port))
            except OSError:
                continue
            return port
    raise ConfigError(
        t(
            "serve.all_ports_busy",
            cfg.language,
            start=cfg.listen_port,
            end=cfg.listen_port + attempts - 1,
        )
    )


def allowed_hosts_for(
    cfg: Config, hostnames: list[str]
) -> TransportSecuritySettings | None:
    """The DNS-rebinding settings for *cfg*, or None for plain loopback.

    A loopback bind without extra hostnames returns None, letting the
    SDK enable its own protection (``127.0.0.1``/``localhost``/``[::1]``
    with any port).  Anything else — a non-loopback bind or tunnel
    hostnames — gets the task brief §2.7 allowlist: every hostname both
    bare and with a wildcard port (a tunnel terminates TLS on 443, so
    the browser's Host header carries no port) plus the loopback
    hosts, every hostname's https origin plus the loopback origins and
    Gemini's.
    """
    if not hostnames and cfg.bind_host() in ("127.0.0.1", "localhost", "::1"):
        return None
    hosts = [
        entry
        for hostname in hostnames
        for entry in (hostname, f"{hostname}:*")
    ]
    origins = [f"https://{hostname}" for hostname in hostnames]
    return TransportSecuritySettings(
        allowed_hosts=hosts + ["127.0.0.1:*", "localhost:*"],
        allowed_origins=origins
        + [
            "http://127.0.0.1:*",
            "http://localhost:*",
            "https://gemini.google.com",
        ],
    )


def health_endpoint(ctx: AppContext) -> Callable:
    """The ``GET /healthz`` endpoint for *ctx*.

    ``ok``/``version``/``connect`` are always safe to show; the
    workspace roots only in local mode — a remote client must not learn
    where the owner's files live.
    """

    async def health(request: Request) -> JSONResponse:
        cfg = ctx.config
        return JSONResponse(
            {
                "ok": True,
                "version": version(),
                "connect": cfg.connect,
                "workspace": list(cfg.workspace) if cfg.connect == "local" else None,
            }
        )

    return health


def _is_direct_loopback(request: Request) -> bool:
    """True only for direct local loopback callers (never tunneled/proxied public requests)."""
    if any(
        h in request.headers
        for h in ("x-forwarded-for", "x-real-ip", "cf-connecting-ip", "forwarded")
    ):
        return False
    client_host = request.client.host if request.client else ""
    if client_host not in ("127.0.0.1", "::1", "testclient"):
        return False
    raw_host = (request.headers.get("host") or "").strip().lower()
    if raw_host.startswith("["):
        host_only = raw_host.split("]", 1)[0] + "]"
    else:
        host_only = raw_host.split(":", 1)[0]
    if host_only == "testserver":
        return client_host == "testclient"
    return host_only in ("127.0.0.1", "localhost", "[::1]", "::1")


def _parse_cdp_url_param(raw_url: Any, raw_port: Any) -> str | None:
    if raw_url is not None and str(raw_url).strip():
        return str(raw_url).strip()
    if raw_port is not None and str(raw_port).strip():
        port_val = int(str(raw_port).strip())
        if not 1 <= port_val <= 65535:
            raise ValueError("port out of range")
        return f"http://127.0.0.1:{port_val}"
    return None


def cdp_queue_routes() -> list[Route]:
    """Loopback-only FIFO CDP browser queue endpoints for external local scripts."""
    from gwb.tools import browser_tools

    async def status_ep(request: Request) -> JSONResponse:
        if not _is_direct_loopback(request):
            return JSONResponse({"ok": False, "error": "loopback_only"}, status_code=403)
        try:
            cdp_url = _parse_cdp_url_param(
                request.query_params.get("cdpUrl") or request.query_params.get("cdp_url"),
                request.query_params.get("port"),
            )
        except (TypeError, ValueError):
            return JSONResponse({"ok": False, "error": "invalid_params"}, status_code=400)
        if cdp_url is not None:
            return JSONResponse(browser_tools.cdp_queue_status(cdp_url=cdp_url))
        return JSONResponse(browser_tools.cdp_queue_status())

    async def acquire_ep(request: Request) -> JSONResponse:
        if not _is_direct_loopback(request):
            return JSONResponse({"ok": False, "error": "loopback_only"}, status_code=403)
        body: dict[str, Any] = {}
        try:
            raw = await request.body()
            if raw:
                parsed = await request.json()
                if isinstance(parsed, dict):
                    body = parsed
        except Exception:
            return JSONResponse({"ok": False, "error": "invalid_json"}, status_code=400)
        owner = str(body.get("owner") or "external")
        try:
            ttl = max(5.0, min(300.0, float(body.get("ttlSec", browser_tools.CDP_LEASE_DEFAULT_S))))
            wait_s = max(0.5, min(300.0, float(body.get("waitTimeoutSec", 120.0))))
            cdp_url = _parse_cdp_url_param(body.get("cdpUrl") or body.get("cdp_url"), body.get("port"))
        except (TypeError, ValueError):
            return JSONResponse({"ok": False, "error": "invalid_params"}, status_code=400)
        try:
            kwargs: dict[str, Any] = {"owner": owner, "ttl_s": ttl, "wait_timeout_s": wait_s}
            if cdp_url is not None:
                kwargs["cdp_url"] = cdp_url
            res = await browser_tools.acquire_cdp_lease(**kwargs)
            return JSONResponse(res)
        except TimeoutError:
            return JSONResponse({"ok": False, "error": "cdp_queue_timeout"}, status_code=408)

    async def release_ep(request: Request) -> JSONResponse:
        if not _is_direct_loopback(request):
            return JSONResponse({"ok": False, "error": "loopback_only"}, status_code=403)
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"ok": False, "error": "invalid_json"}, status_code=400)
        ticket = str(body.get("ticket") or "") if isinstance(body, dict) else ""
        try:
            cdp_url = (
                _parse_cdp_url_param(body.get("cdpUrl") or body.get("cdp_url"), body.get("port"))
                if isinstance(body, dict)
                else None
            )
        except (TypeError, ValueError):
            return JSONResponse({"ok": False, "error": "invalid_params"}, status_code=400)
        return JSONResponse(await browser_tools.release_cdp_lease(ticket, cdp_url=cdp_url))

    return [
        Route("/cdp-queue/status", status_ep, methods=["GET"]),
        Route("/cdp-queue/acquire", acquire_ep, methods=["POST"]),
        Route("/cdp-queue/release", release_ep, methods=["POST"]),
    ]


class _RequireAnyScopeMiddleware(RequireAuthMiddleware):
    """Require at least one of *allowed_scopes* on the bearer token."""

    async def __call__(self, scope, receive, send) -> None:
        auth_user = scope.get("user")
        if not isinstance(auth_user, AuthenticatedUser):
            await self._send_auth_error(
                send,
                status_code=401,
                error="invalid_token",
                description="Authentication required",
            )
            return
        auth_credentials = scope.get("auth")
        token_scopes = set(auth_credentials.scopes) if auth_credentials else set()
        if not any(s in token_scopes for s in self.required_scopes):
            await self._send_auth_error(
                send,
                status_code=403,
                error="insufficient_scope",
                description=f"Required one of scopes: {', '.join(self.required_scopes)}",
            )
            return
        await self.app(scope, receive, send)


class _DrainBodyMiddleware:
    """Drain small unconsumed HTTP bodies before sending >=400 responses so Keep-Alive stays clean."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict, receive: Callable, send: Callable) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        body_done = False

        async def wrapped_receive() -> dict:
            nonlocal body_done
            msg = await receive()
            mtype = msg.get("type")
            if mtype == "http.disconnect" or (
                mtype == "http.request" and not msg.get("more_body", False)
            ):
                body_done = True
            return msg

        async def wrapped_send(message: dict) -> None:
            nonlocal body_done
            if (
                message.get("type") == "http.response.start"
                and int(message.get("status", 200)) >= 400
                and not body_done
            ):
                drained = 0
                try:
                    while not body_done and drained <= 65536:
                        msg = await asyncio.wait_for(wrapped_receive(), timeout=0.5)
                        if msg.get("type") == "http.request":
                            drained += len(msg.get("body") or b"")
                except Exception:
                    pass
                if not body_done or drained > 65536:
                    headers = list(message.get("headers") or [])
                    headers.append((b"connection", b"close"))
                    message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, wrapped_receive, wrapped_send)


class _ResumableSessionManager(StreamableHTTPSessionManager):
    """Auto-resume valid Mcp-Session-Id after server restart or idle eviction instead of 404."""

    async def _handle_stateful_request(
        self, scope: dict, receive: Callable, send: Callable
    ) -> None:
        request = Request(scope, receive)
        sid = request.headers.get(MCP_SESSION_ID_HEADER)
        if (
            sid is None
            or sid in self._server_instances
            or not SESSION_ID_PATTERN.fullmatch(sid)
        ):
            await super()._handle_stateful_request(scope, receive, send)
            return

        if request.method == "DELETE":
            resp = JSONResponse({"ok": True}, status_code=200)
            await resp(scope, receive, send)
            return

        if request.method not in ("POST", "GET"):
            await super()._handle_stateful_request(scope, receive, send)
            return

        user = scope.get("user")
        requestor = (
            authorization_context(user) if isinstance(user, AuthenticatedUser) else None
        )
        async with self._session_creation_lock:
            if sid not in self._server_instances:
                if (
                    self.max_sessions is not None
                    and len(self._server_instances) >= self.max_sessions
                ):
                    resp = JSONResponse(
                        {
                            "jsonrpc": "2.0",
                            "id": None,
                            "error": {"code": -32603, "message": "Too many open sessions"},
                        },
                        status_code=503,
                    )
                    await resp(scope, receive, send)
                    return

                http_transport = StreamableHTTPServerTransport(
                    mcp_session_id=sid,
                    is_json_response_enabled=self.json_response,
                    event_store=self.event_store,
                    security_settings=self.security_settings,
                    retry_interval=self.retry_interval,
                    idle_timeout=self.session_idle_timeout,
                )
                if requestor is not None:
                    self._session_owners[sid] = requestor
                self._server_instances[sid] = http_transport

                async def run_resumed(
                    *, task_status: TaskStatus[None] = anyio.TASK_STATUS_IGNORED
                ) -> None:
                    async with http_transport.connect() as streams:
                        read_stream, write_stream = streams
                        task_status.started()
                        try:
                            idle_scope = http_transport.idle_scope
                            if idle_scope is None:
                                idle_scope = anyio.CancelScope()
                            with idle_scope:
                                conn_dispatcher: JSONRPCDispatcher[Any] = JSONRPCDispatcher(
                                    read_stream,
                                    write_stream,
                                    inline_methods=frozenset({"initialize"}),
                                )
                                conn = Connection.for_loop(conn_dispatcher, session_id=sid)
                                conn.initialized.set()
                                await serve_connection(
                                    self.app,
                                    conn_dispatcher,
                                    connection=conn,
                                    lifespan_state=self._lifespan_state,
                                )
                        except Exception:
                            logging.getLogger(__name__).exception(
                                "Resumed session %s crashed", sid
                            )
                        finally:
                            await self._discard_session(sid, http_transport)

                assert self._task_group is not None
                await self._task_group.start(run_resumed)

        await super()._handle_stateful_request(scope, receive, send)


def build_http_app(
    ctx: AppContext,
    cfg: Config,
    *,
    issuer_url: str | None = None,
    token_verifier=None,
    provider=None,
    hostnames: list[str] | None = None,
    extra_routes: list | None = None,
) -> Starlette:
    """The Streamable HTTP Starlette app serving *ctx*'s tools.

    ``/healthz`` plus *extra_routes* (the ``/web`` console and the OAuth
    consent page) ride along as custom routes on the same app.

    Local mode passes neither ``provider`` nor ``issuer_url``: the SDK
    serves ``/mcp`` and ``/mcp/readonly`` unauthenticated.
    Remote modes pass both, and the full OAuth 2.1 authorization server
    mounts around ``/mcp`` (requiring ``gemini-win-bridge``) and
    ``/mcp/readonly`` (accepting ``server:read`` or ``gemini-win-bridge``).
    """
    server, dispatcher = build_server(ctx)
    ro_server, _ = build_server(ctx, readonly=True)
    security = allowed_hosts_for(cfg, hostnames or [])
    ro_session_manager = _ResumableSessionManager(
        app=ro_server,
        json_response=False,
        stateless=False,
        security_settings=security,
        session_idle_timeout=1800,
    )
    ro_asgi = StreamableHTTPASGIApp(ro_session_manager)

    routes = [Route("/healthz", health_endpoint(ctx), methods=["GET"]), *cdp_queue_routes()]
    routes += extra_routes or []
    auth = None
    issuer = issuer_url.rstrip("/") if issuer_url else None
    if provider is not None and issuer:
        if token_verifier is None:
            token_verifier = BridgeTokenVerifier(provider)
        auth = AuthSettings(
            issuer_url=issuer,
            resource_server_url=f"{issuer}/mcp",
            required_scopes=[SCOPE],
            validate_token_resource=False,
            client_registration_options=ClientRegistrationOptions(
                enabled=True,
                valid_scopes=[SCOPE, READONLY_SCOPE],
                default_scopes=[SCOPE],
            ),
            # Without this the /revoke endpoint never mounts, and the
            # brief's revocation scenario would 404.
            revocation_options=RevocationOptions(enabled=True),
        )
    if token_verifier is not None:
        ro_meta = (
            build_resource_metadata_url(f"{issuer}/mcp/readonly")
            if issuer
            else None
        )
        routes.append(
            Route(
                "/mcp/readonly",
                endpoint=_RequireAnyScopeMiddleware(
                    ro_asgi, [READONLY_SCOPE, SCOPE], ro_meta
                ),
            )
        )
        if issuer:
            routes.extend(
                create_protected_resource_routes(
                    resource_url=f"{issuer}/mcp/readonly",
                    authorization_servers=[issuer],
                    scopes_supported=[READONLY_SCOPE],
                )
            )
    else:
        routes.append(Route("/mcp/readonly", endpoint=ro_asgi))

    app = server.streamable_http_app(
        host=cfg.bind_host(),
        transport_security=security,
        auth=auth,
        token_verifier=token_verifier,
        auth_server_provider=provider,
        custom_starlette_routes=routes,
        session_idle_timeout=1800,
    )
    main_session_manager = _ResumableSessionManager(
        app=server,
        json_response=False,
        stateless=False,
        security_settings=security,
        session_idle_timeout=1800,
    )
    server._session_manager = main_session_manager
    bound_mcp = False
    for route in app.routes:
        if getattr(route, "path", None) == "/mcp":
            ep = getattr(route, "endpoint", None)
            if hasattr(ep, "session_manager"):
                ep.session_manager = main_session_manager
                bound_mcp = True
            elif hasattr(ep, "app") and hasattr(ep.app, "session_manager"):
                ep.app.session_manager = main_session_manager
                bound_mcp = True
    if not bound_mcp:
        raise RuntimeError("Failed to bind /mcp route to main_session_manager")

    @contextlib.asynccontextmanager
    async def _combined_lifespan(starlette_app):
        async with contextlib.AsyncExitStack() as stack:
            await stack.enter_async_context(main_session_manager.run())
            await stack.enter_async_context(ro_session_manager.run())
            dispatcher.resume_pending_auto_continue()
            yield

    app.router.lifespan_context = _combined_lifespan
    app.add_middleware(_DrainBodyMiddleware)
    return app


async def serve_http(
    app: Starlette, cfg: Config, port: int, on_listening: Callable[[int], None]
) -> None:
    """Run uvicorn for *app* until Ctrl+C, on the main asyncio loop.

    ``server.run()`` (the sync wrapper around ``serve()``) runs in a
    background thread (uvicorn's signal capture no-ops off the main
    thread, so it never fights the CLI for the console); the main
    coroutine waits for the ``started`` flag with
    short awaits — a 10 s budget, ``RuntimeError`` past it — fires
    ``on_listening(port)``, then joins the thread through a poll loop
    instead of a blocking join.  That keeps the event loop schedulable,
    which is what makes the first Ctrl+C arrive as a task cancellation
    the asyncio runner can deliver; both it and a raw
    ``KeyboardInterrupt`` (second Ctrl+C) ask uvicorn to exit and give
    it a bounded ``join(5)``, so cleanup in the caller's ``finally``
    always runs.
    """
    config = uvicorn.Config(
        app, host=cfg.bind_host(), port=port, log_level="warning", access_log=False
    )
    server = uvicorn.Server(config)
    # server.run() is the sync wrapper around the serve() coroutine, and
    # uvicorn's auto loop factory gives Windows a Proactor loop — what
    # run_command's subprocess spawning needs.
    thread = threading.Thread(target=server.run, name="gwb-uvicorn", daemon=True)
    thread.start()
    # One guard around the whole lifetime — startup poll included — so
    # an interrupt at any await point still asks uvicorn to exit
    # instead of leaving a serving daemon thread behind.
    try:
        deadline = time.monotonic() + _START_TIMEOUT_S
        while not server.started:
            if not thread.is_alive():
                raise RuntimeError(f"the server thread died before port {port} was up")
            if time.monotonic() > deadline:
                server.should_exit = True
                raise RuntimeError(
                    f"the server did not start within {int(_START_TIMEOUT_S)} s"
                )
            await asyncio.sleep(_START_POLL_S)
        on_listening(port)
        while thread.is_alive():
            await asyncio.sleep(_JOIN_POLL_S)
    except (asyncio.CancelledError, KeyboardInterrupt):
        # Ctrl+C: ask uvicorn to exit and give it a bounded join so the
        # caller's finally-block cleanup still happens.
        server.should_exit = True
        thread.join(_SHUTDOWN_JOIN_S)
