"""Health checks for ``gwb doctor`` (design §5.11).

Each concern is one :class:`Check`; :func:`run_doctor` returns them in
a fixed order so the report is stable, and :func:`format_report` turns
them into the short text block the CLI prints.  Problems gwb can work
around on its own (a busy port — serve scans upward from listenPort)
pass with an explanatory detail; only what the user must fix comes back
as a failure.
"""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import tempfile
from dataclasses import dataclass

from gwb.commands.runner import decode_output, resolve_shell
from gwb.config import Config, config_dir
from gwb.i18n import t


@dataclass
class Check:
    """One doctor line: *name*, verdict, *detail*, optional *fix* hint."""

    name: str
    ok: bool
    detail: str
    fix: str = ""


def run_doctor(cfg: Config | None) -> list[Check]:
    """All checks for *cfg* (defaults when None), in report order."""
    cfg = cfg or Config()
    lang = cfg.language
    return [
        _check_python(lang),
        _check_shell(cfg, lang),
        _check_tunnel(cfg, lang),
        _check_port(cfg, lang),
        _check_workspace(cfg, lang),
        _check_config_dir(),
        _check_dpapi(),
        _check_toast_appid(),
        _check_audit_activity(),
    ]


def format_report(checks: list[Check], lang: str) -> str:
    """The doctor report: one line per check, fixes, then the summary.

    Lines look like ``ok   python  3.12.1`` / ``FAIL shell  ...`` with
    an indented ``fix:`` line under each failure; the last line is the
    localized summary, always carrying the ``x/y OK`` count.
    """
    width = max((len(c.name) for c in checks), default=0)
    lines = []
    for check in checks:
        status = "ok" if check.ok else "FAIL"
        lines.append(f"{status:<4} {check.name:<{width}}  {check.detail}".rstrip())
        if not check.ok and check.fix:
            lines.append(f"      fix: {check.fix}")
    ok_count = sum(1 for c in checks if c.ok)
    verdict = t("doctor.ok", lang) if ok_count == len(checks) else t("doctor.fail", lang)
    lines.append("")
    lines.append(f"{ok_count}/{len(checks)} OK - {verdict}")
    return "\n".join(lines)


def _check_python(lang: str) -> Check:
    """Python 3.12+; a frozen build carries its own interpreter."""
    version = "{}.{}.{}".format(*sys.version_info[:3])
    frozen = bool(getattr(sys, "frozen", False))
    if frozen or sys.version_info >= (3, 12):
        return Check("python", True, f"{version} (frozen)" if frozen else version)
    return Check("python", False, version, t("doctor.python_old", lang))


def _check_shell(cfg: Config, lang: str) -> Check:
    """The configured shell resolves to an installed executable."""
    argv = resolve_shell(cfg.shell)
    if argv is not None:
        return Check("shell", True, f"{cfg.shell}: {argv[0]}")
    detail = f"{cfg.shell}: not installed"
    fix = "config set shell=git-bash|powershell|cmd"
    if cfg.shell == "git-bash":
        detail = t("doctor.git_bash_missing", lang)
        fix = f"{fix}; winget install Git.Git"
    return Check("shell", False, detail, fix)


def _check_tunnel(cfg: Config, lang: str) -> Check:
    """The external tool the connect mode needs, when it needs one."""
    mode = cfg.connect
    if mode in ("local", "public"):
        return Check("tunnel", True, f"{mode}: no external tool needed")
    binary = "tailscale" if mode == "tailscale" else "cloudflared"
    found = shutil.which(binary)
    if found:
        return Check("tunnel", True, f"{mode}: {found}")
    if mode == "tailscale":
        detail = t("doctor.tailscale_missing", lang)
        fix = "winget install Tailscale.Tailscale"
    else:
        detail = t("doctor.cloudflare_missing", lang)
        fix = "winget install Cloudflare.cloudflared"
    return Check("tunnel", False, detail, fix)


def _check_port(cfg: Config, lang: str) -> Check:
    """Bind the configured port once on the bind host, close at once.

    Busy is not a failure: serve scans upward from listenPort and says
    so itself (serve.port_taken), so the check passes with that note.
    """
    host, port = cfg.bind_host(), cfg.listen_port
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind((host, port))
    except OSError:
        return Check(
            "port", True, t("serve.port_taken", lang, port=port, next=port + 1)
        )
    return Check("port", True, f"{host}:{port}")


def _check_workspace(cfg: Config, lang: str) -> Check:
    """Every configured workspace root still exists."""
    missing = [w for w in cfg.workspace if not os.path.isdir(w)]
    if not missing:
        return Check("workspace", True, f"{len(cfg.workspace)} root(s)")
    return Check(
        "workspace",
        False,
        "; ".join(missing),
        f"{t('doctor.workspace_missing', lang)} (config set workspace=...)",
    )


def _check_config_dir() -> Check:
    """The config directory exists and is writable; ACLs as info only.

    The icacls note is informational by design: the directory holds
    hashes, not plaintext (D5), but a config dir readable by everyone
    is still worth telling the user about.
    """
    directory = config_dir()
    try:
        directory.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=directory, prefix=".doctor-", suffix=".tmp")
        os.close(fd)
        os.unlink(tmp)
    except OSError as e:
        return Check(
            "config_dir", False, str(directory), f"cannot write to config dir: {e}"
        )
    detail = str(directory)
    if sys.platform == "win32":
        try:
            proc = subprocess.run(
                ["icacls", str(directory)],
                capture_output=True,
                timeout=10,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.SubprocessError):
            proc = None
        out = decode_output(proc.stdout or b"") if proc is not None else ""
        if proc is not None and proc.returncode == 0 and (
            "Everyone" in out or "BUILTIN\\Users" in out
        ):
            detail = f"{directory} (info: grants include Everyone/BUILTIN\\Users)"
    return Check("config_dir", True, detail)


def _check_dpapi() -> Check:
    """Verify Windows DPAPI protect/unprotect round-trip using a fixed probe."""
    if sys.platform != "win32":
        return Check("dpapi", True, "non-Windows (skipped)")
    from gwb.auth.dpapi import DPAPIError, protect, unprotect

    probe = b"gwb-doctor-dpapi-probe"
    try:
        restored = unprotect(protect(probe))
    except DPAPIError as exc:
        return Check("dpapi", False, str(exc), "ensure current user DPAPI profile is available")
    if restored != probe:
        return Check("dpapi", False, "round-trip mismatch", "DPAPI unprotect did not match probe")
    return Check("dpapi", True, "protect/unprotect OK")


def _check_toast_appid() -> Check:
    """Check whether gwb.bridge AppUserModelId is registered in HKCU."""
    if sys.platform != "win32":
        return Check("toast_appid", True, "non-Windows (skipped)")
    from gwb.web.notify import is_app_id_registered

    if is_app_id_registered():
        return Check("toast_appid", True, "HKCU\\Software\\Classes\\AppUserModelId\\gwb.bridge")
    return Check(
        "toast_appid",
        True,
        "fallback to PowerShell AppId (run 'gwb init' or 'gwb serve' to register gwb.bridge)",
    )


def _check_audit_activity() -> Check:
    """Summarize 24h initialize/call intervals from disk audit (C-06)."""
    from gwb.constants import AUDIT_MAX
    from gwb.runtime.audit import AuditLog

    audit = AuditLog(AUDIT_MAX, audit_dir=config_dir() / "audit")
    stats = audit.doctor_summary(hours=24)
    return Check(
        "audit_24h",
        True,
        (
            f"init={stats['initialize_count']} calls={stats['tool_call_count']} "
            f"gaps>30m={stats['idle_gaps_over_30m']} orphan_init={stats['orphan_init_count']}"
        ),
    )
