"""
tests/unit/test_summary_sections.py
A manager's edit to the summary text must flow into the Completed / Pending /
Tomorrow / Blockers lists, and edits to those lists must flow back into the text.
"""
from app.services.work_summarizer import parse_summary_sections, rebuild_summary_sections


def test_parse_generated_summary_format():
    text = (
        "Ravi update — Completed: Login page; API docs. "
        "Pending work: Payment gateway. "
        "Tomorrow's plan: Write unit tests; Deploy to staging. "
        "Blockers noted: Waiting for API keys."
    )
    s = parse_summary_sections(text)
    assert s == {
        "completed_work": ["Login page", "API docs"],
        "pending_work": ["Payment gateway"],
        "tomorrow_plan": ["Write unit tests", "Deploy to staging"],
        "blockers": ["Waiting for API keys"],
    }


def test_parse_removed_section_becomes_empty():
    # Manager deleted the Pending section and moved the item to Completed.
    text = "Ravi update — Completed: Login page; Payment gateway. Tomorrow's plan: Write unit tests."
    s = parse_summary_sections(text)
    assert s["completed_work"] == ["Login page", "Payment gateway"]
    assert s["pending_work"] == []
    assert s["tomorrow_plan"] == ["Write unit tests"]
    assert s["blockers"] == []


def test_parse_multiline_bullets_and_label_variants():
    text = (
        "Completed work:\n- Fixed v1.2 release bug\n- Reviewed PR\n"
        "Pending:\n• Payment gateway\n"
        "Tomorrow:\n* Load tests"
    )
    s = parse_summary_sections(text)
    assert s["completed_work"] == ["Fixed v1.2 release bug", "Reviewed PR"]
    assert s["pending_work"] == ["Payment gateway"]
    assert s["tomorrow_plan"] == ["Load tests"]


def test_parse_returns_none_without_labels():
    assert parse_summary_sections("Verified stand-up summary edited by Manager.") is None


def test_rebuild_rewrites_labelled_sections_keeps_prefix_and_assigned():
    text = (
        "Ravi update — Completed: Login page. Pending work: Payment gateway. "
        "Assigned tasks: Asha: Design review. Tomorrow's plan: Write unit tests."
    )
    out = rebuild_summary_sections(
        text,
        completed_work=["Login page", "Payment gateway"],
        pending_work=[],
        tomorrow_plan=["Deploy to staging"],
        blockers=[],
    )
    assert out == (
        "Ravi update — Completed: Login page; Payment gateway. "
        "Assigned tasks: Asha: Design review. Tomorrow's plan: Deploy to staging."
    )
    # Round-trip: the rebuilt text parses back to the same lists.
    s = parse_summary_sections(out)
    assert s["completed_work"] == ["Login page", "Payment gateway"]
    assert s["pending_work"] == []
    assert s["tomorrow_plan"] == ["Deploy to staging"]


def test_rebuild_leaves_free_text_untouched():
    assert rebuild_summary_sections("Great day overall.", ["A"], ["B"], ["C"], []) == "Great day overall."
