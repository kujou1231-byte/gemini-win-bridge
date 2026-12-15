r"""Tests for gwb.files.access: workspace whitelist and sensitive paths."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import mount_subst, short_path_of, unmount_subst
from gwb.files.access import POSIX_SENSITIVE, PathGuard, sensitive_paths
from gwb.files.paths import PathError, resolve_real


def test_resolve_read_in_root(ws, guard):
    f = ws / "a.txt"
    f.write_text("v", encoding="utf-8")
    real = guard.resolve_read(str(f))
    assert real.endswith("ws\\a.txt")
    assert guard.resolve_write(str(f)) == real


def test_resolve_read_accepts_case_and_slash_variants(ws, guard):
    f = ws / "a.txt"
    f.write_text("v", encoding="utf-8")
    variant = str(f).upper().replace("\\", "/")
    assert guard.resolve_read(variant).endswith("ws\\a.txt")


def test_outside_root_is_rejected(tmp_path, guard):
    outside = tmp_path / "outside.txt"
    outside.write_text("v", encoding="utf-8")
    with pytest.raises(PathError, match="outside"):
        guard.resolve_read(str(outside))
    with pytest.raises(PathError, match="outside"):
        guard.resolve_write(str(outside))


def test_relative_paths_are_rejected(guard):
    with pytest.raises(PathError, match="absolute"):
        guard.resolve_read("a.txt")
    with pytest.raises(PathError, match="absolute"):
        guard.resolve_write("a.txt")


def test_sensitive_locations_are_rejected(tmp_path, guard):
    secret = tmp_path / "cfg" / "sub"
    secret.mkdir(parents=True)
    (secret / "k").write_text("v", encoding="utf-8")
    with pytest.raises(PathError, match="sensitive"):
        guard.resolve_read(str(secret / "k"))
    with pytest.raises(PathError, match="sensitive"):
        guard.resolve_write(str(secret / "k"))


def test_sensitive_blacklist_custom(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    vault = tmp_path / "vault"
    vault.mkdir()
    guard = PathGuard([str(ws)], [str(vault)])
    assert guard.is_hidden(resolve_real(str(vault))) is True
    with pytest.raises(PathError, match="sensitive"):
        guard.resolve_read(str(vault / "k"))


def test_workspace_root_is_not_hidden(ws, guard):
    assert guard.is_hidden(resolve_real(str(ws))) is False
    assert guard.is_hidden(resolve_real(str(ws / "a.txt"))) is False


def test_dotdot_escape_is_rejected(ws, tmp_path, guard):
    secret = tmp_path / "secret"
    secret.mkdir()
    (secret / "k").write_text("v", encoding="utf-8")
    with pytest.raises(PathError):
        guard.resolve_read(str(ws) + "\\..\\secret\\k")
    sub = ws / "sub"
    sub.mkdir()
    with pytest.raises(PathError):
        guard.resolve_read(str(sub) + "\\..\\..\\secret\\k")


def test_symlink_escape_is_rejected(ws, tmp_path, guard):
    secret = tmp_path / "cfg" / "secret"
    secret.mkdir(parents=True)
    (secret / "k").write_text("v", encoding="utf-8")
    link = ws / "link"
    try:
        link.symlink_to(secret, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("no permission to create symlinks on this runner")
    with pytest.raises(PathError):
        guard.resolve_read(str(link / "k"))
    assert guard.is_hidden(resolve_real(str(link))) is True


def test_junction_escape_is_rejected(ws, tmp_path, guard):
    secret = tmp_path / "cfg" / "jsecret"
    secret.mkdir(parents=True)
    (secret / "k").write_text("v", encoding="utf-8")
    link = ws / "jlink"
    proc = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(secret)],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        pytest.skip("junction creation failed")
    with pytest.raises(PathError):
        guard.resolve_read(str(link / "k"))
    assert guard.is_hidden(resolve_real(str(link))) is True


def test_git_hooks_and_config_read_allowed_but_write_blocked(ws, guard):
    git_dir = ws / ".git"
    hooks_dir = git_dir / "hooks"
    hooks_dir.mkdir(parents=True)
    cfg = git_dir / "config"
    hook = hooks_dir / "pre-commit"
    cfg.write_text("[core]\n", encoding="utf-8")
    hook.write_text("#!/bin/sh\n", encoding="utf-8")

    # Reading is allowed
    assert guard.resolve_read(str(cfg))
    assert guard.resolve_read(str(hook))

    # Writing is blocked
    with pytest.raises(PathError):
        guard.resolve_write(str(cfg))
    with pytest.raises(PathError):
        guard.resolve_write(str(hook))


def test_multiple_roots_and_case_insensitivity(tmp_path):
    alpha = tmp_path / "Alpha"
    alpha.mkdir()
    (alpha / "f").write_text("v", encoding="utf-8")
    ws2 = tmp_path / "ws2"
    ws2.mkdir()
    guard = PathGuard([str(alpha).upper(), str(ws2)], [])
    first = guard.resolve_read(str(alpha / "f"))
    second = guard.resolve_read(str(alpha / "F"))
    assert first == second
    assert first.endswith("alpha\\f")
    # not-yet-existing files inside a root resolve fine (needed for writes)
    assert guard.resolve_read(str(ws2 / "g.txt")).endswith("ws2\\g.txt")


def test_roots_attribute_is_resolved(tmp_path):
    ws = tmp_path / "WS"
    ws.mkdir()
    guard = PathGuard([str(ws).upper()], [])
    assert guard.roots == [resolve_real(str(ws))]


def test_messages_are_translated(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    guard = PathGuard([str(ws)], [], lang="zh")
    with pytest.raises(PathError, match="绝对路径"):
        guard.resolve_read("rel")
    with pytest.raises(PathError, match="根目录"):
        guard.resolve_read(str(tmp_path / "x.txt"))


def test_sensitive_paths_content(tmp_path):
    if sys.platform != "win32":
        pytest.skip("Windows environment variables required")
    cfg = tmp_path / "cfg"
    out = sensitive_paths(cfg)
    lowered = [p.lower() for p in out]
    home = os.environ.get("USERPROFILE") or str(Path.home())
    for item in POSIX_SENSITIVE:
        expected = resolve_real(os.path.join(home, item))
        assert expected.lower() in lowered
    for var in ("APPDATA", "LOCALAPPDATA"):
        base = os.environ.get(var)
        expected = resolve_real(os.path.join(base, "Microsoft", "Credentials"))
        assert expected.lower() in lowered
    assert resolve_real(str(cfg)).lower() in lowered
    assert len(POSIX_SENSITIVE) == 17
    assert len(out) == len(POSIX_SENSITIVE) + 3


def test_sensitive_paths_without_config_dir():
    if sys.platform != "win32":
        pytest.skip("Windows environment variables required")
    out = sensitive_paths(None)
    assert len(out) == len(POSIX_SENSITIVE) + 2


def test_extended_prefix_cannot_bypass(ws, tmp_path, guard):
    f = ws / "b.txt"
    f.write_text("v", encoding="utf-8")
    assert guard.resolve_read("\\\\?\\" + str(f)).endswith("ws\\b.txt")
    secret = tmp_path / "cfg" / "s.txt"
    with pytest.raises(PathError, match="sensitive"):
        guard.resolve_read("\\\\?\\" + str(secret))


def test_83_short_name_cannot_bypass(tmp_path):
    if sys.platform != "win32":
        pytest.skip("Windows only")
    root = tmp_path / "root"
    root.mkdir()
    secret = tmp_path / "sensitive_area_dir"
    secret.mkdir()
    short = short_path_of(str(secret))
    if os.path.normcase(short) == os.path.normcase(str(secret)):
        pytest.skip("8.3 short names are disabled on this volume")
    guard = PathGuard([str(root)], [str(secret)])
    with pytest.raises(PathError, match="sensitive"):
        guard.resolve_read(short + "\\k")


def test_subst_drive_cannot_bypass(tmp_path):
    if sys.platform != "win32":
        pytest.skip("Windows only")
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.txt").write_text("v", encoding="utf-8")
    guard = PathGuard([str(ws)], [])
    drive = mount_subst(str(tmp_path))
    if drive is None:
        pytest.skip("subst is unavailable on this runner")
    try:
        assert guard.resolve_read(drive + "\\ws\\a.txt").endswith("ws\\a.txt")
        with pytest.raises(PathError, match="outside"):
            guard.resolve_read(drive + "\\outside.txt")
    finally:
        unmount_subst(drive)


def test_unrestricted_allows_outside_relative_tilde_and_sensitive(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("out", encoding="utf-8")
    secret = tmp_path / "cfg" / "secret.txt"
    secret.parent.mkdir(parents=True)
    secret.write_text("sec", encoding="utf-8")
    git_cfg = ws / ".git" / "config"
    git_cfg.parent.mkdir(parents=True)
    git_cfg.write_text("[core]\n", encoding="utf-8")

    guard = PathGuard([str(ws)], [str(secret.parent)], unrestricted=True, default_base=str(ws))
    assert guard.resolve_read(str(outside)) == resolve_real(str(outside))
    assert guard.resolve_write(str(outside)) == resolve_real(str(outside))
    assert guard.resolve_read("sub\\file.txt") == resolve_real(str(ws / "sub" / "file.txt"))
    assert guard.resolve_read("~\\demo.txt") == resolve_real(os.path.expanduser("~\\demo.txt"))
    assert guard.resolve_read(str(secret)) == resolve_real(str(secret))
    assert guard.resolve_write(str(secret)) == resolve_real(str(secret))
    assert guard.resolve_write(str(git_cfg)) == resolve_real(str(git_cfg))
    assert guard.is_hidden(resolve_real(str(secret))) is False
    assert guard.workspace_for(str(outside)) is not None
    with pytest.raises(PathError, match="absolute"):
        guard.resolve_read("   ")
