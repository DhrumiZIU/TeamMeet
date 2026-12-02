"""
app/services/export_palette.py
Print-safe LIGHT palette aligned with Copy_app branding (Obsidian #141416 + Terracotta #A3492F + Coral #EE7C53).
"""
from __future__ import annotations

HEADER_BG = "141416"
HEADER_FG = "FFFFFF"
ACCENT = "EE7C53"
TEXT = "141416"
TEXT_2 = "533F4D"
ZEBRA = "FAF4F2"
BORDER = "E5DBE0"
SUCCESS = "16A34A"
WARNING = "A3492F"
DANGER = "E11D48"


def pdf_rgb(hex6: str) -> str:
    """'EE7C53' -> '0.933 0.486 0.325' for PDF 'rg' operators."""
    r, g, b = (int(hex6[i:i + 2], 16) / 255 for i in (0, 2, 4))
    return f"{r:.3f} {g:.3f} {b:.3f}"


def excel_header_style():
    """(fill, font) for openpyxl header rows."""
    from openpyxl.styles import Font, PatternFill
    return (
        PatternFill(start_color=HEADER_BG, end_color=HEADER_BG, fill_type="solid"),
        Font(color=HEADER_FG, bold=True),
    )


def excel_zebra_fill():
    from openpyxl.styles import PatternFill
    return PatternFill(start_color=ZEBRA, end_color=ZEBRA, fill_type="solid")
