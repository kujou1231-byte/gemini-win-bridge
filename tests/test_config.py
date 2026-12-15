"""Tests for gwb.config: defaults, validation, persistence, and setters."""

from pathlib import Path

import pytest

from gwb.config import (
    ConfigError,
    config_dir,
    config_path,
    load_config,
    parse_config,
    save_config,
    set_config_value,
)

ABS = "C:\\work"
ABS2 = "D:\\data"


@pytest.fixture
def cfg_dir(tmp_path, monkeypatch):
    d = tmp_path / "cfg"
    monkeypatch.setenv("GWB_CONFIG_DIR", str(d))
    return d


def test_defaults(cfg_dir):
    cfg = parse_config({"workspace": [ABS]})
    assert cfg.connect == "local"
    assert cfg.listen_port == 7676
    assert cfg.hold_ms == 45000
    assert cfg.shell == "git-bash"
    assert cfg.bind_host() == "127.0.0.1"
    assert cfg.is_remote() is False


def test_multi_root_public(cfg_dir):
    ws = [ABS, ABS2]
    cfg = parse_config(
        {"connect": "public", "publicBaseUrl": "https://example.com", "workspace": ws}
    )
    assert cfg.workspace == ws
    assert cfg.bind_host() == "0.0.0.0"
    assert cfg.is_remote() is True


def test_explicit_listen_host_wins(cfg_dir):
    cfg = parse_config({"listenHost": "192.168.1.5", "workspace": [ABS]})
    assert cfg.bind_host() == "192.168.1.5"


@pytest.mark.parametrize(
    "data",
    [
        {"connect": "nope"},
        {"listenPort": 0},
        {"listenPort": 70000},
        {"holdMs": 100},
        {"holdMs": 60000},
        {"connect": "public"},
        {"connect": "tailscale", "publicBaseUrl": "http://example.com"},
        {"shell": "zsh"},
        {"language": "nope"},
        {"workspace": ["relative/path"]},
        {"workspace": []},
    ],
)
def test_invalid_input_raises(cfg_dir, data):
    merged = {**{"workspace": [ABS]}, **data}
    with pytest.raises(ConfigError):
        parse_config(merged)


def test_save_then_load_roundtrip(cfg_dir):
    cfg = parse_config({"listenPort": 7700, "workspace": [ABS]})
    save_config(cfg)
    loaded = load_config()
    assert loaded is not None
    assert loaded.listen_port == 7700
    assert loaded.to_json() == cfg.to_json()


def test_load_missing_file_returns_none(cfg_dir):
    assert load_config() is None


def test_set_config_value_persists(cfg_dir):
    cfg = set_config_value("shell", "cmd")
    assert cfg.shell == "cmd"
    assert load_config().shell == "cmd"

    cfg = set_config_value("listenPort", "7801")
    assert cfg.listen_port == 7801
    assert load_config().listen_port == 7801


def test_set_config_value_rejects_bad_input(cfg_dir):
    with pytest.raises(ConfigError):
        set_config_value("listenPort", "abc")
    with pytest.raises(ConfigError):
        set_config_value("nope", "x")


def test_empty_data_defaults_to_home(cfg_dir):
    assert parse_config({}).workspace == [str(Path.home())]


def test_workspace_string_is_wrapped(cfg_dir):
    cfg = parse_config({"workspace": ABS})
    assert cfg.workspace == [ABS]


def test_config_paths_honor_env(cfg_dir):
    assert config_dir() == cfg_dir
    assert config_path() == cfg_dir / "config.json"


def test_save_creates_secure_directory(cfg_dir):
    save_config(parse_config({"workspace": [ABS]}))
    assert cfg_dir.is_dir()
    assert (cfg_dir / "config.json").is_file()


def test_permission_mode_validation_and_persistence(cfg_dir):
    for mode in ("review", "default", "auto", "turbo"):
        cfg = set_config_value("permissionMode", mode)
        assert cfg.permission_mode == mode
        assert load_config().permission_mode == mode
    with pytest.raises(ConfigError):
        parse_config({"workspace": [ABS], "permissionMode": "unsafe"})


def test_unrestricted_paths_validation_and_persistence(cfg_dir):
    default_cfg = parse_config({"workspace": [ABS]})
    assert default_cfg.unrestricted_paths is False

    cfg = set_config_value("unrestrictedPaths", "true")
    assert cfg.unrestricted_paths is True
    assert load_config().unrestricted_paths is True

    cfg = set_config_value("unrestrictedPaths", "false")
    assert cfg.unrestricted_paths is False
    assert load_config().unrestricted_paths is False

    with pytest.raises(ConfigError):
        parse_config({"workspace": [ABS], "unrestrictedPaths": "yes"})
    with pytest.raises(ConfigError):
        set_config_value("unrestrictedPaths", "maybe")


def test_auto_continue_on_turn_limit_validation_and_persistence(cfg_dir):
    default_cfg = parse_config({"workspace": [ABS]})
    assert default_cfg.auto_continue_on_turn_limit is False

    cfg = set_config_value("autoContinueOnTurnLimit", "true")
    assert cfg.auto_continue_on_turn_limit is True
    assert load_config().auto_continue_on_turn_limit is True

    cfg = set_config_value("autoContinueOnTurnLimit", "false")
    assert cfg.auto_continue_on_turn_limit is False

    with pytest.raises(ConfigError):
        parse_config({"workspace": [ABS], "autoContinueOnTurnLimit": "yes"})
    with pytest.raises(ConfigError):
        set_config_value("autoContinueOnTurnLimit", "maybe")
