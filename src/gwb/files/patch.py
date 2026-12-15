"""Multi-file atomic contextual patch engine for ``apply_patch`` (B-12)."""

from __future__ import annotations

from dataclasses import dataclass

from gwb.files.paths import PathError
from gwb.files.write import atomic_write

_BOM = b"\xef\xbb\xbf"


@dataclass(frozen=True)
class PatchHunk:
    """One contextual patch operation targeting a resolved file path."""

    path: str
    target: str
    replacement: str
    context_before: str = ""
    context_after: str = ""


def _build_blocks(hunk: PatchHunk) -> tuple[str, str]:
    t = hunk.target.replace("\r\n", "\n")
    r = hunk.replacement.replace("\r\n", "\n")
    before = hunk.context_before.replace("\r\n", "\n").rstrip("\n")
    after = hunk.context_after.replace("\r\n", "\n").lstrip("\n")
    parts_s = [p for p in (before, t, after) if p != ""]
    parts_r = [p for p in (before, r, after) if p != ""]
    return "\n".join(parts_s), "\n".join(parts_r)


def _apply_hunk_text(norm: str, hunk: PatchHunk) -> str:
    search_block, replace_block = _build_blocks(hunk)
    if not search_block:
        raise PathError(f"empty patch target for {hunk.path}")

    exact_count = norm.count(search_block)
    if exact_count == 1:
        return norm.replace(search_block, replace_block, 1)
    if exact_count > 1:
        raise PathError(
            f"patch anchor matches {exact_count} times in {hunk.path}; aborting without writing"
        )

    # Fuzzy pass: tolerate trailing whitespace differences only.
    file_lines = norm.split("\n")
    search_lines = search_block.split("\n")
    search_stripped = [line.rstrip(" \t") for line in search_lines]
    n = len(search_lines)
    matches = [
        i
        for i in range(len(file_lines) - n + 1)
        if [line.rstrip(" \t") for line in file_lines[i : i + n]] == search_stripped
    ]
    if len(matches) == 1:
        idx = matches[0]
        new_lines = file_lines[:idx] + replace_block.split("\n") + file_lines[idx + n :]
        return "\n".join(new_lines)
    if len(matches) > 1:
        raise PathError(
            f"fuzzy patch anchor matches {len(matches)} times in {hunk.path}; aborting without writing"
        )
    raise PathError(f"patch target not found in {hunk.path}; aborting without writing")


def apply_patches(
    hunks: list[PatchHunk],
    before_write: object | None = None,
) -> list[str]:
    """Validate and apply all *hunks* atomically across files.

    Computes every patched file in memory first; if any file or hunk
    fails, nothing is written to disk.  Returns the list of modified
    resolved paths.
    """
    grouped: dict[str, list[PatchHunk]] = {}
    for h in hunks:
        grouped.setdefault(h.path, []).append(h)

    planned: list[tuple[str, bytes, bytes]] = []
    for path, file_hunks in grouped.items():
        try:
            with open(path, "rb") as f:
                raw = f.read()
        except OSError as exc:
            raise PathError(f"cannot read {path}: {exc.strerror or exc}") from exc
        has_bom = raw.startswith(_BOM)
        body = raw[3:] if has_bom else raw
        try:
            text = body.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise PathError(
                f"{path} is not valid UTF-8; patch refused to avoid corruption"
            ) from exc
        if "\x00" in text:
            raise PathError(
                f"{path} contains NUL bytes; patch refused to avoid corruption"
            )
        crlf_count = text.count("\r\n")
        lf_only_count = text.count("\n") - crlf_count
        use_crlf = crlf_count > 0 and crlf_count >= lf_only_count
        norm = text.replace("\r\n", "\n")
        for hunk in file_hunks:
            norm = _apply_hunk_text(norm, hunk)
        out = norm.replace("\n", "\r\n") if use_crlf else norm
        data = (_BOM if has_bom else b"") + out.encode("utf-8")
        planned.append((path, raw, data))

    written: list[tuple[str, bytes]] = []
    try:
        for path, raw, data in planned:
            if callable(before_write):
                before_write(path)
            atomic_write(path, data)
            written.append((path, raw))
    except Exception:
        for prev_path, prev_raw in reversed(written):
            try:
                atomic_write(prev_path, prev_raw)
            except Exception:
                pass
        raise
    return [p for p, _, _ in planned]
