"""
app/services/pdf_export.py
100% free, zero-external-dependency vector-text PDF 1.4 generator for TaskMeet
Daily, Weekly, Monthly, and Client-Ready Executive Reports.
"""
from app.services.export_palette import ACCENT, HEADER_BG, TEXT, TEXT_2, pdf_rgb
import textwrap
from typing import List, Tuple


def _pdf_escape(text: str) -> str:
    safe = "".join(ch if 32 <= ord(ch) <= 126 else "?" for ch in str(text))
    return safe.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def build_taskmeet_pdf(
    title: str,
    subtitle: str,
    sections: List[Tuple[str, List[str]]],
) -> bytes:
    """
    Generate a clean, searchable multi-page PDF-1.4 document with TaskMeet branding
    (Warm Charcoal & Orange header strip, crisp typography, zero external libs).
    """
    # Convert sections into styled drawing lines: (style, text)
    lines: List[Tuple[str, str]] = []
    for heading, items in sections:
        lines.append(("H2", heading))
        for item in items:
            wrapped = textwrap.wrap(str(item), width=88) or [""]
            for idx, w in enumerate(wrapped):
                prefix = "- " if idx == 0 and not w.startswith(("  ", "|", "Employee")) else "  "
                lines.append(("BODY", prefix + w if idx > 0 or not item.startswith("Employee") else w))
        lines.append(("SPACER", ""))

    # Paginate into 612 x 792 Letter pages
    pages_ops: List[List[str]] = []
    cur_ops: List[str] = []
    y = 740

    def _start_page(first: bool):
        nonlocal cur_ops, y
        cur_ops = []
        # Obsidian header bar
        cur_ops.append(pdf_rgb(HEADER_BG) + " rg 0 742 612 50 re f")
        # TaskMeet warm orange bar accent (#EA580C)
        cur_ops.append(pdf_rgb(ACCENT) + " rg 0 738 612 4 re f")
        cur_ops.append("1 1 1 rg BT /F2 15 Tf 40 764 Td (" + _pdf_escape(title if first else f"{title} (cont.)") + ") Tj ET")
        cur_ops.append(pdf_rgb("E7E6F0") + " rg BT /F1 9 Tf 40 750 Td (" + _pdf_escape(subtitle) + ") Tj ET")
        y = 714

    _start_page(True)

    for style, text in lines:
        needed = 24 if style == "H2" else (10 if style == "SPACER" else 14)
        if y - needed < 46:
            pages_ops.append(cur_ops)
            _start_page(False)
        if style == "H2":
            cur_ops.append(pdf_rgb(HEADER_BG) + " rg 40 " + str(y - 3) + " 532 1.2 re f")
            cur_ops.append(pdf_rgb(TEXT) + " rg BT /F2 11 Tf 40 " + str(y + 4) + " Td (" + _pdf_escape(text) + ") Tj ET")
            y -= 20
        elif style == "BODY":
            cur_ops.append(pdf_rgb(TEXT_2) + " rg BT /F1 9.5 Tf 42 " + str(y) + " Td (" + _pdf_escape(text) + ") Tj ET")
            y -= 13
        else:
            y -= 6

    pages_ops.append(cur_ops)

    # Assemble valid PDF 1.4 objects cleanly
    objects: List[bytes] = []

    def _add_obj(data: bytes) -> int:
        objects.append(data)
        return len(objects)

    # 1 = Catalog placeholder, 2 = Pages placeholder
    _add_obj(b"")
    _add_obj(b"")
    font_reg_id = _add_obj(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    font_bold_id = _add_obj(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >>")

    page_ids: List[int] = []
    for ops in pages_ops:
        stream_bytes = "\n".join(ops).encode("latin-1", errors="replace")
        content_id = _add_obj(
            f"<< /Length {len(stream_bytes)} >>\nstream\n".encode("ascii")
            + stream_bytes
            + b"\nendstream"
        )
        page_id = _add_obj(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 {font_reg_id} 0 R /F2 {font_bold_id} 0 R >> >> "
            f"/Contents {content_id} 0 R >>".encode("ascii")
        )
        page_ids.append(page_id)

    kids_str = " ".join(f"{pid} 0 R" for pid in page_ids)
    objects[0] = b"<< /Type /Catalog /Pages 2 0 R >>"
    objects[1] = f"<< /Type /Pages /Count {len(page_ids)} /Kids [{kids_str}] >>".encode("ascii")

    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets: List[int] = [0]
    for idx, obj in enumerate(objects, start=1):
        offsets.append(len(out))
        out.extend(f"{idx} 0 obj\n".encode("ascii"))
        out.extend(obj)
        out.extend(b"\nendobj\n")

    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    out.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    return bytes(out)


# ── v2 Phase 4 (additive): ASCII folding for the built-in Type1 fonts ─────────────────────────
_PDF_FOLD = {
    "‘": "'", "’": "'", "“": '"', "”": '"', "–": "-", "—": "-", "…": "...",
    "→": "->", "•": "-", " ": " ", "−": "-", "·": "-",
}


def pdf_safe_text(text: str) -> str:
    """Fold common Unicode punctuation to ASCII so Helvetica renders it (instead of '?')."""
    import unicodedata
    s = "".join(_PDF_FOLD.get(ch, ch) for ch in str(text or ""))
    s = unicodedata.normalize("NFKD", s)
    return "".join(ch for ch in s if not unicodedata.combining(ch))


def build_sections_pdf(title: str, subtitle: str, sections: List[Tuple[str, List[str]]]) -> bytes:
    """build_taskmeet_pdf with ASCII-folded text (same print-safe palette and layout)."""
    return build_taskmeet_pdf(
        pdf_safe_text(title), pdf_safe_text(subtitle),
        [(pdf_safe_text(h), [pdf_safe_text(i) for i in items]) for h, items in sections],
    )
