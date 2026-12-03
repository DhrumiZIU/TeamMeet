"""
tests/unit/test_summary_classifier.py
Manager-written free-form summary text is auto-sorted into Completed / Pending / Tomorrow / Blockers.
The local LLM is optional and fenced by guardrails; the rule-based path is always the fallback.
"""
from app.services.summary_classifier import classify_summary_text


def _lists(r):
    return r["completed_work"], r["pending_work"], r["tomorrow_plan"], r["blockers"]


# ── Rule-based path (LLM off) ────────────────────────────────────────────────

def test_rules_single_completed_item():
    r = classify_summary_text("completed the web app", llm_enabled=False)
    assert _lists(r) == (["Web app"], [], [], [])
    assert r["source"] == "rules"


def test_rules_mixed_sentence():
    r = classify_summary_text(
        "completed the web app, payment gateway is still pending and tomorrow I will write load tests",
        llm_enabled=False,
    )
    assert r["completed_work"] == ["Web app"]
    assert r["pending_work"] == ["Payment gateway"]
    assert r["tomorrow_plan"] == ["Write load tests"]


def test_rules_negation_blocker_and_multiline():
    r = classify_summary_text(
        "Ravi finished login page.\nAPI integration not done yet.\nTomorrow deploy to staging.\nBlocked on API keys.",
        llm_enabled=False,
    )
    assert r["completed_work"] == ["Ravi finished login page"] or r["completed_work"] == ["Login page"]
    assert "API integration" in r["pending_work"]
    assert r["tomorrow_plan"] == ["Deploy to staging"]
    assert r["blockers"] == ["Blocked on API keys"]
    assert "Blocked on API keys" in r["pending_work"]  # blockers are pending work too


def test_rules_hinglish():
    r = classify_summary_text("web app ho gaya, checkout bugs baki hai, kal testing karunga", llm_enabled=False)
    assert r["completed_work"] == ["Web app"]
    assert r["pending_work"] == ["Checkout bugs"]
    assert r["tomorrow_plan"] == ["Testing"]


def test_labelled_text_wins_over_everything():
    called = []
    r = classify_summary_text(
        "Completed: Login page. Pending work: Payment gateway.",
        llm_enabled=True,
        llm_fn=lambda prompt: called.append(prompt) or None,
    )
    assert r["source"] == "labels"
    assert _lists(r) == (["Login page"], ["Payment gateway"], [], [])
    assert called == []


def test_empty_and_noise_text():
    assert _lists(classify_summary_text("", llm_enabled=False)) == ([], [], [], [])
    assert _lists(classify_summary_text("thanks team, good morning", llm_enabled=False)) == ([], [], [], [])


# ── LLM path + guardrails ───────────────────────────────────────────────────

def test_llm_result_used_when_valid_and_grounded():
    out = {"completed": ["Web app"], "pending": ["Checkout bug fixes"], "tomorrow": ["Testing"], "blockers": []}
    r = classify_summary_text("web app ho gaya, checkout bugs fix karna baki, kal testing", llm_enabled=True,
                              llm_fn=lambda prompt: out)
    assert r["source"] == "llm"
    assert _lists(r) == (["Web app"], ["Checkout bug fixes"], ["Testing"], [])


def test_llm_hallucinated_items_are_dropped():
    out = {"completed": ["Web app", "Migrated database to Postgres"], "pending": [], "tomorrow": [], "blockers": []}
    r = classify_summary_text("completed the web app", llm_enabled=True, llm_fn=lambda prompt: out)
    assert r["completed_work"] == ["Web app"]


def test_llm_invalid_schema_falls_back_to_rules():
    for bad in (None, {"completed": "Web app"}, {"done": ["x"]}, {"completed": [1], "pending": [], "tomorrow": [], "blockers": []}):
        r = classify_summary_text("completed the web app", llm_enabled=True, llm_fn=lambda prompt, b=bad: b)
        assert r["source"] == "rules"
        assert r["completed_work"] == ["Web app"]


def test_llm_exception_falls_back_to_rules():
    def boom(prompt):
        raise TimeoutError("ollama down")
    r = classify_summary_text("completed the web app", llm_enabled=True, llm_fn=boom)
    assert r["source"] == "rules"
    assert r["completed_work"] == ["Web app"]


def test_llm_all_items_rejected_falls_back_to_rules():
    out = {"completed": ["Wrote a novel"], "pending": [], "tomorrow": [], "blockers": []}
    r = classify_summary_text("completed the web app", llm_enabled=True, llm_fn=lambda prompt: out)
    assert r["source"] == "rules"
    assert r["completed_work"] == ["Web app"]


def test_llm_duplicates_and_contradictions_removed():
    out = {"completed": ["Web app", "web app."], "pending": ["Web app", "Payment gateway"], "tomorrow": [], "blockers": []}
    r = classify_summary_text("completed the web app, payment gateway pending", llm_enabled=True,
                              llm_fn=lambda prompt: out)
    assert r["completed_work"] == ["Web app"]
    assert r["pending_work"] == ["Payment gateway"]


def test_llm_prompt_treats_text_as_data_and_is_capped():
    seen = {}
    classify_summary_text("x " * 5000 + "completed the web app", llm_enabled=True,
                          llm_fn=lambda prompt: seen.setdefault("p", prompt) and None)
    assert len(seen["p"]) < 6000
    assert "data" in seen["p"].lower()


def test_llm_items_from_greetings_or_mic_checks_are_dropped():
    out = {"completed": ["Testing"], "pending": ["Thanks team"], "tomorrow": [], "blockers": []}
    r = classify_summary_text("testing testing, thanks team", llm_enabled=True, llm_fn=lambda prompt: out)
    assert (r["completed_work"], r["pending_work"]) == ([], [])
