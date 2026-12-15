r"""Directory listing and recursive search for gwb.

Every entry point takes a :class:`~gwb.files.access.PathGuard` and a
raw user path; the guard's ``resolve_read`` decides what may be
scanned.  Tree traversal skips the usual build-output directories
(:data:`~gwb.constants.SKIP_DIRS`) and anything inside a sensitive
location, never follows symlinks, and works through the
extended-length form of the root so deep trees are walkable.

The functions return plain text; an empty result is the empty string
(the command layer turns that into ``[no matches]``).
"""

from __future__ import annotations

import fnmatch
import os
import re
import time

from gwb.constants import (
    BINARY_SNIFF_BYTES,
    FIND_MAX_HITS,
    GREP_FILE_MAX_BYTES,
    GREP_LINE_MAX_CHARS,
    GREP_MAX_HITS,
    LIST_DIR_MAX,
    SEARCH_TIME_BUDGET_S,
    SKIP_DIRS,
)
from gwb.files.paths import PathError, long_path, resolve_real


def list_dir(guard, path: str) -> str:
    """List one directory level below *path*.

    Entries inside sensitive locations are hidden.  Directory names
    carry a trailing ``/``; everything is sorted by lowercased name.
    More than ``LIST_DIR_MAX`` entries are cut off and a trailing
    ``[truncated at 500 entries]`` line reports the cut.  A path that
    is not a directory raises :class:`ValueError`.
    """
    real = guard.resolve_read(path)
    if not os.path.isdir(real):
        raise ValueError(f"not a directory: {path}")
    try:
        with os.scandir(long_path(real)) as it:
            entries = [e for e in it if not _is_hidden(guard, e.path)]
    except OSError as e:
        raise PathError(_io_error("list", path, e)) from e
    names = []
    for e in entries:
        try:
            is_dir = e.is_dir(follow_symlinks=False)
        except OSError:
            is_dir = False
        names.append(e.name + ("/" if is_dir else ""))
    names.sort(key=str.lower)
    if len(names) > LIST_DIR_MAX:
        names = names[:LIST_DIR_MAX]
        names.append(f"[truncated at {LIST_DIR_MAX} entries]")
    return "\n".join(names)


def grep_search(
    guard, root: str, query: str, case_insensitive: bool, is_regex: bool
) -> str:
    """Search every line below *root* for *query*; return ``file:line:text``.

    Matching lines are reported as ``relpath:lineno:content`` with the
    content cut at ``GREP_LINE_MAX_CHARS`` characters.  Files larger
    than ``GREP_FILE_MAX_BYTES`` and files whose first
    ``BINARY_SNIFF_BYTES`` contain a NUL byte are skipped, as are
    unreadable files (``OSError`` during the scan).  *query* is a
    literal unless *is_regex*; matching is case-insensitive only when
    *case_insensitive* is set.  At ``GREP_MAX_HITS`` hits the scan
    stops and ``[truncated at 100 hits]`` is appended.
    """
    real = guard.resolve_read(root)
    flags = re.IGNORECASE if case_insensitive else 0
    rx = re.compile(query if is_regex else re.escape(query), flags)
    hits: list[str] = []
    truncated = False
    deadline = time.monotonic() + SEARCH_TIME_BUDGET_S
    timed_out = False
    for dirpath, dirnames, filenames in os.walk(
        long_path(real), followlinks=False
    ):
        if time.monotonic() > deadline:
            timed_out = True
            break
        dirnames[:] = _visible_dirs(guard, dirpath, dirnames)
        rel = _rel(dirpath, real)
        for name in filenames:
            if _is_hidden(guard, os.path.join(dirpath, name)):
                continue
            display = name if rel == "." else rel + os.sep + name
            if _grep_file(os.path.join(dirpath, name), display, rx, hits):
                truncated = True  # hit cap reached: stop scanning
                break
        if truncated:
            break
    out = "\n".join(hits)
    if truncated:
        out += f"\n[truncated at {GREP_MAX_HITS} hits]"
    elif timed_out:
        out += _time_budget_note()
    return out


def find_by_name(guard, root: str, pattern: str) -> str:
    """Find files and directories below *root* whose name matches *pattern*.

    A pattern containing ``/``, ``\\`` or ``**`` is matched against the
    whole relative path (case-insensitively, with ``**`` spanning any
    number of directories); any other pattern is matched against the
    bare entry name with :func:`fnmatch.fnmatchcase` (case-sensitively).
    At ``FIND_MAX_HITS`` matches the walk stops and
    ``[truncated at 100 hits]`` is appended.
    """
    real = guard.resolve_read(root)
    path_mode = "/" in pattern or "\\" in pattern or "**" in pattern
    found: list[str] = []
    truncated = False
    deadline = time.monotonic() + SEARCH_TIME_BUDGET_S
    timed_out = False
    for dirpath, dirnames, filenames in os.walk(
        long_path(real), followlinks=False
    ):
        if time.monotonic() > deadline:
            timed_out = True
            break
        dirnames[:] = _visible_dirs(guard, dirpath, dirnames)
        rel = _rel(dirpath, real)
        for name in dirnames + filenames:
            if path_mode:
                display = name if rel == "." else rel + os.sep + name
                if not _path_full_match(display, pattern):
                    continue
            elif not fnmatch.fnmatchcase(name, pattern):
                continue
            found.append(name if rel == "." else rel + os.sep + name)
            if len(found) >= FIND_MAX_HITS:
                truncated = True  # hit cap reached: stop scanning
                break
        if truncated:
            break
    out = "\n".join(found)
    if truncated:
        out += f"\n[truncated at {FIND_MAX_HITS} hits]"
    elif timed_out:
        out += _time_budget_note()
    return out


def _time_budget_note() -> str:
    # A drive-root walk took minutes and burned a whole web turn; partial results beat a stalled turn.
    return (
        f"\n[truncated: {SEARCH_TIME_BUDGET_S:g}s time budget reached; "
        "results are partial, narrow Path to a project folder]"
    )


# --- shared traversal helpers ------------------------------------------------


def _visible_dirs(guard, dirpath: str, dirnames: list[str]) -> list[str]:
    """Directory names to descend into: not skipped, not sensitive."""
    return [
        d
        for d in dirnames
        if d not in SKIP_DIRS and not _is_hidden(guard, os.path.join(dirpath, d))
    ]


def _is_hidden(guard, path: str) -> bool:
    """True when *path* lies inside a sensitive location."""
    return guard.is_hidden(resolve_real(path))


def _rel(dirpath: str, root: str) -> str:
    """Slash-normalized relative form of *dirpath* against the walk root."""
    return os.path.relpath(dirpath, long_path(root))


def _grep_file(path: str, display: str, rx, hits: list[str]) -> bool:
    """Scan one file, appending hits; True when the hit cap is reached."""
    try:
        if os.stat(path).st_size > GREP_FILE_MAX_BYTES:
            return False
        with open(path, "rb") as f:
            head = f.read(BINARY_SNIFF_BYTES)
            if b"\x00" in head:
                return False
            f.seek(0)
            for lineno, raw in enumerate(f, 1):
                line = raw.rstrip(b"\r\n").decode("utf-8", "replace")
                if rx.search(line):
                    hits.append(
                        f"{display}:{lineno}:{line[:GREP_LINE_MAX_CHARS]}"
                    )
                    if len(hits) >= GREP_MAX_HITS:
                        return True
    except OSError:
        return False  # unreadable file: skipped
    return False


def _path_full_match(rel: str, pattern: str) -> bool:
    r"""Case-insensitive full-path glob match with ``**`` support.

    Emulates ``PureWindowsPath(rel).full_match(pattern)`` (Python 3.13)
    for the 3.12 baseline: both sides are split into slash-separated
    segments, matched case-insensitively.  A ``**`` pattern segment
    matches zero or more path segments, except a *trailing* ``**``,
    which demands at least one segment (``src/**`` does not match
    ``src`` itself, while ``**`` alone matches anything).
    """
    pat = [s.lower() for s in pattern.replace("\\", "/").split("/")]
    segs = [s.lower() for s in rel.replace("\\", "/").split("/")]
    return _match_segments(pat, segs)


def _match_segments(pat: list[str], segs: list[str], at_start: bool = True) -> bool:
    """Recursive segment matcher behind :func:`_path_full_match`."""
    if not pat:
        return not segs
    head, rest = pat[0], pat[1:]
    if head == "**":
        if not rest:  # trailing '**'
            return True if at_start else bool(segs)
        return any(
            _match_segments(rest, segs[i:], False) for i in range(len(segs) + 1)
        )
    if not segs:
        return False
    return fnmatch.fnmatchcase(segs[0], head) and _match_segments(
        rest, segs[1:], False
    )


def _io_error(verb: str, path: str, e: OSError) -> str:
    """Human-readable message wrapping an ``OSError``."""
    return f"cannot {verb} {path}: {e.strerror or e}"
