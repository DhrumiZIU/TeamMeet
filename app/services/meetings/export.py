"""Meeting export: print-safe PDF (app/services/pdf_export) and Excel (export_palette, Royal Violet header)."""
from __future__ import annotations

import io
import re
from typing import List

from openpyxl import Workbook
from openpyxl.styles import Alignment
from openpyxl.utils import get_column_letter

from app.services.export_palette import excel_header_style, excel_zebra_fill
from app.services.meetings.pipeline import fmt_ts
from app.services.pdf_export import build_sections_pdf


def export_filename(meeting, ext: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9]+", "_", meeting.title or "meeting").strip("_")[:40] or "meeting"
    day = meeting.meeting_date.date().isoformat() if meeting.meeting_date else "undated"
    return f"TaskMeet_Meeting_{day}_{slug}.{ext}"


def _action_line(a: dict) -> str:
    return (f"{a.get('title', '')} | Owner: {a.get('owner') or 'Unassigned'} | Due: {a.get('due') or '-'} | "
            f"{a.get('priority', 'Medium')} | {a.get('state', '')} ({a.get('confidence_label', '')} confidence)")


def build_pdf(meeting, segments: List, minutes: dict, host_name: str) -> bytes:
    def entries(key):
        rows = minutes.get(key) or []
        return [(f"{e.get('speaker')}: " if e.get("speaker") else "") + e.get("text", "") for e in rows] or ["None recorded."]

    sections = [
        ("Summary", [minutes.get("summary") or "-"]),
        ("Decisions", entries("decisions")),
        ("Action Items", [_action_line(a) for a in minutes.get("action_items") or []] or ["None recorded."]),
        ("Blockers", entries("blockers")),
        ("Risks", entries("risks")),
        ("Transcript", [f"[{fmt_ts(s.start_sec)}] {s.speaker_label}: {s.text}" for s in segments] or ["(empty)"]),
    ]
    when = meeting.meeting_date.strftime("%Y-%m-%d %H:%M UTC") if meeting.meeting_date else ""
    subtitle = f"Meeting minutes - {when} - Host: {host_name} - Status: {meeting.status}"
    return build_sections_pdf(f"TaskMeet - {meeting.title}", subtitle, sections)


def _sheet(wb: Workbook, title: str, headers: List[str], rows: List[list], widths: List[int], first: bool = False):
    ws = wb.active if first else wb.create_sheet()
    ws.title = title[:31]
    fill, font = excel_header_style()
    zebra = excel_zebra_fill()
    ws.append(headers)
    for c in ws[1]:
        c.fill, c.font = fill, font
        c.alignment = Alignment(vertical="center")
    for i, r in enumerate(rows):
        ws.append(["" if v is None else v for v in r])
        if i % 2 == 1:
            for c in ws[ws.max_row]:
                c.fill = zebra
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = w
    for row in ws.iter_rows(min_row=2):
        for c in row:
            c.alignment = Alignment(wrap_text=True, vertical="top")
    ws.freeze_panes = "A2"
    return ws


def build_xlsx(meeting, segments: List, minutes: dict, items: List[dict], host_name: str) -> bytes:
    wb = Workbook()
    when = meeting.meeting_date.strftime("%Y-%m-%d %H:%M UTC") if meeting.meeting_date else ""
    mins_rows = [["Meeting", meeting.title], ["Date", when], ["Host", host_name], ["Status", meeting.status],
                 ["Summary", minutes.get("summary") or ""]]
    for key, label in (("decisions", "Decision"), ("blockers", "Blocker"), ("risks", "Risk")):
        for e in minutes.get(key) or []:
            mins_rows.append([label, (f"{e.get('speaker')}: " if e.get("speaker") else "") + e.get("text", "")])
    _sheet(wb, "Minutes", ["Section", "Content"], mins_rows, [16, 110], first=True)
    _sheet(wb, "Action Items", ["Title", "Owner", "Due", "Priority", "State", "Confidence"],
           [[a.get("title"), a.get("owner"), a.get("due"), a.get("priority"), a.get("state"), a.get("confidence_label")]
            for a in minutes.get("action_items") or []], [50, 24, 12, 10, 12, 12])
    _sheet(wb, "Review Items", ["Title", "Kind", "Review status", "Owner", "Due", "Priority", "Confidence",
                                "Why", "Possible duplicate", "Created task"],
           [[i["title"], i["kind"], i["status"], i.get("owner_name") or i.get("owner_spoken") or "", i.get("due_date"),
             i["priority"], f"{i['confidence_label']} ({int(round(i['confidence'] * 100))}%)",
             "; ".join(i.get("confidence_reasons") or []), i.get("duplicate_of_label") or "", i.get("created_task_id") or ""]
            for i in items], [44, 12, 12, 22, 12, 10, 14, 70, 16, 38])
    _sheet(wb, "Transcript", ["Time", "Speaker", "Language", "Text", "Edited"],
           [[fmt_ts(s.start_sec), s.speaker_label, (s.source_language or "en").upper(), s.text,
             "yes" if s.edited_at else ""] for s in segments], [8, 22, 10, 100, 8])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
