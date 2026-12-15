"""Read-only text extraction for Office (.docx/.xlsx/.pptx) and PDF (.pdf) files."""

from __future__ import annotations

import os
import re
import xml.etree.ElementTree as ET
import zipfile

from pypdf import PdfReader
from pypdf.errors import PdfReadError

from gwb.files.paths import PathError

EXTRACTABLE_EXTS = frozenset({".docx", ".xlsx", ".pptx", ".pdf"})
_LATIN1_HIGH_RE = re.compile(r"[\xa1-\xfe]")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_CJK_GAP_RE = re.compile(r"(?<=[\u3000-\u9fff\uff00-\uffef])[ \t]+(?=[\u3000-\u9fff\uff00-\uffef])")


def _gbk_token(tok: str) -> str:
    try:
        return tok.encode("latin-1").decode("gbk")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return tok


def _repair_gbk_mojibake(txt: str) -> str:
    """Re-decode pages that pypdf returned as Latin-1 mojibake of GBK bytes (Chinese fonts without ToUnicode)."""
    visible = re.sub(r"\s", "", txt)
    # Gate on a mostly-high-Latin-1 page with no real CJK, so genuine Latin-1 text (French etc.) is never touched.
    if not visible or _CJK_RE.search(visible) or len(_LATIN1_HIGH_RE.findall(visible)) < 0.3 * len(visible):
        return txt
    fixed = re.sub(r"\S+", lambda m: _gbk_token(m.group()), txt)
    return _CJK_GAP_RE.sub("", fixed)
_XLSX_MAX_ROWS_PER_SHEET = 200


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _natural_key(name: str) -> list[int | str]:
    return [int(p) if p.isdigit() else p.lower() for p in re.split(r"(\d+)", name)]


def _extract_docx(path: str) -> str:
    with zipfile.ZipFile(path, "r") as zf:
        if "word/document.xml" not in zf.namelist():
            raise PathError(f"invalid docx (missing word/document.xml): {path}")
        root = ET.fromstring(zf.read("word/document.xml"))

    lines: list[str] = []
    for elem in root.iter():
        tag = _local(elem.tag)
        if tag == "p":
            # Avoid duplicating paragraphs inside table cells if handled by tr,
            # or simply collect all paragraphs in document order:
            texts = [t.text for t in elem.iter() if _local(t.tag) == "t" and t.text]
            joined = "".join(texts).strip()
            if joined:
                lines.append(joined)
    return "\n".join(lines)


def _col_index(cell_ref: str) -> int:
    col = "".join(ch for ch in cell_ref if ch.isalpha()).upper()
    idx = 0
    for ch in col:
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return max(0, idx - 1)


def _extract_xlsx(path: str) -> str:
    with zipfile.ZipFile(path, "r") as zf:
        names = set(zf.namelist())
        shared: list[str] = []
        if "xl/sharedStrings.xml" in names:
            sroot = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in sroot:
                if _local(si.tag) == "si":
                    shared.append(
                        "".join(t.text for t in si.iter() if _local(t.tag) == "t" and t.text)
                    )
        sheets = sorted(
            (n for n in names if n.startswith("xl/worksheets/sheet") and n.endswith(".xml")),
            key=_natural_key,
        )
        if not sheets:
            raise PathError(f"invalid xlsx (no worksheets found): {path}")

        out: list[str] = []
        for s_idx, sheet_name in enumerate(sheets, start=1):
            out.append(f"--- Sheet {s_idx} ({os.path.basename(sheet_name)}) ---")
            sroot = ET.fromstring(zf.read(sheet_name))
            row_count = 0
            for row in sroot.iter():
                if _local(row.tag) != "row":
                    continue
                if row_count >= _XLSX_MAX_ROWS_PER_SHEET:
                    out.append(f"... [truncated after {_XLSX_MAX_ROWS_PER_SHEET} rows]")
                    break
                cells: list[str] = []
                for c in row:
                    if _local(c.tag) != "c":
                        continue
                    ctype = c.attrib.get("t", "")
                    ref = c.attrib.get("r", "")
                    col_i = _col_index(ref) if ref else len(cells)
                    while len(cells) < col_i:
                        cells.append("")
                    val = ""
                    if ctype == "inlineStr":
                        val = "".join(
                            t.text for t in c.iter() if _local(t.tag) == "t" and t.text
                        )
                    else:
                        v_el = next((ch for ch in c if _local(ch.tag) == "v"), None)
                        raw_v = v_el.text if v_el is not None and v_el.text is not None else ""
                        if ctype == "s" and raw_v.isdigit():
                            si = int(raw_v)
                            val = shared[si] if 0 <= si < len(shared) else raw_v
                        else:
                            val = raw_v
                    cells.append(val)
                while cells and cells[-1] == "":
                    cells.pop()
                if cells:
                    out.append("\t".join(cells))
                    row_count += 1
        return "\n".join(out)


def _extract_pptx(path: str) -> str:
    with zipfile.ZipFile(path, "r") as zf:
        slides = sorted(
            (
                n
                for n in zf.namelist()
                if n.startswith("ppt/slides/slide") and n.endswith(".xml")
            ),
            key=_natural_key,
        )
        if not slides:
            raise PathError(f"invalid pptx (no slides found): {path}")
        out: list[str] = []
        for idx, slide_name in enumerate(slides, start=1):
            root = ET.fromstring(zf.read(slide_name))
            texts = [t.text for t in root.iter() if _local(t.tag) == "t" and t.text]
            out.append(f"--- Slide {idx} ---")
            if texts:
                out.append("\n".join(t.strip() for t in texts if t.strip()))
        return "\n".join(out)


def _extract_pdf(path: str) -> str:
    try:
        reader = PdfReader(path)
        if reader.is_encrypted:
            raise PathError(f"PDF is encrypted and cannot be extracted: {path}")
        pages: list[str] = []
        for idx, page in enumerate(reader.pages, start=1):
            pages.append(f"--- Page {idx} ---")
            txt = _repair_gbk_mojibake((page.extract_text() or "").strip())
            if txt:
                pages.append(txt)
        return "\n".join(pages)
    except PathError:
        raise
    except (PdfReadError, OSError, ValueError) as exc:
        raise PathError(f"cannot extract pdf text from {path}: {exc}") from exc


def extract_document_text(path: str) -> tuple[str, str]:
    """Return ``(format_name, extracted_text)`` for .docx/.xlsx/.pptx/.pdf."""
    ext = os.path.splitext(path)[1].lower()
    try:
        if ext == ".docx":
            return "docx", _extract_docx(path)
        if ext == ".xlsx":
            return "xlsx", _extract_xlsx(path)
        if ext == ".pptx":
            return "pptx", _extract_pptx(path)
        if ext == ".pdf":
            return "pdf", _extract_pdf(path)
    except PathError:
        raise
    except (zipfile.BadZipFile, ET.ParseError, OSError, KeyError, ValueError) as exc:
        raise PathError(f"cannot extract {ext} text from {path}: {exc}") from exc
    raise PathError(f"unsupported document format: {ext}")
