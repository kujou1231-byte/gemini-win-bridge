"""Tests for B-12: multi-file atomic apply_patch and read_files image alignment."""

from __future__ import annotations

import pytest

from gwb.config import Config
from gwb.context import make_context
from gwb.files.history import list_snapshots
from gwb.server.app import build_server

_PNG_1X1 = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc```\x00\x00"
    b"\x00\x04\x00\x01\xdd\x8d\xb4\x1c\x00\x00\x00\x00IEND\xaeB`\x82"
)


@pytest.mark.anyio
async def test_apply_patch_atomic_multi_file_and_snapshots(ws):
    f1 = ws / "one.py"
    f2 = ws / "two.py"
    f1.write_text("a = 1  \nb = 2\nc = 3\n", encoding="utf-8")
    f2.write_text("x = 10\ny = 20\n", encoding="utf-8")

    cfg = Config(workspace=[str(ws)])
    ctx = make_context(cfg)
    _, disp = build_server(ctx)

    # Fuzzy trailing-whitespace match on f1 + exact match on f2
    _, err = await disp.call(
        "apply_patch",
        {
            "Patches": [
                {
                    "Path": str(f1),
                    "ContextBefore": "a = 1",
                    "Target": "b = 2",
                    "ContextAfter": "c = 3",
                    "Replacement": "b = 99",
                },
                {
                    "Path": str(f2),
                    "Target": "y = 20",
                    "Replacement": "y = 200",
                },
            ]
        },
        session_id="S_patch",
    )
    assert not err
    assert "b = 99" in f1.read_text(encoding="utf-8")
    assert "y = 200" in f2.read_text(encoding="utf-8")

    snaps = list_snapshots("S_patch")
    assert len(snaps) == 2


@pytest.mark.anyio
async def test_apply_patch_ambiguous_anchor_rolls_back_all(ws):
    f1 = ws / "good.txt"
    f2 = ws / "dup.txt"
    f1_orig = b"hello\nworld\n"
    f2_orig = b"dup\nitem\ndup\nitem\n"
    f1.write_bytes(f1_orig)
    f2.write_bytes(f2_orig)

    cfg = Config(workspace=[str(ws)])
    ctx = make_context(cfg)
    _, disp = build_server(ctx)

    blocks, err = await disp.call(
        "apply_patch",
        {
            "Patches": [
                {"Path": str(f1), "Target": "world", "Replacement": "earth"},
                {"Path": str(f2), "Target": "dup\nitem", "Replacement": "single"},
            ]
        },
    )
    assert err
    assert "2 times" in blocks[0]["text"]
    # Neither file was modified!
    assert f1.read_bytes() == f1_orig
    assert f2.read_bytes() == f2_orig


@pytest.mark.anyio
async def test_apply_patch_respects_emergency_readonly(ws):
    f1 = ws / "a.txt"
    f1.write_text("alpha\n", encoding="utf-8")
    cfg = Config(workspace=[str(ws)], emergency_readonly=True)
    ctx = make_context(cfg)
    _, disp = build_server(ctx)
    blocks, err = await disp.call(
        "apply_patch",
        {"Patches": [{"Path": str(f1), "Target": "alpha", "Replacement": "beta"}]},
    )
    assert err
    assert "Emergency" in blocks[0]["text"]


@pytest.mark.anyio
async def test_read_files_inlines_images_and_labels_multiple(ws):
    img1 = ws / "a.png"
    img2 = ws / "b.png"
    txt = ws / "note.txt"
    img1.write_bytes(_PNG_1X1)
    img2.write_bytes(_PNG_1X1)
    txt.write_text("hello", encoding="utf-8")

    cfg = Config(workspace=[str(ws)])
    ctx = make_context(cfg)
    _, disp = build_server(ctx)

    # Single image: inlined without extra label block
    b1, err1 = await disp.call("read_files", {"Paths": [str(txt), str(img1)]})
    assert not err1
    assert any(b["type"] == "image" for b in b1)

    # Multiple images: each labeled by filename
    b2, err2 = await disp.call("read_files", {"Paths": [str(img1), str(img2)]})
    assert not err2
    imgs = [b for b in b2 if b["type"] == "image"]
    texts = [b["text"] for b in b2 if b["type"] == "text"]
    assert len(imgs) == 2
    assert any("[image: a.png]" in t for t in texts)
    assert any("[image: b.png]" in t for t in texts)


def test_apply_patches_rolls_back_previous_files_on_write_error(tmp_path):
    from gwb.files.patch import PatchHunk, apply_patches

    f1 = tmp_path / "one.txt"
    f2 = tmp_path / "two.txt"
    f1.write_bytes(b"alpha\n")
    f2.write_bytes(b"beta\n")

    def boom(path: str) -> None:
        if path == str(f2):
            raise OSError("disk full")

    with pytest.raises(OSError, match="disk full"):
        apply_patches(
            [
                PatchHunk(path=str(f1), target="alpha", replacement="ALPHA"),
                PatchHunk(path=str(f2), target="beta", replacement="BETA"),
            ],
            before_write=boom,
        )
    assert f1.read_bytes() == b"alpha\n"
    assert f2.read_bytes() == b"beta\n"
