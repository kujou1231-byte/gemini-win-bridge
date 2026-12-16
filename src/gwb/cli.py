"""The ``gwb`` command line (design §5.11).

main() is the console entry point.  Everything that runs without the
server process lives here: init/config/doctor/password/url/status/stop
plus the single-instance pid file.  ``serve`` is the full local and
remote lifecycle — tunnel included (Task 27) — and ``stdio`` speaks
the line protocol; the Textual wizard and main screen (Task 28) hang
off ``setup`` and the no-argument entry via gwb.tui.runner.  A
``--code-mode-worker`` first argument jumps straight into the Code
Mode worker before any argument parsing: the frozen build re-execs
itself that way (gwb.codemode.manager), and nothing else may touch
stdio first.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path

from gwb.auth import owner
from gwb.auth.provider import BridgeProvider
from gwb.commands.terminate import terminate_all
from gwb.config import (
    JSON_KEYS,
    Config,
    ConfigError,
    config_dir,
    config_path,
    load_config,
    parse_config,
    save_config,
    set_config_value,
)
from gwb.constants import SHELLS
from gwb.context import make_context
from gwb.doctor import format_report, run_doctor
from gwb.files.access import validate_workspace_root
from gwb.files.paths import resolve_real
from gwb.i18n import t
from gwb.web.notify import ensure_app_id, notify_message
from gwb.server.http_app import build_http_app, pick_port, serve_http
from gwb.server.stdio_app import run_stdio
from gwb.single_instance import clear_pid, is_pid_alive, read_pid, stop_process, write_pid
from gwb.tunnels.base import TunnelError
from gwb.tunnels.manager import funnel_off_for, start_tunnel
from gwb.web.cookies import new_csrf_secret
from gwb.web.oauth_pages import oauth_routes
from gwb.web.pages import web_routes
from gwb.web.throttle import LoginThrottle

#: The single-instance record, next to config.json in the config dir.
_PID_FILE = "server.pid"

#: Hint printed with cli.no_config when stdin is not a TTY.
_INIT_USAGE = (
    "usage: gwb init [--workspace DIR] ... "
    "[--connect local|tailscale|cloudflare|public] [--port N] "
    "[--language en|zh] [--shell git-bash|powershell|cmd] [--yes]"
)


def main(argv: list[str] | None = None) -> int:
    """CLI entry point; returns the process exit code."""
    args = list(sys.argv[1:]) if argv is None else list(argv)
    if args and args[0] == "--code-mode-worker":
        # Frozen worker re-exec (gwb.codemode.manager): the worker owns
        # stdio from here on, so no other argument is even looked at.
        from gwb.codemode import worker

        worker.run()  # always SystemExits with the worker's exit code
        return 0
    if sys.platform == "win32":
        for stream in (sys.stdout, sys.stderr):
            reconfigure = getattr(stream, "reconfigure", None)
            if callable(reconfigure) and not getattr(stream, "isatty", lambda: False)():
                reconfigure(encoding="utf-8", errors="replace")
    parser = build_parser()
    ns = parser.parse_args(args)
    if not args:
        return _no_arguments(parser)
    return ns.func(ns)


def build_parser() -> argparse.ArgumentParser:
    """The gwb argument parser (prog="gwb"), one subcommand per table row."""
    parser = argparse.ArgumentParser(
        prog="gwb",
        description="gemini-win-bridge: Windows-native MCP bridge for Gemini.",
    )
    sub = parser.add_subparsers(dest="cmd", metavar="COMMAND")

    p = sub.add_parser("init", help="write config.json and print registration steps")
    p.add_argument("--workspace", action="append", metavar="DIR",
                   help="workspace root (repeatable)")
    p.add_argument("--connect", choices=("local", "tailscale", "cloudflare", "public"))
    p.add_argument("--port", type=int, metavar="N")
    p.add_argument("--language", choices=("en", "zh"))
    p.add_argument("--shell", choices=SHELLS)
    p.add_argument("--yes", action="store_true",
                   help="overwrite an existing config.json without asking")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("config", help="show, locate or change config.json")
    csub = p.add_subparsers(dest="config_cmd", metavar="ACTION", required=True)
    csub.add_parser("show", help="print config.json").set_defaults(func=cmd_config)
    csub.add_parser("path", help="print the config.json path").set_defaults(func=cmd_config)
    ps = csub.add_parser("set", help="set one key=value pair")
    ps.add_argument("pair", metavar="key=value")
    ps.add_argument("--yes", action="store_true", help="confirm risky setting changes (e.g. permissionMode=turbo)")
    ps.set_defaults(func=cmd_config)

    p = sub.add_parser("doctor", help="run the health checks")
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser("password", help="generate or set the owner password")
    p.add_argument("--set", dest="set_value", metavar="VALUE",
                   help="use VALUE as the new owner password")
    p.set_defaults(func=cmd_password)

    p = sub.add_parser("url", help="print the MCP URL for the configured mode")
    p.set_defaults(func=cmd_url)

    p = sub.add_parser("status", help="report the running server")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("stop", help="stop the running server")
    p.set_defaults(func=cmd_stop)

    p = sub.add_parser(
        "stop-writes", help="enable global emergency read-only stop"
    )
    p.set_defaults(func=cmd_stop_writes)

    p = sub.add_parser(
        "resume-writes", help="disable global emergency read-only stop"
    )
    p.set_defaults(func=cmd_resume_writes)

    p = sub.add_parser("serve", help="start the MCP server (local or tunneled)")
    p.add_argument("--port", type=int, metavar="N")
    p.add_argument(
        "--no-tunnel",
        action="store_true",
        help="skip the tunnel and serve loopback only (the escape hatch "
        "for a broken tailscale/cloudflared install)",
    )
    p.set_defaults(func=cmd_serve)

    p = sub.add_parser("stdio", help="run the MCP server on stdio")
    p.set_defaults(func=cmd_stdio)

    p = sub.add_parser("setup", help="interactive setup wizard (Task 28)")
    p.set_defaults(func=cmd_setup)

    p = sub.add_parser("workspace", help="list, add, or remove workspace roots")
    wsub = p.add_subparsers(dest="workspace_cmd", metavar="ACTION", required=True)
    wsub.add_parser("list", help="list configured workspace roots").set_defaults(
        func=cmd_workspace
    )
    wa = wsub.add_parser("add", help="add a workspace root (supports '.')")
    wa.add_argument("dir", metavar="DIR")
    wa.set_defaults(func=cmd_workspace)
    wr = wsub.add_parser("remove", help="remove a workspace root")
    wr.add_argument("dir", metavar="DIR")
    wr.set_defaults(func=cmd_workspace)

    return parser


def print_lang(msg: str, **kw) -> None:
    """Print the catalog message *msg* in the configured language."""
    print(t(msg, _lang(), **kw))


def cmd_init(args) -> int:
    """Write config.json from the arguments, then the registration steps."""
    given = any(
        (
            args.workspace,
            args.connect,
            args.port is not None,
            args.language,
            args.shell,
            args.yes,  # --yes means headless: never drop into the wizard
        )
    )
    if not given and sys.stdin.isatty() and not config_path().is_file():
        return cmd_setup(args)  # the wizard collects everything (Task 28)
    if config_path().is_file() and not args.yes:
        if not sys.stdin.isatty():
            print_lang("cli.overwrite_prompt")
            print_lang("cli.overwrite_aborted")
            return 1
        answer = input(f"{t('cli.overwrite_prompt', _lang())} [y/N] ")
        if answer.strip().lower() not in ("y", "yes"):
            print_lang("cli.overwrite_aborted")
            return 1
    data: dict = {}
    if args.workspace:
        data["workspace"] = list(args.workspace)
    if args.connect:
        data["connect"] = args.connect
    if args.port is not None:
        data["listenPort"] = args.port
    if args.language:
        data["language"] = args.language
    if args.shell:
        data["shell"] = args.shell
    try:
        cfg = parse_config(data)
    except ConfigError as e:
        print(f"ConfigError: {e}")
        return 1
    save_config(cfg)
    from gwb.web.notify import ensure_app_id

    ensure_app_id()
    print_lang("init.done", path=str(config_path()))
    token, created = owner.ensure_owner_token(config_dir())
    if created:
        # The one and only moment the plaintext exists (D5).
        print_lang("init.password_once", token=token)
    url, missing = _mcp_url(cfg)
    if url is not None:
        print(f"MCP URL: {url}")
    else:
        print_lang(missing)
    print_lang("init.steps")
    return 0


def cmd_config(args) -> int:
    """``config show`` / ``config path`` / ``config set key=value``."""
    if args.config_cmd == "path":
        print(config_path())
        return 0
    if args.config_cmd == "show":
        try:
            cfg = load_config()
        except ConfigError as e:
            print(f"ConfigError: {e}")
            return 1
        if cfg is None:
            print_lang("cli.no_config")
            return 1
        print(json.dumps(cfg.to_json(), indent=2))
        return 0
    # config set
    key, sep, value = args.pair.partition("=")
    if not sep or key not in JSON_KEYS:
        if sep:
            print(f"unknown config key {key!r}")
        else:
            print(f"expected key=value, got {args.pair!r}")
        print(f"valid keys: {_valid_keys()}")
        return 1
    if key == "permissionMode" and value == "turbo" and not getattr(args, "yes", False):
        if not sys.stdin.isatty():
            print("Enabling permissionMode=turbo requires --yes in non-interactive mode.", file=sys.stderr)
            return 1
        ans = input("Enable Turbo mode (auto-runs dangerous commands for 30 min)? [y/N] ")
        if ans.strip().lower() not in ("y", "yes"):
            print("Aborted.")
            return 1
    try:
        set_config_value(key, value)
    except ConfigError as e:
        print(f"ConfigError: {e}")
        return 1
    if key == "permissionMode" and value == "turbo":
        print("Turbo mode enabled (auto-reverts to default after 30 minutes in serve).")
    return 0


def cmd_workspace(args) -> int:
    """List, add, or remove workspace roots in config.json."""
    try:
        cfg = load_config()
    except ConfigError as e:
        print(f"ConfigError: {e}")
        return 1
    if cfg is None:
        print_lang("cli.no_config")
        print(_INIT_USAGE)
        return 1
    action = args.workspace_cmd
    if action == "list":
        for root in cfg.workspace:
            print(root)
        return 0
    raw = str(args.dir)
    if action == "add":
        target = Path(raw).expanduser().resolve()
        try:
            resolved = validate_workspace_root(str(target), config_dir())
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        existing = {os.path.normcase(resolve_real(r)) for r in cfg.workspace}
        roots = list(cfg.workspace)
        if os.path.normcase(resolved) not in existing:
            roots.append(resolved)
        updated = parse_config({**cfg.to_json(), "workspace": roots})
        save_config(updated)
        print(f"Added workspace root: {resolved}")
        for root in updated.workspace:
            print(root)
        return 0
    if action == "remove":
        target_norm = os.path.normcase(resolve_real(str(Path(raw).expanduser())))
        filtered = [
            r
            for r in cfg.workspace
            if r != raw and os.path.normcase(resolve_real(r)) != target_norm
        ]
        if len(filtered) == len(cfg.workspace):
            print(f"Error: workspace not found: {raw}", file=sys.stderr)
            return 1
        if not filtered:
            print("Error: cannot remove the last workspace root.", file=sys.stderr)
            return 1
        updated = parse_config({**cfg.to_json(), "workspace": filtered})
        save_config(updated)
        for root in updated.workspace:
            print(root)
        return 0
    return 1


def _set_emergency_readonly(active: bool) -> int:
    try:
        cfg = load_config() or Config()
    except ConfigError as e:
        print(f"ConfigError: {e}")
        return 1
    cfg.emergency_readonly = active
    save_config(cfg)
    msg = (
        "Emergency read-only stop enabled (all writes and commands blocked)."
        if active
        else "Emergency read-only stop disabled (writes and commands resumed)."
    )
    notify_message(
        "gwb: Emergency stop" if active else "gwb: Resumed",
        msg,
        f"http://127.0.0.1:{cfg.listen_port}/web",
    )
    print(msg)
    return 0


def cmd_stop_writes(args) -> int:
    """Enable global emergency read-only stop (B-08)."""
    return _set_emergency_readonly(True)


def cmd_resume_writes(args) -> int:
    """Disable global emergency read-only stop (B-08)."""
    return _set_emergency_readonly(False)


def cmd_doctor(args) -> int:
    """Run the health checks; 1 when any of them fails."""
    try:
        cfg = load_config()
    except ConfigError as e:
        print(f"ConfigError: {e}")
        return 1
    checks = run_doctor(cfg)
    print(format_report(checks, (cfg or Config()).language))
    return 0 if all(c.ok for c in checks) else 1


def cmd_password(args) -> int:
    """Rotate the owner password: generated, or ``--set VALUE``."""
    token = args.set_value if args.set_value else owner.generate_token()
    cfg_dir = config_dir()
    owner.save_owner_token(cfg_dir, token)
    (cfg_dir / "tokens.dat").unlink(missing_ok=True)
    print_lang("init.password_once", token=token)
    return 0


def cmd_url(args) -> int:
    """Print the MCP URL for the configured connect mode."""
    try:
        cfg = load_config() or Config()
    except ConfigError as e:
        print(f"ConfigError: {e}")
        return 1
    url, missing = _mcp_url(cfg)
    if url is None:
        print_lang(missing)
        return 1
    print(url)
    print(f"Readonly: {url.rstrip('/')}/readonly")
    return 0


def cmd_status(args) -> int:
    """Report the running server from server.pid."""
    info = read_pid(_pid_path())
    pid = info.get("pid") if isinstance(info, dict) else None
    if not isinstance(pid, int) or not is_pid_alive(pid):
        print_lang("cli.not_running")
        return 1
    print(f"pid: {pid}")
    print(f"port: {info.get('port')}")
    print(f"connect: {info.get('connect')}")
    if info.get("public_url"):
        print(f"public_url: {info['public_url']}")
    return 0


def cmd_stop(args) -> int:
    """Stop the running server tree, then clear server.pid."""
    info = read_pid(_pid_path())
    pid = info.get("pid") if isinstance(info, dict) else None
    if not isinstance(pid, int) or not is_pid_alive(pid):
        print_lang("cli.not_running")
        return 1
    if not stop_process(pid):
        print(f"could not stop process {pid}")
        return 1
    if info.get("connect") == "tailscale":
        # Best-effort funnel teardown: a hard-killed serve cannot run
        # its own cleanup (§5.10), so stop closes the funnel it must
        # have opened — even when config.json changed since it started.
        funnel_off_for(Config(connect="tailscale"))
    clear_pid(_pid_path())
    print_lang("cli.stopped")
    return 0


def cmd_serve(args) -> int:
    """Start the MCP server (HTTP transport; local and remote, §5.11)."""
    return asyncio.run(_serve_async(args))


async def _serve_async(args) -> int:
    """The serve lifecycle: single instance, port pick, serve, cleanup."""
    try:
        cfg = load_config()
    except ConfigError as e:
        print(f"ConfigError: {e}", file=sys.stderr)
        return 1
    if cfg is None:
        print_lang("cli.no_config")
        print(_INIT_USAGE)
        return 1
    if getattr(args, "port", None) is not None:
        # ``serve --port N`` overrides listenPort; going through
        # parse_config reuses its validation instead of duplicating it.
        try:
            cfg = parse_config({**cfg.to_json(), "listenPort": args.port})
        except ConfigError as e:
            print(f"ConfigError: {e}", file=sys.stderr)
            return 1
    if getattr(args, "no_tunnel", False):
        # ``--no-tunnel`` promises loopback-only service.  Public mode
        # would otherwise bind every interface with no OAuth mounted
        # (the flag strips the public side below), so the bind is
        # pinned to loopback here — the promise covers the socket, not
        # just the skipped tunnel.  Tailscale/cloudflare already bind
        # loopback; the pin changes nothing for them.
        cfg = replace(cfg, listen_host="127.0.0.1")
    # W-09: a live pid record refuses the second instance before it can
    # touch the port or the pid file.
    info = read_pid(_pid_path())
    pid = info.get("pid") if isinstance(info, dict) else None
    if isinstance(pid, int) and is_pid_alive(pid):
        print(t("cli.already_running", cfg.language, pid=pid), file=sys.stderr)
        print(
            f"port: {info.get('port')}; run 'gwb stop' to stop it",
            file=sys.stderr,
        )
        return 1
    ctx = make_context(cfg)
    from gwb.web.notify import ensure_app_id

    ensure_app_id()
    port = pick_port(cfg)  # W-10: busy port → the next one
    if port != cfg.listen_port:
        print(
            t(
                "serve.port_taken",
                cfg.language,
                port=cfg.listen_port,
                next=port,
            ),
            file=sys.stderr,
        )
    # The real port reaches every URL the tools report (W-10).
    ctx.port = port
    ctx.web_base = f"http://127.0.0.1:{port}/web"
    # --- the public side (Tasks 26 + 27) ---------------------------------
    # The tunnel comes up before the pid file is written: a missing
    # binary or a daemon that refuses to answer leaves no pid record
    # and no half-open funnel behind — just the message plus its
    # winget hint, and exit code 1 (design §5.11: port → tunnel →
    # app → listen; the tunnel URL is only known once it is up).
    # ``--no-tunnel`` is the escape hatch for a broken tailscale or
    # cloudflared install: no tunnel is started at all, a remote mode
    # is told once, and the serve continues loopback-only — the app
    # then builds exactly like local (no issuer, no provider, no
    # hostnames in the DNS-rebinding allowlist).
    tunnel = None
    if getattr(args, "no_tunnel", False):
        if cfg.is_remote():
            print(t("serve.tunnel_disabled", cfg.language), file=sys.stderr)
    else:
        try:
            tunnel = await start_tunnel(cfg, port)
        except TunnelError as e:
            print(e.message, file=sys.stderr)
            if e.hint:
                print(f"hint: {e.hint}", file=sys.stderr)
            return 1
    public_url = tunnel.url if tunnel is not None else None
    hostname = tunnel.hostname if tunnel is not None else None
    # The issuer is the public root without "/mcp": the OAuth
    # endpoints and the consent page hang off it (the provider builds
    # "{issuer}/web/authorize"), while public_url is the full MCP
    # endpoint the owner pastes into the Gemini connector.
    issuer_url = _issuer_url(public_url)
    if issuer_url:
        ctx.public_url = issuer_url
    # The pid record and everything built after it — the routes, the
    # OAuth provider, the app, the banner — share the serve's own
    # try/finally: an unexpected failure between the tunnel's success
    # and the listen (say a build_http_app crash) must not escape
    # serve with the pid file still on disk and an orphaned tunnel
    # child still holding a live public URL; the finally clears the
    # one and reaps the other before the exception goes on.  (A
    # TunnelError above never started a tunnel, so that path keeps
    # its own early return — there is nothing to clean up.)
    try:
        write_pid(
            _pid_path(),
            {
                "pid": os.getpid(),
                "port": port,
                "connect": cfg.connect,
                "public_url": issuer_url,
                "started": time.time(),
            },
        )
        # The /web console rides on the same app as /healthz and the MCP
        # endpoint (Task 25).  With no auth.json there is no password: the
        # console then only explains how to set one.  The CSRF secret is
        # per-process, so a restart voids every open form — fail closed.
        # Remote modes add the OAuth authorization server (Task 26): the
        # provider persists its clients in the config dir, the consent page
        # shares the console's password and throttle (its failures count
        # under their own "oauth:<ip>" key), and the tunnel's hostname
        # joins the DNS-rebinding allowlist (§2.7).
        owner_hash = owner.load_owner_hash(config_dir())
        throttle = LoginThrottle()
        routes = web_routes(
            ctx,
            cfg,
            owner_hash=owner_hash,
            csrf_secret=new_csrf_secret(),
            throttle=throttle,
            auth_dir=config_dir(),
        )
        provider = None
        if issuer_url:
            provider = BridgeProvider(config_dir() / "clients.json")
            provider.set_issuer(issuer_url)
            routes = routes + oauth_routes(
                provider, cfg, owner_hash=owner_hash, throttle=throttle, auth_dir=config_dir()
            )
        app = build_http_app(
            ctx,
            cfg,
            issuer_url=issuer_url,
            provider=provider,
            hostnames=[hostname] if hostname else [],
            extra_routes=routes,
        )
        _banner(cfg, port, public_url)
        await serve_http(app, cfg, port, _on_listening(cfg))
    finally:
        clear_pid(_pid_path())
        # No child may outlive the server: every session's tasks die
        # (§5.3) and every running execution is cancelled and reaped.
        await terminate_all(ctx)
        if ctx.executions is not None:
            await ctx.executions.shutdown()
        # The tunnel goes down with the server: the funnel would keep
        # pointing 443 at a dead port, and a quick tunnel's child is
        # ours to reap.  A stop that fails is logged, never raised —
        # shutdown must always finish.
        if tunnel is not None:
            try:
                tunnel.stop()
            except Exception:
                logging.getLogger(__name__).warning(
                    "the tunnel could not be stopped", exc_info=True
                )
    return 0


def cmd_stdio(args) -> int:
    """Run the MCP server on stdio (W-05; dangerous commands never run)."""
    try:
        cfg = load_config()
    except ConfigError as e:
        print(f"ConfigError: {e}", file=sys.stderr)
        return 1
    if cfg is None:
        print(t("cli.no_config", _lang()), file=sys.stderr)
        return 1
    ctx = make_context(cfg, dangerous_ok=False)
    run_stdio(ctx)
    return 0


def cmd_setup(args) -> int:
    """The interactive setup wizard (Task 28)."""
    from gwb.tui.runner import run_setup

    try:
        current = load_config()
    except ConfigError:
        current = None
    return run_setup(config_dir(), current=current.to_json() if current else None)


# --- Internal helpers --------------------------------------------------------


def _issuer_url(public_url: str | None) -> str | None:
    """The authorization-server issuer: the public root, no "/mcp".

    Every tunnel's ``url`` is the full MCP endpoint, but the OAuth
    server and the consent page live at the root (provider.authorize
    returns ``{issuer}/web/authorize``), so the "/mcp" suffix comes
    off before the issuer is recorded anywhere.
    """
    if not public_url:
        return None
    base = public_url.rstrip("/")
    return base[: -len("/mcp")] if base.endswith("/mcp") else base


def _bold(text: str) -> str:
    """*text* in ANSI bold, but only when stderr can render it.

    Redirected output (logs, tests) must stay clean of escape codes.
    """
    if sys.stderr.isatty():
        return f"\x1b[1m{text}\x1b[0m"
    return text


def _banner(cfg: Config, port: int, public_url: str | None) -> None:
    """The serve banner (stderr — stdout stays parseable for scripts).

    Local addresses first, then the public one in bold: it is the line
    the owner copies into the Gemini connector.  The cloudflare mode
    warns that the address is regenerated on every restart, every
    remote mode warns about the hostname binding, and the OAuth steps
    say what to paste and where the password goes.
    """
    lines = [
        f"MCP:    http://127.0.0.1:{port}/mcp",
        f"Web:    http://127.0.0.1:{port}/web (approvals and tasks)",
    ]
    if public_url:
        lang = cfg.language
        lines.append(f"Public: {_bold(public_url)}")
        if cfg.connect == "cloudflare":
            lines.append(f"Note:   {t('serve.tunnel_url', lang)}")
        if cfg.is_remote():
            lines.append(f"Note:   {t('serve.hostname_binding', lang)}")
        lines.append(f"OAuth:  {t('serve.oauth_steps', lang, url=public_url)}")
    lines.append("Stop:   Ctrl+C or 'gwb stop'")
    print("\n".join(lines), file=sys.stderr)


def _on_listening(cfg: Config):
    """The serve_http callback: human line plus one JSON line (stdout)."""

    def report(port: int) -> None:
        url = f"http://127.0.0.1:{port}/mcp"
        print(t("serve.listening", cfg.language, host=cfg.bind_host(), port=port, url=url))
        print(json.dumps({"port": port, "url": url}))

    return report


def _no_arguments(parser: argparse.ArgumentParser) -> int:
    """``gwb`` with no subcommand (§5.11).

    TTY and no config → the setup wizard; TTY with a config → the main
    screen.  Otherwise there is nothing interactive to do: without a
    config the no-config hint plus the init usage goes out with exit
    code 1; with a config the plain help does.
    """
    try:
        cfg = load_config()
    except ConfigError:
        cfg = None
    if sys.stdin.isatty():
        from gwb.tui.runner import run_main, run_setup

        if cfg is None:
            return cmd_setup(None)
        return run_main(cfg, config_dir())
    if cfg is None:
        print_lang("cli.no_config")
        print()
        print(_INIT_USAGE)
        return 1
    parser.print_help()
    return 0


def _lang() -> str:
    """The configured language, or the detected default without a config.

    A config.json that exists but fails validation must not crash every
    message lookup; the commands that care report the ConfigError
    themselves.
    """
    try:
        cfg = load_config()
    except ConfigError:
        cfg = None
    return (cfg or Config()).language


def _pid_path():
    return config_dir() / _PID_FILE


def _valid_keys() -> str:
    return ", ".join(sorted(JSON_KEYS))


def _mcp_url(cfg: Config) -> tuple[str | None, str | None]:
    """``(url, hint)`` — exactly one of the two is set.

    local/public come straight from the configuration; tailscale asks
    the local daemon for its DNS name; cloudflare reuses the
    public_url the running serve recorded in server.pid (a stopped
    tunnel has no address at all — trycloudflare assigns a fresh one
    every start).
    """
    if cfg.connect == "local":
        return f"http://127.0.0.1:{cfg.listen_port}/mcp", None
    if cfg.connect == "public":
        if not cfg.public_base_url:
            return None, "cli.no_config"
        return f"{cfg.public_base_url.rstrip('/')}/mcp", None
    if cfg.connect == "tailscale":
        url = _tailscale_url()
        if url:
            return url, None
        return None, "cli.url_tunnel_down"
    info = read_pid(_pid_path()) or {}
    base = info.get("public_url")
    if not isinstance(base, str) or not base:
        return None, "cli.url_not_serving"
    if base.endswith("/mcp"):
        return base, None
    return f"{base.rstrip('/')}/mcp", None


def _tailscale_url() -> str | None:
    """The funnel URL from ``tailscale status --json`` (Self.DNSName)."""
    try:
        proc = subprocess.run(
            ["tailscale", "status", "--json"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    try:
        name = json.loads(proc.stdout or "")["Self"]["DNSName"]
    except (json.JSONDecodeError, KeyError, TypeError):
        return None
    if not isinstance(name, str) or not name:
        return None
    return f"https://{name.rstrip('.')}/mcp"
