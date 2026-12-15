r"""Access control: workspace whitelist plus sensitive-path blacklist.

Every filesystem tool resolves user-supplied paths through
:class:`PathGuard` before touching the disk.  The guard compares
canonicalized real paths, so 8.3 short names, symlinks, junctions,
subst drives, case tricks and ``\\?\`` prefixes cannot smuggle a path
across the whitelist or blacklist boundary.
"""

from __future__ import annotations

import os
from pathlib import Path

from gwb.files.paths import (
    PathError,
    is_absolute,
    is_within,
    resolve_real,
)
from gwb.i18n import t

#: Sensitive POSIX locations, mapped under ``%USERPROFILE%``.
POSIX_SENSITIVE = (
    ".ssh",
    ".gnupg",
    ".aws",
    ".kube",
    ".docker",
    ".gemini",
    ".azure",
    ".password-store",
    ".config/gh",
    ".config/gcloud",
    ".config/configstore",
    ".config/op",
    ".local/share/keyrings",
    ".netrc",
    ".git-credentials",
    ".pypirc",
    ".npmrc",
)


def sensitive_paths(config_dir: Path | None) -> list[str]:
    r"""Sensitive locations that file tools must never touch.

    - every entry of :data:`POSIX_SENSITIVE` under ``%USERPROFILE%``
    - ``%APPDATA%\Microsoft\Credentials``
    - ``%LOCALAPPDATA%\Microsoft\Credentials``
    - *config_dir* itself, when not None

    Entries are returned in ``resolve_real`` form so that ``is_within``
    comparisons are exact.
    """
    out: list[str] = []
    home = os.environ.get("USERPROFILE") or str(Path.home())
    for item in POSIX_SENSITIVE:
        out.append(resolve_real(os.path.join(home, item)))
    for var in ("APPDATA", "LOCALAPPDATA"):
        base = os.environ.get(var)
        if base:
            out.append(resolve_real(os.path.join(base, "Microsoft", "Credentials")))
    if config_dir is not None:
        out.append(resolve_real(str(config_dir)))
    return out


def _is_write_blocked(real: str) -> bool:
    """True when *real* targets a persistence path blocked for file writes."""
    norm = real.replace("\\", "/").lower()
    for suffix in ("/.git/hooks", "/.git/config"):
        if norm.endswith(suffix) or f"{suffix}/" in norm:
            return True
    return False


def validate_workspace_root(raw: str, cfg_dir: Path | None) -> str:
    """Normalize *raw* via ``resolve_real`` and reject missing or sensitive dirs."""
    if not raw or not is_absolute(raw):
        raise ValueError(f"workspace path must be absolute: {raw!r}")
    real = resolve_real(raw)
    if not os.path.isdir(real):
        raise ValueError(f"directory does not exist: {real}")
    for sens in sensitive_paths(cfg_dir):
        if is_within(real, sens):
            raise ValueError(
                f"cannot add sensitive/credential directory as workspace root: {real}"
            )
    return real


class PathGuard:
    """Gate between raw user paths and the filesystem.

    *roots* is the workspace whitelist, *sensitive* the blacklist; both
    are stored resolved, so aliases (short names, links, case variants)
    of the same location are recognized.  *lang* selects the language of
    :class:`~gwb.files.paths.PathError` messages.
    """

    def __init__(
        self,
        roots: list[str],
        sensitive: list[str],
        lang: str = "en",
        *,
        unrestricted: bool = False,
        default_base: str | None = None,
    ):
        self.roots = [resolve_real(r) for r in roots]
        self._sensitive = [resolve_real(s) for s in sensitive]
        self.lang = lang
        self.unrestricted = unrestricted
        self._default_base = (
            resolve_real(default_base)
            if default_base
            else (self.roots[0] if self.roots else resolve_real(str(Path.home())))
        )

    def resolve_read(self, raw: str) -> str:
        """Resolve a read target; raise PathError when not permitted."""
        return self._resolve(raw)

    def resolve_write(self, raw: str) -> str:
        """Resolve a write target; raise PathError when not permitted."""
        real = self._resolve(raw)
        if not self.unrestricted and _is_write_blocked(real):
            raise PathError(t("tool.path_sensitive", self.lang))
        return real

    def is_hidden(self, real: str) -> bool:
        """True if resolved path *real* lies inside a sensitive location."""
        if self.unrestricted:
            return False
        return any(is_within(real, s) for s in self._sensitive)

    def _expand_unrestricted(self, raw: str) -> str:
        expanded = os.path.expanduser(raw)
        if not is_absolute(expanded):
            expanded = os.path.join(self._default_base, expanded)
        return resolve_real(expanded)

    def workspace_for(self, raw: str) -> str | None:
        """Return the deepest configured root containing *raw*, or None."""
        if self.unrestricted:
            if not isinstance(raw, str) or not raw.strip():
                return None
            real = self._expand_unrestricted(raw)
            matches = [r for r in self.roots if is_within(real, r)]
            if matches:
                return max(matches, key=len)
            drive, _ = os.path.splitdrive(real)
            if drive:
                return resolve_real(drive + "\\")
            return real
        if not raw or not is_absolute(raw):
            return None
        real = resolve_real(raw)
        if self.is_hidden(real):
            return None
        matches = [r for r in self.roots if is_within(real, r)]
        if not matches:
            return None
        return max(matches, key=len)

    def _resolve(self, raw: str) -> str:
        if self.unrestricted:
            if not isinstance(raw, str) or not raw.strip():
                raise PathError(t("tool.path_relative", self.lang))
            return self._expand_unrestricted(raw)
        if not is_absolute(raw):
            raise PathError(t("tool.path_relative", self.lang))
        real = resolve_real(raw)
        raw_n = os.path.normcase(os.path.normpath(raw))
        for s in self._sensitive:
            if is_within(raw_n, s) or is_within(real, s):
                raise PathError(t("tool.path_sensitive", self.lang))
        for r in self.roots:
            if is_within(real, r):
                return real
        raise PathError(t("tool.path_outside", self.lang))
