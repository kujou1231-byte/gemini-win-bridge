"""Tests for web_fetch SSRF protection, SaveTo confinement/claims, and HTML extraction."""

from __future__ import annotations

import http.server
import threading
from pathlib import Path

from gwb.config import Config
from gwb.context import AppContext
from gwb.files.access import PathGuard
from gwb.runtime.audit import AuditLog
from gwb.runtime.session import SessionStore
from gwb.security.approvals import Approvals
from gwb.tools.dispatcher import Dispatcher, HANDLERS


def _ctx(
    ws: Path,
    tmp_path: Path,
    *,
    connect: str = "local",
    listen_port: int = 7676,
    confinement: str = "open",
) -> AppContext:
    store = SessionStore(7200)
    ctx = AppContext(
        config=Config(
            connect=connect,
            listen_port=listen_port,
            workspace=[str(ws), str(tmp_path / "ws2")],
            language="zh",
        ),
        guard=PathGuard([str(ws), str(tmp_path / "ws2")], [str(tmp_path / "cfg")]),
        sessions=store,
        audit=AuditLog(200),
        approvals=Approvals(),
        lang="zh",
    )
    sess = ctx.session()
    sess.confinement = confinement
    sess.bound_root = str(ws)
    return ctx


async def test_web_fetch_html_extract_and_saveto_confinement_and_claim(ws, tmp_path):
    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/redir":
                self.send_response(302)
                self.send_header("Location", "http://127.0.0.1:9222/json/list")
                self.end_headers()
                return
            body = b"<html><head><style>body{}</style></head><body><h1>Hello</h1><script>x=1</script><p>World</p></body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        ctx = _ctx(ws, tmp_path, connect="local", confinement="write_fence")
        disp = Dispatcher(ctx, HANDLERS)

        saved = ws / "sub" / "page.html"
        blocks, err = await disp.call(
            "web_fetch", {"Url": f"http://127.0.0.1:{port}/", "SaveTo": str(saved)}
        )
        assert not err, blocks[0]["text"]
        assert "Hello" in blocks[0]["text"] and "World" in blocks[0]["text"]
        assert "x=1" not in blocks[0]["text"]
        assert saved.is_file() and b"<h1>Hello</h1>" in saved.read_bytes()
        assert ctx.session().claims.conflict(str(saved))

        # Redirect to internal CDP port 9222 must be rejected even in local mode
        blocks, err = await disp.call("web_fetch", {"Url": f"http://127.0.0.1:{port}/redir"})
        assert err
        assert "9222" in blocks[0]["text"]

        # SaveTo outside write_fence confinement must be rejected
        ws2 = tmp_path / "ws2"
        ws2.mkdir(parents=True, exist_ok=True)
        outside = ws2 / "escape.txt"
        blocks, err = await disp.call(
            "web_fetch", {"Url": f"http://127.0.0.1:{port}/", "SaveTo": str(outside)}
        )
        assert err
        assert "confinement" in blocks[0]["text"].lower()
        assert not outside.exists()

        # Overlapping workspace claim must block SaveTo
        other_ws = tmp_path / "other_ws"
        other_ws.mkdir()
        ctx.sessions.workspace_claims.claim(str(other_ws), str(saved), "other_sid")
        blocks, err = await disp.call(
            "web_fetch", {"Url": f"http://127.0.0.1:{port}/", "SaveTo": str(saved)}
        )
        assert err
        assert "claim conflict" in blocks[0]["text"].lower()
    finally:
        srv.shutdown()
        srv.server_close()


async def test_web_fetch_blocks_internal_ports_and_non_public_in_remote_mode(ws, tmp_path):
    local_disp = Dispatcher(_ctx(ws, tmp_path, connect="local", listen_port=7676), HANDLERS)
    for port in (9222, 9223, 7676):
        blocks, err = await local_disp.call("web_fetch", {"Url": f"http://127.0.0.1:{port}/"})
        assert err
        assert "refuses" in blocks[0]["text"].lower()

    remote_disp = Dispatcher(_ctx(ws, tmp_path, connect="tailscale", listen_port=7676), HANDLERS)
    for bad_url in (
        "http://127.0.0.1:8080/",
        "http://localhost:8080/",
        "http://[::ffff:127.0.0.1]:8080/",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/status",
    ):
        blocks, err = await remote_disp.call("web_fetch", {"Url": bad_url})
        assert err, bad_url
        assert "refuses" in blocks[0]["text"].lower()
