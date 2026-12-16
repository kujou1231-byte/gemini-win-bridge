"""Tunnel scenarios with fake binaries (no real tailscale/cloudflared).

The fakes are ``.cmd`` wrappers around little Python scripts in a
temp directory prepended to PATH — exactly the shape the real tools
have from ``resolve_binary``'s point of view: ``shutil.which`` finds
them through PATHEXT, and gwb hands the resolved path straight to
``subprocess``.  Every invocation is logged to ``calls.txt`` so the
command *order* is part of the contract (status → stale off → funnel
up → off again on stop), and the failure modes are driven by
environment variables the child inherits.
"""

from __future__ import annotations

import json
import os
import socket
import sys
import time

import pytest

from gwb import cli as cli_module
from gwb.cli import main
from gwb.config import Config
from gwb.i18n import t
from gwb.single_instance import is_pid_alive
from gwb.tunnels.base import TunnelError, hostname_of
from gwb.tunnels.cloudflare import start_cloudflare
from gwb.tunnels.manager import funnel_off_for, start_tunnel
from gwb.tunnels.tailscale import start_tailscale

#: Distinctive error the fake cloudflared prints before dying.
_CF_ERROR = "cloudflared fake failure: tunnel setup failed"

_FAKE_TAILSCALE = '''\
"""A fake tailscale CLI: dispatches subcommands, logs to calls.txt."""
import os
import sys

argv = sys.argv[1:]
log = os.path.join(os.path.dirname(os.path.abspath(__file__)), "calls.txt")
with open(log, "a", encoding="utf-8") as fh:
    fh.write(" ".join(argv) + "\\n")

if argv[:1] == ["status"]:
    if os.environ.get("FAKE_TS_LOGGED_OUT"):
        sys.stderr.write("tailscaled is not running\\n")
        sys.exit(1)
    sys.stdout.write(
        '{"Self": {"DNSName": "box.tail1234.ts.net."}, '
        '"BackendState": "Running"}'
    )
    sys.exit(0)
if argv[:1] == ["funnel"]:
    # FAKE_TS_FUNNEL_FAIL fails every funnel subcommand: the swallowed
    # "off" only records, while the start that follows is the failure
    # serve has to report to the user.
    if os.environ.get("FAKE_TS_FUNNEL_FAIL"):
        sys.stderr.write("funnel: cannot enable funnel (fake)\\n")
        sys.exit(1)
    sys.exit(0)
sys.exit(2)
'''

_FAKE_CLOUDFLARED = '''\
"""A fake cloudflared: prints its URL, then stays up until killed."""
import os
import sys
import time

argv = sys.argv[1:]
log = os.path.join(os.path.dirname(os.path.abspath(__file__)), "calls.txt")
with open(log, "a", encoding="utf-8") as fh:
    fh.write(" ".join(argv) + "\\n")

if os.environ.get("FAKE_CF_FAIL"):
    sys.stderr.write("cloudflared fake failure: tunnel setup failed\\n")
    sys.exit(1)
print("INFO cloudflared starting", file=sys.stderr, flush=True)
print("INFO config loaded from flags", file=sys.stderr, flush=True)
print("| https://abc-def.trycloudflare.com |", file=sys.stderr, flush=True)
time.sleep(600)
'''


@pytest.fixture
def fake_bin(tmp_path, monkeypatch):
    """Fake tailscale/cloudflared on PATH; the calls land in calls.txt.

    System32 stays on PATH so the tree kill (taskkill) and the ``.cmd``
    host (cmd.exe via %ComSpec%) keep working with the fake tools in
    front.
    """
    d = tmp_path / "bin"
    d.mkdir()
    (d / "fake_tailscale.py").write_text(_FAKE_TAILSCALE, encoding="utf-8")
    (d / "fake_cloudflared.py").write_text(_FAKE_CLOUDFLARED, encoding="utf-8")
    for name, script in (
        ("tailscale", "fake_tailscale"),
        ("cloudflared", "fake_cloudflared"),
    ):
        # The trailing hard ``exit`` carries the script's exit code
        # out of the .cmd even on machines whose cmd.exe AutoRun hook
        # (fnm and friends) fails under a trimmed PATH — without it a
        # success (0) can surface as 1 and every "ready" check breaks.
        (d / f"{name}.cmd").write_text(
            f'@"{sys.executable}" "%~dp0\\{script}.py" %*\r\n'
            "@exit %ERRORLEVEL%\r\n",
            encoding="mbcs" if sys.platform == "win32" else "utf-8",
        )
    monkeypatch.setenv(
        "PATH", str(d) + os.pathsep + os.environ["SystemRoot"] + r"\System32"
    )
    return d


def _drop_bins(monkeypatch) -> None:
    """PATH with no tailscale/cloudflared anywhere: System32 only."""
    monkeypatch.setenv("PATH", os.environ["SystemRoot"] + r"\System32")


def _calls(fake_bin) -> list[str]:
    """The logged command lines, in order."""
    path = fake_bin / "calls.txt"
    if not path.exists():
        return []
    return [
        line
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


# --- the manager: local / public / provider choice ------------------------------


async def test_start_tunnel_local_is_none():
    assert await start_tunnel(Config(connect="local"), 7676) is None


async def test_start_tunnel_public_is_static():
    tunnel = await start_tunnel(
        Config(connect="public", public_base_url="https://x.example"), 7676
    )
    assert tunnel.url == "https://x.example/mcp"
    assert tunnel.hostname == "x.example"
    tunnel.stop()  # a configured reverse proxy: nothing to stop


def test_hostname_of():
    assert hostname_of("https://a.b.ts.net/mcp") == "a.b.ts.net"


# --- tailscale funnel ------------------------------------------------------------


async def test_start_tailscale_success(fake_bin):
    tunnel = await start_tailscale(7676)
    assert tunnel.url == "https://box.tail1234.ts.net/mcp"
    assert tunnel.hostname == "box.tail1234.ts.net"
    assert _calls(fake_bin) == [
        "status --json",
        "funnel off",  # the stale-funnel teardown comes first
        "funnel --bg --yes 7676",
    ]
    tunnel.stop()
    assert _calls(fake_bin) == [
        "status --json",
        "funnel off",
        "funnel --bg --yes 7676",
        "funnel off",
    ]


async def test_start_tailscale_not_logged_in(fake_bin, monkeypatch):
    monkeypatch.setenv("FAKE_TS_LOGGED_OUT", "1")
    with pytest.raises(TunnelError) as caught:
        await start_tailscale(7676)
    assert "tailscale up" in caught.value.hint


async def test_start_tailscale_funnel_failed(fake_bin, monkeypatch):
    monkeypatch.setenv("FAKE_TS_FUNNEL_FAIL", "1")
    with pytest.raises(TunnelError) as caught:
        await start_tailscale(7676)
    assert "funnel" in caught.value.message
    assert caught.value.hint


async def test_start_tailscale_missing_binary(monkeypatch):
    _drop_bins(monkeypatch)
    with pytest.raises(TunnelError) as caught:
        await start_tailscale(7676)
    assert caught.value.hint == "winget install Tailscale.Tailscale"


# --- cloudflare quick tunnel ------------------------------------------------------


async def test_start_cloudflare_success(fake_bin):
    tunnel = await start_cloudflare(7676)
    try:
        assert tunnel.url == "https://abc-def.trycloudflare.com/mcp"
        assert tunnel.hostname == "abc-def.trycloudflare.com"
    finally:
        tunnel.stop()
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if tunnel.proc.poll() is not None and not is_pid_alive(tunnel.proc.pid):
            break
        time.sleep(0.05)
    else:
        pytest.fail("cloudflared was still alive 5 s after stop()")
    assert tunnel.proc.poll() is not None
    assert not is_pid_alive(tunnel.proc.pid)


async def test_start_cloudflare_dies_before_url(fake_bin, monkeypatch):
    monkeypatch.setenv("FAKE_CF_FAIL", "1")
    with pytest.raises(TunnelError) as caught:
        await start_cloudflare(7676)
    assert _CF_ERROR in caught.value.message
    assert caught.value.hint == "winget install Cloudflare.cloudflared"


async def test_start_cloudflare_missing_binary(monkeypatch):
    _drop_bins(monkeypatch)
    with pytest.raises(TunnelError) as caught:
        await start_cloudflare(7676)
    assert caught.value.hint == "winget install Cloudflare.cloudflared"


# --- the gwb stop fallback --------------------------------------------------------


async def test_funnel_off_for_tailscale(fake_bin):
    funnel_off_for(Config(connect="tailscale"))
    assert _calls(fake_bin) == ["funnel off"]


async def test_funnel_off_for_local_runs_nothing(fake_bin):
    funnel_off_for(Config(connect="local"))
    assert _calls(fake_bin) == []
    assert not (fake_bin / "calls.txt").exists()


# --- the serve lifecycle around the tunnel (Task 27 fix round 1) -------------------


class _Boom(Exception):
    """The unexpected app-construction failure the review probed."""


def _free_port() -> int:
    """A bindable loopback port (test_serve_e2e's helper shape)."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _write_config(cfg_dir, ws, port, connect, **extra) -> None:
    """A deterministic config.json for an in-process serve."""
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "config.json").write_text(
        json.dumps(
            {
                "connect": connect,
                "listenPort": port,
                "workspace": [str(ws)],
                "language": "en",
                "shell": "git-bash",
                **extra,
            }
        ),
        encoding="utf-8",
    )


def test_serve_construction_failure_cleans_pid_and_tunnel(
    ws, tmp_path, monkeypatch, fake_bin
):
    """Review (Important): an exception between start_tunnel success and
    the serve try — here build_http_app failing — used to escape
    cmd_serve with server.pid still on disk and an orphaned cloudflared
    child still alive holding a live trycloudflare URL.  The pid record
    and everything built after it now share the serve's own
    try/finally, so the exception escapes nonzero with the pid file
    cleared and the cloudflared child reaped.
    """
    cfg_dir = tmp_path / "cfg"
    monkeypatch.setenv("GWB_CONFIG_DIR", str(cfg_dir))
    port = _free_port()
    _write_config(cfg_dir, ws, port, "cloudflare")

    # Spy on start_tunnel so the tunnel serve started — and the child
    # behind it — stays knowable after serve has forgotten it.
    started: list = []
    real_start_tunnel = cli_module.start_tunnel

    async def spy_start_tunnel(cfg, port):
        tunnel = await real_start_tunnel(cfg, port)
        if tunnel is not None:
            started.append(tunnel)
        return tunnel

    def boom(*args, **kwargs):
        raise _Boom("app construction failed")

    monkeypatch.setattr(cli_module, "start_tunnel", spy_start_tunnel)
    monkeypatch.setattr(cli_module, "build_http_app", boom)

    with pytest.raises(_Boom):
        main(["serve"])

    # The tunnel really was up before the construction failed.
    assert len(started) == 1
    tunnel = started[0]
    assert tunnel.url == "https://abc-def.trycloudflare.com/mcp"
    assert any(line.startswith("tunnel --url") for line in _calls(fake_bin))
    # The escaped exception leaves no pid record behind...
    assert not (cfg_dir / "server.pid").exists()
    # ...and no orphaned cloudflared still holding that URL.
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if tunnel.proc.poll() is not None and not is_pid_alive(tunnel.proc.pid):
            break
        time.sleep(0.05)
    else:
        pytest.fail("cloudflared was still alive after serve failed")
    assert tunnel.proc.poll() is not None
    assert not is_pid_alive(tunnel.proc.pid)


@pytest.mark.parametrize("connect", ["cloudflare", "public"])
def test_serve_no_tunnel_skips_start_and_serves_loopback(
    ws, tmp_path, monkeypatch, fake_bin, capsys, connect
):
    """``--no-tunnel`` was a dead flag; it now skips start_tunnel
    entirely (a cloudflared that exists is never even asked to run),
    tells a remote mode once (serve.tunnel_disabled), and builds the
    local-shape app: no issuer, no OAuth provider, no hostnames — and
    a loopback bind even in public mode, whose configured bind is
    every interface.
    """
    cfg_dir = tmp_path / "cfg"
    monkeypatch.setenv("GWB_CONFIG_DIR", str(cfg_dir))
    _write_config(
        cfg_dir, ws, _free_port(), connect, publicBaseUrl="https://x.example"
    )

    built: list = []
    served: list = []

    def spy_build_http_app(ctx, cfg, **kwargs):
        built.append(kwargs)
        return object()

    async def fake_serve_http(app, cfg, port, on_listening):
        served.append((app, cfg, port))

    monkeypatch.setattr(cli_module, "build_http_app", spy_build_http_app)
    monkeypatch.setattr(cli_module, "serve_http", fake_serve_http)

    assert main(["serve", "--no-tunnel"]) == 0

    # No tunnel binary was ever asked to run.
    assert not (fake_bin / "calls.txt").exists()
    # The remote mode was told, once, in its configured language.
    assert t("serve.tunnel_disabled", "en") in capsys.readouterr().err
    # The app is the local shape: nothing public about it, but the
    # /web console still rides along.
    assert len(built) == 1
    assert built[0]["issuer_url"] is None
    assert built[0]["provider"] is None
    assert built[0]["hostnames"] == []
    assert built[0]["extra_routes"]
    # The serve itself ran once on the loopback bind, and the finally
    # cleared the pid record it had written.
    assert len(served) == 1
    assert served[0][1].bind_host() == "127.0.0.1"
    assert not (cfg_dir / "server.pid").exists()
