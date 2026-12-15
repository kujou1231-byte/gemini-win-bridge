r"""Exact-match string editing for gwb.

``edit_file`` expects an already-resolved real path (the output of
``PathGuard.resolve_write``); this module performs no whitelist or
blacklist checks of its own.  The file is read strictly as UTF-8 —
anything else (GBK, real binary data) is refused rather than corrupted
— and the actual write always goes through
:func:`~gwb.files.write.atomic_write`.

Line endings are preserved: the text is normalized to ``\n`` for
matching, and re-expanded to ``\r\n`` afterwards when the file used
CRLF.  A leading UTF-8 BOM survives the edit untouched.  Both the
target and the replacement are normalized the same way, so a target
written with LF newlines still matches inside a CRLF file.
"""

from __future__ import annotations

from gwb.files.paths import PathError
from gwb.files.write import atomic_write

#: UTF-8 byte-order mark, preserved across the edit.
_BOM = b"\xef\xbb\xbf"


def edit_file(
    path: str,
    target: str,
    replacement: str,
    replace_all: bool,
    before_write: object | None = None,
) -> str:
    """Replace *target* with *replacement* in *path*; return a summary.

    - The file must decode strictly as UTF-8 (BOM allowed); otherwise
      :class:`~gwb.files.paths.PathError` is raised and nothing is
      written.
    - ``target`` must occur exactly once, unless ``replace_all`` is
      set; zero occurrences and ambiguous matches are both errors.
    - CRLF line endings and a leading BOM are reproduced byte-exactly.
    """
    raw = _read(path)
    has_bom = raw.startswith(_BOM)
    body = raw[3:] if has_bom else raw
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError as e:
        raise PathError(
            "file is not valid UTF-8; edit refused to avoid corruption"
        ) from e
    if "\x00" in text:
        raise PathError(
            "file contains NUL bytes; edit refused to avoid corruption"
        )
    crlf_count = text.count("\r\n")
    lf_only_count = text.count("\n") - crlf_count
    use_crlf = crlf_count > 0 and crlf_count >= lf_only_count
    norm = text.replace("\r\n", "\n")
    t = target.replace("\r\n", "\n")
    r = replacement.replace("\r\n", "\n")
    n = norm.count(t)
    if n == 0:
        raise PathError("Target not found in file")
    if n > 1 and not replace_all:
        raise PathError(
            f"Target matches {n} times; "
            "add surrounding context or set ReplaceAll=true"
        )
    if crlf_count > 0 and lf_only_count > 0 and text.count(target) == n:
        out = text.replace(target, replacement) if replace_all else text.replace(target, replacement, 1)
    else:
        out = norm.replace(t, r) if replace_all else norm.replace(t, r, 1)
        if use_crlf:
            out = out.replace("\n", "\r\n")
    data = (_BOM if has_bom else b"") + out.encode("utf-8")
    if callable(before_write):
        before_write(path)
    atomic_write(path, data)
    return f"replaced {n if replace_all else 1} occurrence(s) in {path}"


def _read(path: str) -> bytes:
    """Read the whole file, wrapping ``OSError`` in :class:`PathError`."""
    try:
        with open(path, "rb") as f:
            return f.read()
    except OSError as e:
        raise PathError(f"cannot read {path}: {e.strerror or e}") from e
