"""Tests for the dispatcher and the file/search/info tools.

Every call goes through ``Dispatcher.call`` so the scenarios below also
exercise session binding, audit entries and error normalization.
"""

from __future__ import annotations

import base64
import json

import pytest

from gwb.config import Config
from gwb.context import AppContext
from gwb.files.access import PathGuard
from gwb.runtime.audit import AuditLog
from gwb.runtime.session import (
    SessionStore,
    bind_session,
    current_session_id,
    reset_session,
)
from gwb.security.approvals import Approvals
from gwb.tools.dispatcher import Dispatcher, HANDLERS


# --- fixtures and helpers -----------------------------------------------------


@pytest.fixture
def ctx(ws, tmp_path):
    """An AppContext rooted at *ws* with a test config directory.

    The sensitive list holds ``tmp_path/cfg`` (the test config dir)
    and ``ws/.ssh`` — the latter is what the list_dir hiding scenario
    needs inside the workspace, mirroring how ``sensitive_paths``
    hides ``~/.ssh`` in production.
    """
    return AppContext(
        config=Config(
            connect="local",
            listen_port=7676,
            workspace=[str(ws)],
            language="en",
        ),
        guard=PathGuard([str(ws)], [str(tmp_path / "cfg"), str(ws / ".ssh")]),
        sessions=SessionStore(7200),
        audit=AuditLog(200),
        approvals=Approvals(),
        lang="en",
    )


def _seed(ws):
    """A small workspace: a.txt (foo on line 2), src/a.py, .ssh/k."""
    (ws / "a.txt").write_text("hello\nfoo\n", encoding="utf-8")
    src = ws / "src"
    src.mkdir(exist_ok=True)
    (src / "a.py").write_text("x = 1\n", encoding="utf-8")
    ssh = ws / ".ssh"
    ssh.mkdir(exist_ok=True)
    (ssh / "k").write_text("k", encoding="utf-8")


async def call(ctx, name, **args):
    """Call a tool through the dispatcher; return ``(blocks, is_error)``."""
    return await Dispatcher(ctx, HANDLERS).call(name, args)


async def as_session(sid, ctx, name, **args):
    """Call a tool with session *sid* bound for the duration of the call."""
    token = bind_session(sid)
    try:
        return await call(ctx, name, **args)
    finally:
        reset_session(token)


# --- read_file -----------------------------------------------------------------


async def test_read_file_returns_numbered_lines(ctx, ws):
    _seed(ws)
    blocks, err = await call(ctx, "read_file", Path=str(ws / "a.txt"))
    assert err is False
    assert blocks[0]["type"] == "text"
    assert blocks[0]["text"].startswith("1\thello")

    blocks, err = await call(ctx, "read_file", Path=str(ws / "src"))
    assert err is True
    assert "directory" in blocks[0]["text"]


async def test_read_file_rejects_unusable_paths(ctx, ws, tmp_path):
    _seed(ws)
    # A single leading slash is not a Windows absolute path.
    blocks, err = await call(ctx, "read_file", Path="/outside.txt")
    assert err is True
    assert "absolute" in blocks[0]["text"]

    blocks, err = await call(ctx, "read_file", Path="relative.txt")
    assert err is True
    assert "absolute" in blocks[0]["text"]

    # A real absolute path, but outside every workspace root.
    outside = tmp_path / "outside.txt"
    outside.write_text("x", encoding="utf-8")
    blocks, err = await call(ctx, "read_file", Path=str(outside))
    assert err is True
    assert "outside" in blocks[0]["text"]

    # Inside the blacklisted config directory.
    blocks, err = await call(ctx, "read_file", Path=str(tmp_path / "cfg" / "k"))
    assert err is True
    assert "protected" in blocks[0]["text"]
    assert "sensitive" in blocks[0]["text"]


async def test_read_image_returns_image_block_and_safe_audit(ctx, ws):
    # PNG signature plus an IHDR chunk header: the NUL bytes make the
    # reader treat it as binary and the magic marks it as an image.
    png = b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR" + b"\x00" * 16
    (ws / "a.png").write_bytes(png)
    blocks, err = await call(ctx, "read_file", Path=str(ws / "a.png"))
    assert err is False
    assert blocks[0]["type"] == "image"
    assert blocks[0]["mimeType"] == "image/png"

    entry = ctx.audit.recent()[-1]
    assert entry["ok"] is True
    # The audit summary records the base64 length, never the body.
    assert "data" not in entry["result"]
    assert base64.b64encode(png).decode("ascii") not in entry["result"]
    assert "bytes" in entry["result"]


# --- write_file / edit_file ------------------------------------------------------


async def test_write_file_creates_and_existing_needs_overwrite(ctx, ws):
    p = ws / "new" / "d" / "f.txt"
    blocks, err = await as_session("S1", ctx, "write_file", Path=str(p), Content="x")
    assert err is False
    assert p.read_text(encoding="utf-8") == "x"

    blocks, err = await as_session("S1", ctx, "write_file", Path=str(p), Content="y")
    assert err is True
    assert p.read_text(encoding="utf-8") == "x"
    assert ctx.audit.recent()[-1]["ok"] is False


async def test_write_claims_are_enforced_across_sessions(ctx, ws):
    ctx.config.session_claims = "strict"
    b = ws / "a" / "b.txt"
    blocks, err = await as_session("S1", ctx, "write_file", Path=str(b), Content="x")
    assert err is False

    # S2 cannot take the claimed path itself...
    blocks, err = await as_session("S2", ctx, "write_file", Path=str(b), Content="x")
    assert err is True
    assert "S1" in blocks[0]["text"]
    assert "claimed" in blocks[0]["text"]

    # ...nor an ancestor directory...
    blocks, err = await as_session("S2", ctx, "write_file", Path=str(ws / "a"), Content="x")
    assert err is True

    # ...nor a path below the claimed file (the claim fires, or the
    # path turns out invalid once it hits the filesystem).
    blocks, err = await as_session(
        "S2", ctx, "write_file", Path=str(b / "child.txt"), Content="x"
    )
    assert err is True

    # An unrelated path is free for S2...
    blocks, err = await as_session(
        "S2", ctx, "write_file", Path=str(ws / "other.txt"), Content="x"
    )
    assert err is False

    # ...and S1 keeps its own claim writable.
    blocks, err = await as_session(
        "S1", ctx, "write_file", Path=str(b), Content="z", Overwrite=True
    )
    assert err is False
    assert b.read_text(encoding="utf-8") == "z"


async def test_artifact_metadata_is_accepted_and_ignored(ctx, ws):
    p = ws / "new" / "d" / "f.txt"
    blocks, err = await call(
        ctx, "write_file", Path=str(p), Content="x", ArtifactMetadata={"id": "a1"}
    )
    assert err is False
    assert p.read_text(encoding="utf-8") == "x"

    blocks, err = await call(
        ctx, "write_file", Path=str(p), Content="y", Overwrite=True, ArtifactMetadata=None
    )
    assert err is False
    assert p.read_text(encoding="utf-8") == "y"

    q = ws / "e.txt"
    q.write_text("aaa\n", encoding="utf-8")
    blocks, err = await call(
        ctx,
        "edit_file",
        Path=str(q),
        Target="aaa",
        Replacement="b",
        ArtifactMetadata={"id": "e1"},
    )
    assert err is False
    assert q.read_text(encoding="utf-8") == "b\n"


async def test_edit_file_replaces_and_claims(ctx, ws):
    ctx.config.session_claims = "strict"
    p = ws / "e.txt"
    p.write_text("aaa\nbbb\nccc\n", encoding="utf-8")
    blocks, err = await as_session(
        "S1",
        ctx,
        "edit_file",
        Path=str(p),
        Target="bbb",
        Replacement="X",
        ArtifactMetadata=None,
    )
    assert err is False
    assert p.read_text(encoding="utf-8") == "aaa\nX\nccc\n"

    blocks, err = await as_session(
        "S1", ctx, "edit_file", Path=str(p), Target="zzz", Replacement="Y"
    )
    assert err is True
    assert "not found" in blocks[0]["text"]

    # The edit claimed the path for S1: S2's edit is rejected.
    assert ctx.sessions.get("S1").claims.conflict(str(p))
    blocks, err = await as_session(
        "S2", ctx, "edit_file", Path=str(p), Target="aaa", Replacement="Y"
    )
    assert err is True
    assert "S1" in blocks[0]["text"]


# --- list_dir / grep_search / find_by_name ---------------------------------------


async def test_list_dir_lists_entries_and_hides_sensitive(ctx, ws):
    _seed(ws)
    blocks, err = await call(ctx, "list_dir", Path=str(ws))
    assert err is False
    listing = blocks[0]["text"]
    assert "src/" in listing
    assert "a.txt" in listing
    assert ".ssh" not in listing

    blocks, err = await call(ctx, "list_dir", Path=str(ws / "a.txt"))
    assert err is True
    assert "directory" in blocks[0]["text"]


async def test_grep_search_reports_hits_and_bad_regex(ctx, ws):
    _seed(ws)
    blocks, err = await call(ctx, "grep_search", Path=str(ws), Query="foo")
    assert err is False
    assert ":2:" in blocks[0]["text"]

    blocks, err = await call(ctx, "grep_search", Path=str(ws), Query="[", IsRegex=True)
    assert err is True
    assert "regular expression" in blocks[0]["text"]

    blocks, err = await call(ctx, "grep_search", Path=str(ws), Query="")
    assert err is True

    blocks, err = await call(ctx, "grep_search", Path=str(ws), Query="no-such-thing")
    assert err is False
    assert "[no matches]" in blocks[0]["text"]


async def test_find_by_name_globs_and_reports_no_matches(ctx, ws):
    _seed(ws)
    blocks, err = await call(ctx, "find_by_name", Path=str(ws), Pattern="*.py")
    assert err is False
    assert "a.py" in blocks[0]["text"]

    blocks, err = await call(ctx, "find_by_name", Path=str(ws), Pattern="*.zzz")
    assert err is False
    assert "[no matches]" in blocks[0]["text"]


# --- server_info ------------------------------------------------------------------


async def test_server_info_is_parseable_json(ctx):
    blocks, err = await call(ctx, "server_info")
    assert err is False
    info = json.loads(blocks[0]["text"])
    assert "connect" in info
    assert info["connect"] == "local"
    assert info["local_url"].endswith("/mcp")
    assert isinstance(info["workspace"], list)
    assert "public_url" in info


# --- dispatcher --------------------------------------------------------------------


def test_tool_names_follow_registration_order(ctx):
    assert Dispatcher(ctx, HANDLERS).tool_names() == [
        "read_file",
        "write_file",
        "edit_file",
        "apply_patch",
        "list_dir",
        "read_files",
        "code_outline",
        "project_summary",
        "memory_read",
        "memory_update",
        "grep_search",
        "find_by_name",
        "run_command",
        "manage_task",
        "server_info",
        "desktop_snapshot",
        "desktop_act",
        "browser_inspect",
        "browser_act",
        "schedule_task",
        "rules_skills",
        "mcp_bridge",
        "web_fetch",
        "notify_user",
        "gemini_web_agents",
        "git_worktree",
        "autopilot_run",
        "dual_pipeline",
        "goal_loop",
        "task_watcher",
        "swarm_board",
        "workspace_checkpoint",
    ]


async def test_unknown_tool_is_an_audited_error(ctx):
    blocks, err = await call(ctx, "nope", Anything="x")
    assert err is True
    assert "Unknown tool" in blocks[0]["text"]
    entry = ctx.audit.recent()[-1]
    assert entry["ok"] is False
    assert entry["tool"] == "nope"


async def test_unexpected_exception_becomes_internal_error(ctx):
    async def boom(ctx_, args):
        raise RuntimeError("secret detail that must stay hidden")

    blocks, err = await Dispatcher(ctx, {"boom": boom}).call("boom", {})
    assert err is True
    assert blocks[0]["text"] == "internal error: RuntimeError"
    assert "secret" not in blocks[0]["text"]
    assert ctx.audit.recent()[0]["ok"] is False


async def test_every_call_is_audited_under_the_bound_session(ctx, ws):
    _seed(ws)
    before = len(ctx.audit.recent())

    blocks, err = await as_session("S1", ctx, "read_file", Path=str(ws / "a.txt"))
    assert err is False
    assert len(ctx.audit.recent()) == before + 1
    entry = ctx.audit.recent()[-1]
    assert entry["session"] == "S1"
    assert entry["tool"] == "read_file"
    assert entry["ok"] is True
    # The summarized text (tab escaped by repr) reached the log.
    assert "hello" in entry["result"]

    blocks, err = await as_session("S1", ctx, "find_by_name", Path=str(ws), Pattern="*.py")
    assert err is False
    assert len(ctx.audit.recent()) == before + 2
    assert ctx.audit.recent()[-1]["session"] == "S1"


async def test_call_binds_explicit_session_id_and_restores(ctx, ws):
    _seed(ws)
    blocks, err = await Dispatcher(ctx, HANDLERS).call(
        "list_dir", {"Path": str(ws)}, "S9"
    )
    assert err is False
    assert ctx.audit.recent()[-1]["session"] == "S9"
    # The binding only lived for the duration of the call.
    assert current_session_id() == "stateless"


# --- parameter reading ---------------------------------------------------------------


async def test_numeric_string_and_native_int_params(ctx, ws):
    (ws / "a.txt").write_text("one\ntwo\nthree\n", encoding="utf-8")

    blocks, err = await call(
        ctx, "read_file", Path=str(ws / "a.txt"), StartLine="2", EndLine="3"
    )
    assert err is False
    assert blocks[0]["text"].startswith("2\ttwo")
    assert "3\tthree" in blocks[0]["text"]

    blocks, err = await call(ctx, "read_file", Path=str(ws / "a.txt"), StartLine="x")
    assert err is True
    assert "must be an integer" in blocks[0]["text"]

    blocks, err = await call(ctx, "read_file", Path=str(ws / "a.txt"), ByteOffset=1.5)
    assert err is True
    assert "must be an integer" in blocks[0]["text"]

    blocks, err = await call(ctx, "read_file", Path=str(ws / "a.txt"), StartLine=2)
    assert err is False
    assert blocks[0]["text"].startswith("2\ttwo")


async def test_missing_required_argument(ctx):
    blocks, err = await call(ctx, "read_file")
    assert err is True
    assert "Path is required" in blocks[0]["text"]


async def test_bool_params_accept_true_false_strings(ctx, ws):
    p = ws / "s.txt"
    p.write_text("a\n", encoding="utf-8")

    blocks, err = await call(
        ctx, "write_file", Path=str(p), Content="b", Overwrite="true"
    )
    assert err is False
    assert p.read_text(encoding="utf-8") == "b"

    blocks, err = await call(
        ctx, "write_file", Path=str(p), Content="c", Overwrite="yes"
    )
    assert err is True
    assert "must be a boolean" in blocks[0]["text"]


async def test_read_files_batches_and_reports_errors(ctx, ws):
    (ws / "a.txt").write_text("alpha\n", encoding="utf-8")
    (ws / "b.txt").write_text("beta\n", encoding="utf-8")
    blocks, err = await call(
        ctx,
        "read_files",
        Paths=[str(ws / "a.txt"), str(ws / "b.txt"), str(ws / "missing.txt")],
    )
    assert err is False
    out = blocks[0]["text"]
    assert "1\talpha" in out
    assert "1\tbeta" in out
    assert "ERROR:" in out


async def test_project_summary_lists_tree_and_skips_sensitive(ctx, ws):
    import json

    (ws / "src").mkdir()
    (ws / "src" / "main.py").write_text("print(1)\n", encoding="utf-8")
    (ws / "__pycache__").mkdir()
    (ws / "__pycache__" / "x.pyc").write_bytes(b"x")
    blocks, err = await call(ctx, "project_summary", Path=str(ws), MaxDepth=2)
    assert err is False
    data = json.loads(blocks[0]["text"])
    assert "src/" in data["entries"]
    assert "src/main.py" in data["entries"]
    assert "__pycache__/" not in data["entries"]
