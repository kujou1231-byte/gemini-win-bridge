"""Tests for B-11: Office (.docx/.xlsx/.pptx) and PDF (.pdf) read-only extraction."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from gwb.files.paths import PathError
from gwb.files.read import read_file

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.mark.parametrize(
    ("filename", "expected_snippets"),
    [
        ("sample.docx", ["[docx extracted text]", "Hello Docx World", "Second Paragraph"]),
        ("sample.xlsx", ["[xlsx extracted text]", "Name\tScore", "Alice\t99"]),
        ("sample.pptx", ["[pptx extracted text]", "Slide One Title"]),
        ("sample.pdf", ["[pdf extracted text]", "Hello PDF World"]),
    ],
)
def test_extract_office_and_pdf_fixtures(ws, filename, expected_snippets):
    src = FIXTURES / filename
    dst = ws / filename
    shutil.copy2(src, dst)
    blocks = read_file(str(dst))
    text = "\n".join(b["text"] for b in blocks if b["type"] == "text")
    for snippet in expected_snippets:
        assert snippet in text


def test_corrupt_office_and_pdf_raise_path_error(ws):
    for ext in (".docx", ".xlsx", ".pptx", ".pdf"):
        bad = ws / f"broken{ext}"
        bad.write_bytes(b"not a valid archive or pdf")
        with pytest.raises(PathError):
            read_file(str(bad))


def test_repair_gbk_mojibake_only_touches_mojibake_pages():
    from gwb.files.extract import _repair_gbk_mojibake

    mojibake = " ".join(ch.encode("gbk").decode("latin-1") for ch in "实践论（一九三七年）")
    assert _repair_gbk_mojibake(mojibake) == "实践论（一九三七年）"
    french = "Le café naïve est très élégant à Paris"
    assert _repair_gbk_mojibake(french) == french
    assert _repair_gbk_mojibake("已经是中文 abc") == "已经是中文 abc"
