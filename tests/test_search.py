r"""Tests for gwb.files.search: list_dir, grep_search, find_by_name."""

from __future__ import annotations

import os

import pytest

from gwb.files.access import PathGuard
from gwb.files.paths import PathError, resolve_real
from gwb.files.search import find_by_name, grep_search, list_dir
from gwb.constants import LIST_DIR_MAX, GREP_MAX_HITS, FIND_MAX_HITS


@pytest.fixture
def tree(ws):
    """The brief's fixture tree: mixed case, node_modules, NUL file."""
    src = ws / "src"
    src.mkdir()
    (src / "a.py").write_bytes(b"alpha\nfoo bar\n")
    (src / "b.TS").write_bytes(b"FOO\n")
    (ws / "node_modules" / "x").mkdir(parents=True)
    (ws / "node_modules" / "x" / "c.js").write_bytes(b"foo\n")
    (ws / "d.txt").write_bytes(b"foo\x00bar\n")
    return ws


# --- list_dir ----------------------------------------------------------------


def test_list_dir_lists_and_marks_directories(tree, guard):
    out = list_dir(guard, str(tree))
    assert out.splitlines() == ["d.txt", "node_modules/", "src/"]


def test_list_dir_subdirectory(tree, guard):
    out = list_dir(guard, str(tree / "src"))
    assert out.splitlines() == ["a.py", "b.TS"]


def test_list_dir_rejects_non_directory(tree, guard):
    with pytest.raises(ValueError, match="not a directory"):
        list_dir(guard, str(tree / "d.txt"))


def test_list_dir_outside_workspace_raises(tree, guard, tmp_path):
    with pytest.raises(PathError):
        list_dir(guard, str(tmp_path))


def test_list_dir_hides_sensitive_entries(ws, tmp_path):
    (ws / "keep.txt").write_text("x", encoding="utf-8")
    (ws / ".ssh").mkdir()
    (ws / ".ssh" / "id_rsa").write_text("k", encoding="utf-8")
    guard = PathGuard([str(ws)], [resolve_real(str(ws / ".ssh"))])
    out = list_dir(guard, str(ws))
    assert out.splitlines() == ["keep.txt"]


def test_list_dir_truncates_at_limit(ws, guard):
    for i in range(LIST_DIR_MAX + 1):
        (ws / f"f{i:04}.txt").write_text("x", encoding="utf-8")
    out = list_dir(guard, str(ws))
    lines = out.splitlines()
    assert len(lines) == LIST_DIR_MAX + 1
    assert lines[0] == "f0000.txt"
    assert lines[-1] == f"[truncated at {LIST_DIR_MAX} entries]"


# --- grep_search ---------------------------------------------------------------


def test_grep_case_sensitive_literal(tree, guard):
    out = grep_search(guard, str(tree), "foo", False, False)
    assert out.endswith("src" + os.sep + "a.py:2:foo bar")
    assert len(out.splitlines()) == 1


def test_grep_case_insensitive_matches_uppercase(tree, guard):
    out = grep_search(guard, str(tree), "foo", True, False)
    assert f"src{os.sep}b.TS:1:FOO" in out.splitlines()
    assert f"src{os.sep}a.py:2:foo bar" in out


def test_grep_regex_mode(tree, guard):
    out = grep_search(guard, str(tree), "f.o", False, True)
    assert out == "src" + os.sep + "a.py:2:foo bar"


def test_grep_literal_dot_is_not_regex(tree, guard):
    assert grep_search(guard, str(tree), "f.o", False, False) == ""


def test_grep_no_match_returns_empty_string(tree, guard):
    assert grep_search(guard, str(tree), "zzz", False, False) == ""


def test_grep_outside_workspace_raises(tree, guard, tmp_path):
    with pytest.raises(PathError):
        grep_search(guard, str(tmp_path), "foo", False, False)


def test_grep_truncates_at_limit(ws, guard):
    (ws / "big.txt").write_bytes(
        b"".join(b"foo\n" for _ in range(GREP_MAX_HITS + 50))
    )
    out = grep_search(guard, str(ws), "foo", False, False)
    lines = out.splitlines()
    assert len(lines) == GREP_MAX_HITS + 1
    assert lines[0] == "big.txt:1:foo"
    assert lines[-1] == f"[truncated at {GREP_MAX_HITS} hits]"


def test_grep_skips_sensitive_subtree(ws):
    (ws / "keep.txt").write_text("foo here\n", encoding="utf-8")
    (ws / ".ssh").mkdir()
    (ws / ".ssh" / "config").write_text("foo secret\n", encoding="utf-8")
    guard = PathGuard([str(ws)], [resolve_real(str(ws / ".ssh"))])
    assert grep_search(guard, str(ws), "foo", False, False) == (
        "keep.txt:1:foo here"
    )


# --- find_by_name --------------------------------------------------------------


def test_find_by_simple_name_pattern(tree, guard):
    out = find_by_name(guard, str(tree), "*.py")
    assert out.splitlines() == ["src" + os.sep + "a.py"]


def test_find_by_path_pattern_case_insensitive(tree, guard):
    out = find_by_name(guard, str(tree), "src/**/*.ts")
    assert out.splitlines() == ["src" + os.sep + "b.TS"]


def test_find_path_pattern_star_star_matches_zero_dirs(tree, guard):
    out = find_by_name(guard, str(tree), "src/**")
    assert set(out.splitlines()) == {
        "src" + os.sep + "a.py",
        "src" + os.sep + "b.TS",
    }


def test_find_simple_pattern_is_case_sensitive(tree, guard):
    assert find_by_name(guard, str(tree), "*.ts") == ""


def test_find_no_match_returns_empty_string(tree, guard):
    assert find_by_name(guard, str(tree), "*.zzz") == ""


def test_find_truncates_at_limit(ws, guard):
    for i in range(FIND_MAX_HITS + 20):
        (ws / f"m{i:04}.txt").write_text("x", encoding="utf-8")
    out = find_by_name(guard, str(ws), "m*.txt")
    lines = out.splitlines()
    assert len(lines) == FIND_MAX_HITS + 1
    assert lines[-1] == f"[truncated at {FIND_MAX_HITS} hits]"
    assert all(line.startswith("m") for line in lines[:-1])


def test_search_time_budget_returns_partial_with_note(tree, guard, monkeypatch):
    from gwb.files import search

    monkeypatch.setattr(search, "SEARCH_TIME_BUDGET_S", -1.0)
    out_find = find_by_name(guard, str(tree), "*.py")
    out_grep = grep_search(guard, str(tree), "foo", False, False)
    assert "time budget" in out_find
    assert "time budget" in out_grep
