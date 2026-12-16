"""Configuration loading, validation, and persistence for gwb.

The on-disk format is ``config.json`` inside the config directory
(``%USERPROFILE%\\.gemini-win-bridge`` by default, overridable with the
``GWB_CONFIG_DIR`` environment variable).
"""

from __future__ import annotations

import getpass
import json
import os
import subprocess
import sys
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from gwb.constants import (
    AUDIT_RETENTION_DAYS,
    CLAIM_LEASE_S,
    DEFAULT_PORT,
    HOLD_MS_DEFAULT,
    HOLD_MS_MAX,
    HOLD_MS_MIN,
    SHELLS,
)
from gwb.files import paths

CONNECT_MODES = frozenset({"local", "tailscale", "cloudflare", "public"})
PERMISSION_MODES = ("review", "default", "auto", "turbo")
SESSION_CLAIM_MODES = ("strict", "workspace", "off")

# JSON key names accepted in config.json (and by set_config_value).
JSON_KEYS = frozenset(
    {
        "connect",
        "listenPort",
        "listenHost",
        "publicBaseUrl",
        "holdMs",
        "workspace",
        "language",
        "shell",
        "permissionMode",
        "sessionClaims",
        "claimLeaseS",
        "logicalSession",
        "emergencyReadonly",
        "auditRetentionDays",
        "unrestrictedPaths",
        "autoContinueOnTurnLimit",
        "skipCommandApproval",
    }
)


class ConfigError(Exception):
    """Raised when configuration input is invalid."""


@lru_cache(maxsize=1)
def _detect_language() -> str:
    """Derive the UI language from the Windows user locale.

    Returns "zh" when the user locale name starts with ``zh-``; anything
    else, including timeouts or errors, falls back to "en".
    """
    if sys.platform != "win32":
        return "en"
    try:
        proc = subprocess.run(
            [
                "reg",
                "query",
                r"HKCU\Control Panel\International",
                "/v",
                "LocaleName",
            ],
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return "en"
    if "zh-" in (proc.stdout or ""):
        return "zh"
    return "en"


@dataclass
class Config:
    """Validated runtime configuration."""

    connect: str = "local"
    listen_port: int = DEFAULT_PORT
    listen_host: str | None = None
    public_base_url: str | None = None
    hold_ms: int = HOLD_MS_DEFAULT
    workspace: list[str] = field(default_factory=lambda: [str(Path.home())])
    language: str = field(default_factory=_detect_language)
    shell: str = "git-bash"
    permission_mode: str = "default"
    session_claims: str = "workspace"
    claim_lease_s: int = CLAIM_LEASE_S
    logical_session: bool = True
    emergency_readonly: bool = False
    audit_retention_days: int = AUDIT_RETENTION_DAYS
    unrestricted_paths: bool = False
    auto_continue_on_turn_limit: bool = False
    skip_command_approval: bool = False

    def bind_host(self) -> str:
        """Host the server should bind to.

        An explicit ``listen_host`` wins; ``public`` mode binds all
        interfaces; everything else binds loopback only.
        """
        if self.listen_host:
            return self.listen_host
        if self.connect == "public":
            return "0.0.0.0"
        return "127.0.0.1"

    def is_remote(self) -> bool:
        return self.connect != "local"

    def to_json(self) -> dict:
        """Serialize using the JSON key names from the on-disk format."""
        return {
            "connect": self.connect,
            "listenPort": self.listen_port,
            "listenHost": self.listen_host,
            "publicBaseUrl": self.public_base_url,
            "holdMs": self.hold_ms,
            "workspace": list(self.workspace),
            "language": self.language,
            "shell": self.shell,
            "permissionMode": self.permission_mode,
            "sessionClaims": self.session_claims,
            "claimLeaseS": self.claim_lease_s,
            "logicalSession": self.logical_session,
            "emergencyReadonly": self.emergency_readonly,
            "auditRetentionDays": self.audit_retention_days,
            "unrestrictedPaths": self.unrestricted_paths,
            "autoContinueOnTurnLimit": self.auto_continue_on_turn_limit,
            "skipCommandApproval": self.skip_command_approval,
        }


def config_dir() -> Path:
    """Config directory: ``GWB_CONFIG_DIR`` if set, else ``~/.gemini-win-bridge``."""
    env = os.environ.get("GWB_CONFIG_DIR")
    if env:
        return Path(env)
    return Path.home() / ".gemini-win-bridge"


def config_path() -> Path:
    return config_dir() / "config.json"


def secure_dir(path: Path) -> None:
    """Create *path* and restrict it to the current user only."""
    path.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        user = os.environ.get("USERNAME") or getpass.getuser()
        subprocess.run(
            [
                "icacls",
                str(path),
                "/inheritance:r",
                "/grant:r",
                f"{user}:(OI)(CI)F",
            ],
            check=True,
            capture_output=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    else:
        path.chmod(0o700)


def parse_config(data: dict) -> Config:
    """Validate *data* (JSON-shaped dict) and build a Config.

    Raises ConfigError on any invalid value.
    """
    if not isinstance(data, dict):
        raise ConfigError("config must be a JSON object")

    connect = data.get("connect", "local")
    if connect not in CONNECT_MODES:
        raise ConfigError(
            f"connect must be one of {sorted(CONNECT_MODES)}, got {connect!r}"
        )

    listen_port = data.get("listenPort", DEFAULT_PORT)
    if isinstance(listen_port, bool) or not isinstance(listen_port, int):
        raise ConfigError("listenPort must be an integer")
    if not 1 <= listen_port <= 65535:
        raise ConfigError(
            f"listenPort must be between 1 and 65535, got {listen_port}"
        )

    listen_host = data.get("listenHost")
    if listen_host is not None and not isinstance(listen_host, str):
        raise ConfigError("listenHost must be a string")

    public_base_url = data.get("publicBaseUrl")
    if public_base_url is not None and not isinstance(public_base_url, str):
        raise ConfigError("publicBaseUrl must be a string")
    if public_base_url is not None and not public_base_url.startswith("https://"):
        raise ConfigError("publicBaseUrl must start with https://")
    if connect == "public" and not public_base_url:
        raise ConfigError("connect 'public' requires publicBaseUrl")

    hold_ms = data.get("holdMs", HOLD_MS_DEFAULT)
    if isinstance(hold_ms, bool) or not isinstance(hold_ms, int):
        raise ConfigError("holdMs must be an integer")
    if not HOLD_MS_MIN <= hold_ms <= HOLD_MS_MAX:
        raise ConfigError(
            f"holdMs must be between {HOLD_MS_MIN} and {HOLD_MS_MAX}, got {hold_ms}"
        )

    workspace = data.get("workspace")
    if workspace is None:
        workspace = [str(Path.home())]
    if isinstance(workspace, str):
        workspace = [workspace]
    if not isinstance(workspace, list) or not workspace:
        raise ConfigError(
            "workspace must be a non-empty absolute path or list of absolute paths"
        )
    resolved: list[str] = []
    for item in workspace:
        if not isinstance(item, str) or not paths.is_absolute(item):
            raise ConfigError(f"workspace entries must be absolute paths, got {item!r}")
        resolved.append(item)

    language = data.get("language", _detect_language())
    if language not in ("zh", "en"):
        raise ConfigError(f"language must be 'zh' or 'en', got {language!r}")

    shell = data.get("shell", "git-bash")
    if shell not in SHELLS:
        raise ConfigError(f"shell must be one of {list(SHELLS)}, got {shell!r}")

    permission_mode = data.get("permissionMode", "default")
    if permission_mode not in PERMISSION_MODES:
        raise ConfigError(
            f"permissionMode must be one of {list(PERMISSION_MODES)}, got {permission_mode!r}"
        )

    session_claims = data.get("sessionClaims", "workspace")
    if session_claims not in SESSION_CLAIM_MODES:
        raise ConfigError(
            f"sessionClaims must be one of {list(SESSION_CLAIM_MODES)}, got {session_claims!r}"
        )

    claim_lease_s = data.get("claimLeaseS", CLAIM_LEASE_S)
    if isinstance(claim_lease_s, bool) or not isinstance(claim_lease_s, int) or claim_lease_s < 1:
        raise ConfigError("claimLeaseS must be a positive integer")

    logical_session = data.get("logicalSession", True)
    if not isinstance(logical_session, bool):
        raise ConfigError("logicalSession must be a boolean")

    emergency_readonly = data.get("emergencyReadonly", False)
    if not isinstance(emergency_readonly, bool):
        raise ConfigError("emergencyReadonly must be a boolean")

    audit_retention_days = data.get("auditRetentionDays", AUDIT_RETENTION_DAYS)
    if (
        isinstance(audit_retention_days, bool)
        or not isinstance(audit_retention_days, int)
        or audit_retention_days < 1
    ):
        raise ConfigError("auditRetentionDays must be a positive integer")

    unrestricted_paths = data.get("unrestrictedPaths", False)
    if not isinstance(unrestricted_paths, bool):
        raise ConfigError("unrestrictedPaths must be a boolean")

    auto_continue_on_turn_limit = data.get("autoContinueOnTurnLimit", False)
    if not isinstance(auto_continue_on_turn_limit, bool):
        raise ConfigError("autoContinueOnTurnLimit must be a boolean")

    skip_command_approval = data.get("skipCommandApproval", False)
    if not isinstance(skip_command_approval, bool):
        raise ConfigError("skipCommandApproval must be a boolean")

    return Config(
        connect=connect,
        listen_port=listen_port,
        listen_host=listen_host,
        public_base_url=public_base_url,
        hold_ms=hold_ms,
        workspace=resolved,
        language=language,
        shell=shell,
        permission_mode=permission_mode,
        session_claims=session_claims,
        claim_lease_s=claim_lease_s,
        logical_session=logical_session,
        emergency_readonly=emergency_readonly,
        audit_retention_days=audit_retention_days,
        unrestricted_paths=unrestricted_paths,
        auto_continue_on_turn_limit=auto_continue_on_turn_limit,
        skip_command_approval=skip_command_approval,
    )


def load_config() -> Config | None:
    """Load config.json; None when the file does not exist.

    Raises ConfigError when the file exists but is unreadable or invalid.
    """
    path = config_path()
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ConfigError(f"cannot read config file {path}: {exc}") from exc
    return parse_config(data)


def save_config(cfg: Config) -> None:
    """Persist *cfg* to config.json, securing the directory first."""
    secure_dir(config_dir())
    config_path().write_text(
        json.dumps(cfg.to_json(), indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def set_config_value(key: str, value: str) -> Config:
    """Set one JSON-named key, validate, persist, and return the result.

    ``listenPort`` and ``holdMs`` string values are converted to int.
    """
    if key not in JSON_KEYS:
        raise ConfigError(f"unknown config key {key!r}")
    cfg = load_config() or Config()
    data = cfg.to_json()
    if key in ("listenPort", "holdMs"):
        try:
            value = int(value)
        except (TypeError, ValueError) as exc:
            raise ConfigError(f"{key} must be an integer") from exc
    elif key in ("emergencyReadonly", "unrestrictedPaths", "autoContinueOnTurnLimit", "skipCommandApproval"):
        if isinstance(value, str):
            low = value.strip().lower()
            if low in ("true", "1", "yes", "on"):
                value = True
            elif low in ("false", "0", "no", "off"):
                value = False
            else:
                raise ConfigError(f"{key} must be a boolean")
    data[key] = value
    new_cfg = parse_config(data)
    save_config(new_cfg)
    return new_cfg
