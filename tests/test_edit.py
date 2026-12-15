r"""Tests for gwb.files.edit: exact-match replacement, BOM/CRLF preservation."""

from __future__ import annotations

import pytest

from gwb.files.edit import edit_file
from gwb.files.paths import PathError


def test_lf_file_replacement_with_newline(tmp_path):
    p = tmp_path / "f.txt"
    p.write_bytes(b"aaa\nbbb\nccc\n")
    result = edit_file(str(p), "bbb", "X\nY", False)
    assert p.read_bytes() == b"aaa\nX\nY\nccc\n"
    assert result == f"replaced 1 occurrence(s) in {p}"


def test_crlf_file_replacement_expanded_to_crlf(tmp_path):
    p = tmp_path / "f.txt"
    p.write_bytes(b"aaa\r\nbbb\r\nccc\r\n")
    edit_file(str(p), "bbb", "X\nY", False)
    assert p.read_bytes() == b"aaa\r\nX\r\nY\r\nccc\r\n"


def test_crlf_file_target_written_with_lf(tmp_path):
    p = tmp_path / "f.txt"
    p.write_bytes(b"aaa\r\nbbb\r\nccc\r\n")
    edit_file(str(p), "aaa\nbbb", "Q", False)
    assert p.read_bytes() == b"Q\r\nccc\r\n"


def test_bom_and_chinese_preserved_bytewise(tmp_path):
    p = tmp_path / "u.txt"
    p.write_bytes(b"\xef\xbb\xbf" + "中文\n第二行\n".encode("utf-8"))
    edit_file(str(p), "第二行", "替换行", False)
    assert p.read_bytes() == b"\xef\xbb\xbf" + "中文\n替换行\n".encode("utf-8")


def test_two_matches_without_replace_all_refused(tmp_path):
    p = tmp_path / "f.txt"
    p.write_bytes(b"aa\nx\nbb\nx\ncc\n")
    with pytest.raises(PathError, match=r"Target matches 2 times"):
        edit_file(str(p), "x", "y", False)
    assert p.read_bytes() == b"aa\nx\nbb\nx\ncc\n"  # unchanged


def test_two_matches_with_replace_all_replaces_both(tmp_path):
    p = tmp_path / "f.txt"
    p.write_bytes(b"aa\nx\nbb\nx\ncc\n")
    result = edit_file(str(p), "x", "y", True)
    assert p.read_bytes() == b"aa\ny\nbb\ny\ncc\n"
    assert result == f"replaced 2 occurrence(s) in {p}"


def test_gbk_file_refused_and_unchanged(tmp_path):
    p = tmp_path / "g.txt"
    original = "中文".encode("gbk")
    p.write_bytes(original)
    with pytest.raises(PathError, match="not valid UTF-8"):
        edit_file(str(p), "中文", "x", False)
    assert p.read_bytes() == original


def test_nul_file_refused_and_unchanged(tmp_path):
    p = tmp_path / "n.txt"
    original = b"foo\x00bar\n"
    p.write_bytes(original)
    with pytest.raises(PathError, match="NUL"):
        edit_file(str(p), "foo", "x", False)
    assert p.read_bytes() == original


def test_target_not_found(tmp_path):
    p = tmp_path / "f.txt"
    p.write_bytes(b"aaa\nbbb\n")
    with pytest.raises(PathError, match="Target not found in file"):
        edit_file(str(p), "zzz", "x", False)
    assert p.read_bytes() == b"aaa\nbbb\n"


def test_missing_file_wrapped(tmp_path):
    with pytest.raises(PathError, match="cannot read"):
        edit_file(str(tmp_path / "missing.txt"), "a", "b", False)


def test_literal_dot_not_treated_as_regex(tmp_path):
    p = tmp_path / "f.txt"
    p.write_bytes(b"foo bar\nf.o\n")
    edit_file(str(p), "f.o", "F", False)
    assert p.read_bytes() == b"foo bar\nF\n"


def test_edit_file_mixed_line_endings_preserves_majority_lf(tmp_path):
    p = tmp_path / "mix.txt"
    p.write_bytes(b"line1\nline2\r\nline3\nline4\nline5\n")
    edit_file(str(p), "line4", "LINE4", False)
    assert p.read_bytes() == b"line1\nline2\r\nline3\nLINE4\nline5\n"
