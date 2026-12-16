r"""Read a file with line numbers, limits, binary and image detection.

``read_file`` returns the very blocks the MCP layer later hands to the
caller: ``{"type": "text", "text": str}`` or
``{"type": "image", "data": <b64 str>, "mimeType": str}``.  The path is
expected to be an already-resolved real path (the output of
``PathGuard.resolve_read``); this module performs no whitelist or
blacklist checks of its own.
"""

from __future__ import annotations

import base64
import io
import json
import os
import shutil
import stat as stat_m
import subprocess
import tempfile

from gwb.constants import (
    BINARY_SNIFF_BYTES,
    IMAGE_MAX_BYTES,
    READ_FILE_MAX_BYTES,
    READ_MAX_BYTES,
    READ_MAX_LINES,
)
from gwb.files.extract import EXTRACTABLE_EXTS, extract_document_text
from gwb.files.paths import PathError

#: PNG signature: ``89 50 4E 47 0D 0A 1A 0A``.
_PNG = b"\x89PNG\r\n\x1a\n"
#: JPEG magic: ``FF D8 FF``.
_JPEG = b"\xff\xd8\xff"
#: GIF magic numbers: ``GIF87a`` and ``GIF89a``.
_GIF = (b"GIF87a", b"GIF89a")
#: UTF-8 byte-order mark, stripped from the first line.
_BOM = b"\xef\xbb\xbf"
_VIDEO_EXTS = frozenset({".mp4", ".mov", ".mkv", ".webm", ".avi"})
_AUDIO_EXTS = frozenset({".mp3", ".wav", ".m4a", ".ogg", ".flac"})
_MEDIA_MAX_BYTES = 500 * 1024 * 1024

#: Chunk size used while counting the lines before ``byte_offset``.
_PREFIX_CHUNK = 1 << 20


def sniff_image(head: bytes) -> str | None:
    """MIME type of the image format starting at *head*, or None.

    Detection is by magic bytes only (never by file extension): PNG,
    JPEG, GIF87a/GIF89a, and WebP — a ``RIFF`` container whose bytes
    8-12 are ``WEBP``.
    """
    if head.startswith(_PNG):
        return "image/png"
    if head.startswith(_JPEG):
        return "image/jpeg"
    if head.startswith(_GIF):
        return "image/gif"
    if head.startswith(b"RIFF") and head[8:12] == b"WEBP":
        return "image/webp"
    return None


def read_file(
    path: str,
    start_line: int | None = None,
    end_line: int | None = None,
    byte_offset: int = 0,
) -> list[dict]:
    """Read *path* and return content blocks.

    - ``start_line``/``end_line`` are 1-based file line numbers; lines
      outside the window are skipped (but still counted).
    - ``byte_offset`` resumes reading at that byte position; line
      numbers continue from where that offset falls in the file.
    - At most ``READ_MAX_LINES`` returned lines and ``READ_MAX_BYTES``
      of returned text; when a limit cuts the read short, a trailing
      text block ``[truncated; continue with StartLine=... or
      ByteOffset=...]`` tells the caller how to continue.  A single
      line that alone exceeds the byte budget is instead returned as a
      capped slice of its first bytes, and its hint offers only
      ``ByteOffset=...`` (past the returned part) — a StartLine restart
      would repeat the same slice forever.
    - Files whose first ``BINARY_SNIFF_BYTES`` (from ``byte_offset``)
      contain a NUL byte are treated as binary: images with a known
      magic and at most ``IMAGE_MAX_BYTES`` remaining bytes are
      inlined as an image block, everything else is reported as
      ``[binary file, <size> bytes]``.
    - Any ``OSError`` from stat'ing or opening the file is wrapped in
      :class:`~gwb.files.paths.PathError`.
    """
    _check_args(start_line, end_line, byte_offset)
    try:
        st = os.stat(path)
    except OSError as e:
        raise PathError(_io_error("read", path, e)) from e
    if stat_m.S_ISDIR(st.st_mode):
        raise PathError("path is a directory")
    if not stat_m.S_ISREG(st.st_mode):
        raise PathError("path is not a regular file")
    ext = os.path.splitext(path)[1].lower()
    if ext in _VIDEO_EXTS or ext in _AUDIO_EXTS:
        if st.st_size > _MEDIA_MAX_BYTES:
            raise PathError(f"media file of {st.st_size} bytes exceeds {_MEDIA_MAX_BYTES} bytes")
        return _media_blocks(path, ext, st.st_size)
    if st.st_size > READ_FILE_MAX_BYTES:
        raise PathError(
            f"file of {st.st_size} bytes exceeds the read limit "
            f"of {READ_FILE_MAX_BYTES} bytes"
        )
    if ext in EXTRACTABLE_EXTS:
        fmt, extracted = extract_document_text(path)
        payload = f"[{fmt} extracted text]\n{extracted}".encode("utf-8")
        return _text_blocks(io.BytesIO(payload), start_line, end_line, byte_offset)
    try:
        with open(path, "rb") as f:
            f.seek(byte_offset)
            head = f.read(BINARY_SNIFF_BYTES)
            if b"\x00" in head:
                return _binary_blocks(f, head, st, byte_offset)
            return _text_blocks(f, start_line, end_line, byte_offset)
    except OSError as e:
        raise PathError(_io_error("read", path, e)) from e


def _check_args(
    start_line: int | None, end_line: int | None, byte_offset: int
) -> None:
    """Validate the window arguments; raise PathError when malformed."""
    if start_line is not None and start_line < 1:
        raise PathError("StartLine must be >= 1")
    if end_line is not None and end_line < 1:
        raise PathError("EndLine must be >= 1")
    if (
        start_line is not None
        and end_line is not None
        and start_line > end_line
    ):
        raise PathError("StartLine must be <= EndLine")
    if byte_offset < 0:
        raise PathError("ByteOffset must be >= 0")


def _binary_blocks(f, head: bytes, st: os.stat_result, byte_offset: int) -> list[dict]:
    """Blocks for a NUL-containing file: image inline or size report."""
    mime = sniff_image(head)
    remaining = st.st_size - byte_offset
    if mime is not None and 0 < remaining <= IMAGE_MAX_BYTES:
        f.seek(byte_offset)
        data = f.read(remaining)
        return [
            {
                "type": "image",
                "data": base64.b64encode(data).decode("ascii"),
                "mimeType": mime,
            },
            {"type": "text", "text": f"[image {mime}, {len(data)} bytes]"},
        ]
    return [{"type": "text", "text": f"[binary file, {st.st_size} bytes]"}]


def _text_blocks(
    f, start_line: int | None, end_line: int | None, byte_offset: int
) -> list[dict]:
    """Numbered text blocks for a non-binary file, with limit handling."""
    n = _lines_before(f, byte_offset)
    f.seek(byte_offset)
    segments: list[str] = []
    out_bytes = 0  # encoded size of the returned text so far
    consumed = 0  # raw file bytes returned or skipped since byte_offset
    last_n = n  # number of the last line accounted for in `consumed`
    truncated = False
    capped = False  # one line alone exceeded the budget and was sliced
    while True:
        raw = f.readline()
        if not raw:
            break  # end of file: nothing was cut off
        n += 1
        if end_line is not None and n > end_line:
            break  # the caller-imposed window ends here
        if start_line is not None and n < start_line:
            consumed += len(raw)
            last_n = n
            continue
        body = raw
        if n == 1 and byte_offset == 0 and body.startswith(_BOM):
            body = body[3:]
        content = body.rstrip(b"\r\n")
        line = content.decode("utf-8", "replace")
        text = f"{n}\t{line}"
        # Appending this line (plus its joining newline) would exceed the
        # returned-size budget: stop before it, leaving it whole for the
        # next call.
        extra = len(text.encode("utf-8")) + (1 if segments else 0)
        if out_bytes + extra > READ_MAX_BYTES:
            if segments:
                truncated = True
                break
            # Nothing has been returned yet, so this one line alone
            # exceeds the whole budget: no StartLine resume can ever
            # emit it whole (restarting at the line reproduces this
            # call byte-identically — a livelock on e.g. a single
            # 47 KB minified-JSON line).  Return a capped slice — the
            # first raw bytes of the line that still fit — and point
            # the hint past the returned part, so a ByteOffset resume
            # makes progress.
            keep = max(READ_MAX_BYTES - len(f"{n}\t".encode("utf-8")), 0)
            segments.append(f"{n}\t{content[:keep].decode('utf-8', 'replace')}")
            consumed += len(raw) - len(body) + keep  # BOM + kept bytes
            last_n = n
            truncated = True
            capped = True
            break
        segments.append(text)
        out_bytes += extra
        consumed += len(raw)
        last_n = n
        if len(segments) >= READ_MAX_LINES:
            if f.read(1):
                truncated = True  # more content follows the last line
            break
    blocks: list[dict] = []
    if segments or not truncated:
        blocks.append({"type": "text", "text": "\n".join(segments)})
    if truncated:
        if capped:
            hint = f"[truncated; continue with ByteOffset={byte_offset + consumed}]"
        else:
            hint = (
                f"[truncated; continue with StartLine={last_n + 1} "
                f"or ByteOffset={byte_offset + consumed}]"
            )
        blocks.append({"type": "text", "text": hint})
    return blocks


def _lines_before(f, byte_offset: int) -> int:
    """Number of newline-terminated lines in ``file[0:byte_offset]``."""
    if byte_offset <= 0:
        return 0
    f.seek(0)
    left = byte_offset
    count = 0
    while left > 0:
        chunk = f.read(min(left, _PREFIX_CHUNK))
        if not chunk:
            break
        count += chunk.count(b"\n")
        left -= len(chunk)
    return count


def _io_error(verb: str, path: str, e: OSError) -> str:
    """Human-readable message wrapping an ``OSError``."""
    return f"cannot {verb} {path}: {e.strerror or e}"


def _probe_media(path: str) -> dict:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return {}
    try:
        proc = subprocess.run(
            [
                ffprobe,
                "-v",
                "quiet",
                "-print_format",
                "json",
                "-show_format",
                "-show_streams",
                path,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return json.loads(proc.stdout)
    except Exception:
        pass
    return {}


def _media_blocks(path: str, ext: str, size: int) -> list[dict]:
    kind = "video" if ext in _VIDEO_EXTS else "audio"
    ffmpeg = shutil.which("ffmpeg")
    probe = _probe_media(path)
    fmt = probe.get("format") or {}
    duration_s = 0.0
    try:
        duration_s = float(fmt.get("duration") or 0.0)
    except (TypeError, ValueError):
        duration_s = 0.0

    meta_lines = [
        f"[{kind} file: {os.path.basename(path)} ({size} bytes)]",
        f"Duration: {duration_s:.2f}s" if duration_s > 0 else "Duration: unknown",
    ]
    for st in probe.get("streams") or []:
        stype = st.get("codec_type")
        if stype == "video":
            meta_lines.append(
                f"Video stream: {st.get('codec_name')} {st.get('width')}x{st.get('height')}"
            )
        elif stype == "audio":
            meta_lines.append(
                f"Audio stream: {st.get('codec_name')} {st.get('sample_rate')}Hz ch={st.get('channels')}"
            )

    if kind == "audio" or not ffmpeg:
        if kind == "video" and not ffmpeg:
            meta_lines.append("Note: ffmpeg not found on PATH; frame thumbnails skipped.")
        return [{"type": "text", "text": "\n".join(meta_lines)}]

    blocks: list[dict] = []
    frames_count = 4 if duration_s >= 2.0 else 1
    timestamps = (
        [duration_s * r for r in (0.1, 0.35, 0.65, 0.9)]
        if frames_count == 4
        else [max(0.0, duration_s * 0.2)]
    )
    with tempfile.TemporaryDirectory(prefix="gwb_frames_") as td:
        for idx, ts in enumerate(timestamps, start=1):
            out_img = os.path.join(td, f"frame_{idx}.jpg")
            try:
                proc = subprocess.run(
                    [
                        ffmpeg,
                        "-y",
                        "-ss",
                        f"{ts:.2f}",
                        "-i",
                        path,
                        "-frames:v",
                        "1",
                        "-vf",
                        "scale='min(960,iw)':-1",
                        "-q:v",
                        "4",
                        out_img,
                    ],
                    capture_output=True,
                    timeout=15,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                if proc.returncode == 0 and os.path.isfile(out_img):
                    raw = open(out_img, "rb").read()
                    blocks.append(
                        {
                            "type": "image",
                            "data": base64.b64encode(raw).decode("ascii"),
                            "mimeType": "image/jpeg",
                        }
                    )
            except Exception:
                continue

    meta_lines.append(f"Extracted frames: {len(blocks)}")
    return [{"type": "text", "text": "\n".join(meta_lines)}, *blocks]
