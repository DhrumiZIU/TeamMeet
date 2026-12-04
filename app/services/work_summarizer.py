"""
app/services/work_summarizer.py
Summarize English-translated employee voice updates into:
  - Completed work
  - Pending work
  - Tomorrow's plan
  - Blockers
  - Auto-extracted structured tasks assigned to the detected speaker
100% free: uses built-in local NLP parser + optional local Ollama if enabled in config.json.
"""
import difflib
import json
import re

from app.services.task_intent import (
    has_task_signal, is_genuine_task, is_social_or_noise, professionalize, strip_social_prefix, strip_social_suffix,
)
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from app.config.settings import get_config


@dataclass
class ExtractedTaskItem:
    title: str
    status: str         # Completed | In Progress | Pending
    priority: str       # High | Medium | Low
    deadline_days: int  # 0 = today, 1 = tomorrow
    project: str = "Voice Update"
    notes: str = ""
    complexity: str = "Medium"       # Low | Medium | High
    estimated_minutes: float = 90.0  # Auto time-tracking estimate from update
    assignee_name: Optional[str] = None


def _infer_project(clause: str) -> str:
    low = clause.lower()
    if any(w in low for w in ("qa", "test", "testing", "bug", "regression", "verify")):
        return "QA & Testing"
    if any(w in low for w in ("ui", "ux", "frontend", "dashboard", "login", "screen", "page", "css", "button")):
        return "Frontend"
    if any(w in low for w in ("api", "backend", "database", "db", "endpoint", "server", "auth", "migration")):
        return "Backend"
    if any(w in low for w in ("deploy", "docker", "ci/cd", "pipeline", "release", "staging", "prod")):
        return "DevOps"
    return "Voice Update"


@dataclass
class WorkSummaryResult:
    english_summary: str
    completed_work: List[str] = field(default_factory=list)
    pending_work: List[str] = field(default_factory=list)
    tomorrow_plan: List[str] = field(default_factory=list)
    completed_work_details: List[Dict[str, Any]] = field(default_factory=list)
    pending_work_details: List[Dict[str, Any]] = field(default_factory=list)
    tomorrow_plan_details: List[Dict[str, Any]] = field(default_factory=list)
    blockers: List[str] = field(default_factory=list)
    follow_up_questions: List[str] = field(default_factory=list)
    voice_commands_detected: List[str] = field(default_factory=list)
    tasks: List[ExtractedTaskItem] = field(default_factory=list)
    summarizer_used: str = "local-nlp-v1"


def _infer_priority(clause: str, is_blocker: bool = False) -> str:
    low = clause.lower()
    if is_blocker or any(w in low for w in ("urgent", "critical", "blocker", "asap", "high priority", "bug", "crash", "deadline", "broken", "stuck")):
        return "High"
    if any(w in low for w in ("low priority", "minor", "later", "cleanup", "optional", "nice to have")):
        return "Low"
    return "Medium"


_WAKE_PREFIX_RE = re.compile(
    r"^(?:(?:hey|hi+|hello|halo|namaste|ok|okay|alright|yo)\s+(?:task\s*[a-z]{3,6}|assistant|alexa|ai|team|everyone|everybody|guys|friends|all|sir|madam)[,:\s!]+|(?:hey|hi+|hello|halo|namaste|ok|okay|alright|yo)\s+[A-Za-z]+(?:\s+[A-Za-z]+)?,\s+|(?:good\s+(?:morning|afternoon|evening|night)(?:\s+(?:team|everyone|all|guys|sir|madam))?|thank\s+you|thanks|thank\s+u|hey+|hi+|hello+|halo|namaste|ok|okay|alright|please\s+note|listen\s+up|listen|basically|actually|by\s+the\s+way|so|please|um+|uh+)(?:[,:\s!.]+|$))",
    re.IGNORECASE,
)

_INTRO_NON_NAME_WORDS = {
    "working", "doing", "fixing", "testing", "creating", "building", "deploying", "updating",
    "planning", "going", "trying", "looking", "waiting", "checking", "reviewing", "writing",
    "stuck", "blocked", "pending", "remaining", "left", "incomplete", "completed", "finished",
    "done", "ready", "sorry", "fine", "good", "great", "ok", "okay", "late", "back", "unable",
    "not", "still", "already", "currently", "now", "very", "here", "there", "on", "in", "at",
    "for", "with", "about", "out", "a", "an", "the", "my", "our", "your", "team", "busy", "free",
}

_STRICT_INTRO_RE = re.compile(
    r"^(?:my\s+(?:good\s+)?name\s+is|name\s+is|myself)\s+[A-Za-z]+(?:\s+[A-Za-z]+){0,2}?(?:\s+(?:speaking|here))?(?=\s*(?:[,.;:!]|$|\band\b|\bthen\b|\bso\b|\btoday\b|\byesterday\b|\btomorrow\b|\bi\b|\bwe\b|\bwork|\btask|\bproject|\bplease))(?:\s*(?:[,.;:!]+|\band\b|\bthen\b|\bso\b))*\s*",
    re.IGNORECASE,
)

_FLEX_INTRO_RE = re.compile(
    r"^(?:i\s+am|i'm|this\s+is)\s+([A-Za-z]+(?:\s+(?!speaking\b|here\b)[A-Za-z]+)?)(?:\s+(?:speaking|here))?(?=\s*(?:[,.;:!]|$|\band\b|\bthen\b|\bso\b|\btoday\b|\byesterday\b|\btomorrow\b|\bi\b|\bwe\b))(?:\s*(?:[,.;:!]+|\band\b|\bthen\b|\bso\b))*\s*",
    re.IGNORECASE,
)

_CHATTER_ONLY_RE = re.compile(
    r"^(?:thanks?(?:\s+you)?|thank\s+u|no\s+updates?|nothing(?:\s+else|\s+much)?|that'?s\s+all|that\s+is\s+all|all\s+good|how\s+are\s+you|bye|goodbye|see\s+you|mic\s+test|testing\s+(?:mic|audio|voice)|same\s+as\s+yesterday)(?:\s+(?:today|for\s+today|right\s+now|now))?$",
    re.IGNORECASE,
)

_NON_PERSON_WORDS = {
    "i", "me", "us", "we", "you", "he", "she", "they", "it", "this", "that", "there", "these", "those",
    "everyone", "everybody", "someone", "somebody", "anyone", "nobody", "team", "members", "staff",
    "today", "tomorrow", "yesterday", "next", "now", "then", "later", "first", "second", "third",
    "client", "clients", "customer", "user", "users", "manager", "admin", "system", "server", "service",
    "app", "backend", "frontend", "database", "db", "api", "ui", "ux", "qa", "bug", "issue", "task", "tasks",
    "work", "testing", "test", "deployment", "deploy", "feature", "login", "payment", "auth", "security",
    "report", "reports", "sprint", "code", "build", "pipeline", "complete", "finish", "do", "start", "fix",
    "update", "review", "check", "verify", "run", "production", "staging", "the", "a", "an", "make", "handle",
    "my", "our", "your", "his", "her", "their", "pending", "blocked", "urgent",
}


def _strip_wake_words(text: str) -> str:
    s = (text or "").strip()
    if is_social_or_noise(s):
        return ""
    for _ in range(8):
        prev = s
        s = _WAKE_PREFIX_RE.sub("", s).strip(" ,.;:!-")
        s = _STRICT_INTRO_RE.sub("", s).strip(" ,.;:!-")
        m_flex = _FLEX_INTRO_RE.match(s)
        if m_flex:
            cand_tokens = [w.lower() for w in m_flex.group(1).split()]
            if cand_tokens and all(
                w not in _INTRO_NON_NAME_WORDS and not w.endswith(("ing", "ed"))
                for w in cand_tokens
            ):
                s = s[m_flex.end():].strip(" ,.;:!-")
        if s == prev:
            break
    # Strip trailing filler conjunctions left behind (e.g. "and" at start)
    s = re.sub(r"^(?:and|then|so)\s+", "", s, flags=re.IGNORECASE).strip(" ,.;:!-")
    if _CHATTER_ONLY_RE.match(s):
        return ""
    return s


# ── Announcement fragments ────────────────────────────────────────────────────
# People signpost before they speak: "One blocker.", "Two issues.", "Quick update.",
# "One more thing." Those clauses name a CATEGORY of work, never a piece of work, so they
# must not become tasks — "One blocker" used to land in the Task list as High priority
# purely because `_infer_priority` keys on the word "blocker".
_META_WORK_NOUNS = (
    r"(?:blocker|blockers|issue|issues|problem|problems|update|updates|item|items|thing|things|"
    r"point|points|note|notes|topic|topics|question|questions|concern|concerns|risk|risks|"
    r"dependency|dependencies|task|tasks|work|status|highlight|highlights|doubt|doubts|"
    r"announcement|announcements|reminder|reminders)"
)
_ANNOUNCEMENT_FRAGMENT_RE = re.compile(
    r"^(?:and|also|then|now|so|next|lastly|finally|plus)?\s*"
    r"(?:(?:just|only|about)\s+)?"
    r"(?:(?:one|two|three|four|five|a|an|the|my|our|their|his|her|some|few|couple|several|"
    r"another|more|last|next|first|second|final|quick|short|small|minor|major|big|main|other|"
    r"important|urgent|new|open|remaining|pending)\s+)*"
    r"(?:of\s+)?(?:more\s+)?" + _META_WORK_NOUNS + r"\s*"
    r"(?:(?:here|now|today|left|remain|remaining|pending|outstanding|open)\s*)?"
    r"(?:(?:for|from|on|at)\s+(?:me|us|today|my|our)\s*(?:side|end|part)?\s*)?$",
    re.IGNORECASE,
)


def is_announcement_fragment(clause: str) -> bool:
    """True for signpost clauses that name a category of work but no actual work.

    "One blocker." / "Two issues." / "Quick update." / "A couple of things" → True
    "Fix the login blocker" / "Two issues remain in the payment flow" → False
    """
    s = re.sub(r"\s+", " ", (clause or "")).strip(" .,:;!?-–—।")
    if not s or len(s.split()) > 6:
        return False
    return bool(_ANNOUNCEMENT_FRAGMENT_RE.match(s))


def _is_non_task_chatter(clause: str) -> bool:
    if not (clause or "").strip() or is_social_or_noise(clause):
        return True
    if is_announcement_fragment(clause):
        return True
    stripped = _strip_wake_words(clause)
    # v2: greetings, farewells, thanks, praise, small talk, acknowledgements and laughter in
    # EN / HI / GU (Roman + native script) are never tasks — see app/services/task_intent.py
    if not stripped or len(stripped) < 3 or is_social_or_noise(stripped):
        return True
    return is_announcement_fragment(stripped)


def _looks_like_person_name(cand: str) -> bool:
    tokens = [t.strip(" .,!?") for t in (cand or "").split() if t.strip(" .,!?")]
    if not tokens or len(tokens) > 2:
        return False
    return all(len(t) >= 2 and t.isalpha() and t.lower() not in _NON_PERSON_WORDS for t in tokens)


def _clean_task_title(clause: str) -> str:
    s = _strip_wake_words(clause).strip(" .,-:;")
    # Strip leading subject/time fillers so task titles read crisply
    prefixes = [
        r"^(today|yesterday|tomorrow|next|then|also|and|but|however|please)\s+",
        # "On my side, I reviewed the PR" / "From my end we deployed" — speaker framing, not task text
        r"^(?:(?:on|from|at)\s+(?:my|our)\s+(?:side|end|part)|as\s+for\s+(?:me|us)|speaking\s+for\s+(?:myself|me))[,:\s]+",
        r"^(i|we)\s+(?:have|had|will|'ll|am|are|must|should|need\s+to|have\s+to|plan\s+to|want\s+to|going\s+to|worked\s+on|working\s+on|completed|finished|done\s+with|still\s+need\s+to|took\s+care\s+of|handled|wrapped\s+up|covered)\s+",
        r"^(?:let'?s|need\s+to|have\s+to|should|must|my\s+plan\s+is\s+to|plan\s+to|working\s+on|completed|finished|pending\s+is|blocked\s+by)\s+",
        # Reported work keeps its verb — "I reviewed the PR" reads better as "Reviewed the PR"
        # than as the bare noun phrase "The PR".
        r"^(?:i|we)\s+(?:just\s+|already\s+|also\s+|then\s+)?(?=(?:reviewed|merged|released|migrated|refactored|documented|configured|integrated|shipped|verified|tested|deployed|fixed|updated|created|built|implemented|resolved|submitted|added|wrote|removed)\s+)",
        r"^(?:hello,?\s*)",
    ]
    changed = True
    while changed:
        changed = False
        for pat in prefixes:
            nxt = re.sub(pat, "", s, flags=re.IGNORECASE).strip(" .,-:;")
            if nxt != s:
                s = nxt
                changed = True
    # v2: professional wording (fillers, slang, profanity, Hinglish/Gujlish word order)
    s = professionalize(s, max_len=160) or s
    # Trim trailing status / temporal markers cleanly (no dangling 'by'/'for')
    s = re.sub(
        r"\s+(?:is still pending|are still pending|is pending|are pending|remains pending|is remaining|are remaining|is left|are left|(?:by\s+|due\s+|for\s+)?(?:tomorrow|today))\.?$",
        "",
        s,
        flags=re.IGNORECASE,
    ).strip(" .,-:;")
    if not s:
        return "Follow-up task from voice update"
    return s[0].upper() + s[1:][:119]


def _try_ollama_summarize(english_text: str) -> Optional[Dict[str, Any]]:
    """Optional free local Ollama call (only if config asr.ollama_enabled is True)."""
    cfg = get_config()["asr"]
    if not cfg.get("ollama_enabled", False):
        return None
    prompt = (
        "Extract structured employee daily stand-up JSON from this transcript. "
        "STRICTLY IGNORE greetings (hi, hello, namaste, kem cho), farewells (bye, see you tomorrow, alvida, aavjo), "
        "thank-you phrases (thanks, shukriya, dhanyavaad, aabhar), small talk, and laughter (haha, lol). "
        "Rewrite every task and bullet cleanly in formal, professional business English regardless of whether the input was English, Hindi, Gujarati, Hinglish, or Gujlish. "
        'Return ONLY valid JSON with keys: "summary" (string), '
        '"completed" (array of strings), "pending" (array of strings), '
        '"tomorrow" (array of strings), "blockers" (array of strings).\n\n'
        f'Transcript: "{english_text}"'
    )
    payload = json.dumps({
        "model": cfg.get("ollama_model", "llama3.2:1b"),
        "prompt": prompt,
        "stream": False,
        "format": "json",
    }).encode("utf-8")
    base_url = str(cfg.get('ollama_url', 'http://127.0.0.1:11434')).rstrip('/')
    if not is_loopback_url(base_url):  # v2: local-first — never send transcripts off the machine
        return None
    req = urllib.request.Request(
        f"{base_url}/api/generate",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with loopback_opener().open(req, timeout=8) as resp:
            body = json.loads(resp.read().decode("utf-8"))
            parsed = json.loads(body.get("response", "{}"))
            if isinstance(parsed, dict) and "summary" in parsed:
                return parsed
    except Exception:
        return None
    return None


def is_loopback_url(url: str) -> bool:
    """v2: True only for http(s) URLs whose host is a loopback address (127.0.0.0/8, ::1, localhost)."""
    import ipaddress
    import socket
    from urllib.parse import urlsplit
    try:
        parts = urlsplit(str(url or ""))
    except ValueError:
        return False
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password:
        return False
    host = parts.hostname.strip("[]").lower()
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        pass
    if host != "localhost":
        return False
    try:
        infos = socket.getaddrinfo(host, parts.port or 80, proto=socket.IPPROTO_TCP)
    except OSError:
        return False
    return bool(infos) and all(ipaddress.ip_address(i[4][0].split("%")[0]).is_loopback for i in infos)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # never follow redirects off loopback
        return None


def loopback_opener():
    """urllib opener with proxies disabled (env proxies must never see local LLM traffic) and no redirects."""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


def format_duration_label(minutes: float) -> str:
    """Format duration cleanly in hours/minutes (e.g. '45m', '1h', '1h 30m')."""
    mins = max(0, int(round(float(minutes or 0.0))))
    hrs, rem = divmod(mins, 60)
    if hrs and rem:
        return f"{hrs}h {rem}m"
    if hrs:
        return f"{hrs}h"
    return f"{rem}m"


def apply_timing_guardrail(
    raw_minutes: Any,
    fallback_minutes: float = 90.0,
    min_min: float = 15.0,
    max_min: float = 480.0,
    snap_step: float = 15.0,
) -> float:
    """
    Deterministic Guardrail ensuring AI/LLM or NLP duration outputs stay realistic,
    finite, clamped within [min_min, max_min], and snapped to clean 15-min increments.
    """
    import math
    try:
        val = float(raw_minutes)
        if not math.isfinite(val) or val <= 0:
            val = fallback_minutes
    except (TypeError, ValueError):
        val = fallback_minutes
    clamped = max(min_min, min(max_min, val))
    snapped = round(clamped / snap_step) * snap_step
    return float(max(min_min, min(max_min, snapped)))


def extract_spoken_minutes(clause: str) -> Optional[float]:
    """Extract explicit duration mentions like 'took 2 hours', '45 mins', 'half an hour'."""
    low = (clause or "").lower()
    if "half an hour" in low or "half hour" in low:
        return 30.0
    m_hr = re.search(r"\b(\d+(?:\.\d+)?)\s*(?:hours?|hrs?)\b", low)
    m_mn = re.search(r"\b(\d+(?:\.\d+)?)\s*(?:minutes?|mins?)\b", low)
    if m_hr and m_mn:
        return float(m_hr.group(1)) * 60.0 + float(m_mn.group(1))
    if m_hr:
        return float(m_hr.group(1)) * 60.0
    if m_mn:
        return float(m_mn.group(1))
    return None


def compute_variance_label(expected_min: float, actual_min: float) -> str:
    diff = int(round(actual_min - expected_min))
    if abs(diff) < 10:
        return "On expected time"
    if diff < 0:
        return f"{format_duration_label(abs(diff))} faster"
    return f"+{format_duration_label(diff)} over expected"


def _infer_complexity_and_minutes(clause: str) -> Tuple[str, float]:
    low = clause.lower()
    explicit = extract_spoken_minutes(clause)
    if any(w in low for w in ("architecture", "migration", "integration", "security", "api", "performance", "pipeline", "diarization", "refactor")):
        comp, base = "High", 150.0
    elif any(w in low for w in ("typo", "rename", "color", "copy", "minor", "button", "note", "cleanup")):
        comp, base = "Low", 45.0
    elif any(w in low for w in ("bug", "dashboard", "deploy", "feature", "login", "payment", "testing", "qa", "database")):
        comp, base = "Medium", 90.0
    else:
        comp, base = "Medium", 60.0
    return comp, apply_timing_guardrail(explicit if explicit is not None else base, fallback_minutes=base)


def annotate_work_items_with_timing(
    completed: List[str],
    pending: List[str],
    tomorrow: List[str],
    ref_dt: Optional[datetime] = None,
    user_tasks: Optional[list] = None,
) -> Dict[str, List[Dict[str, Any]]]:
    """
    Free Guardrail-validated timing annotator for Completed, Pending, and Tomorrow items.
    Links matching Task rows when available for exact completion timestamps & actual vs expected durations.
    """
    now_ref = ref_dt or datetime.now(timezone.utc)
    if now_ref.tzinfo is None:
        now_ref = now_ref.replace(tzinfo=timezone.utc)
    tasks_list = list(user_tasks or [])

    def _find_matching_task(title_text: str):
        tgt = (title_text or "").strip().lower()
        best_t = None
        best_r = 0.0
        for t in tasks_list:
            tt = (getattr(t, "title", "") or "").strip().lower()
            if tt == tgt or (tgt in tt and len(tgt) >= 6):
                return t
            r = difflib.SequenceMatcher(None, tgt, tt).ratio()
            if r > best_r:
                best_r = r
                best_t = t
        return best_t if best_r >= 0.72 else None

    comp_details: List[Dict[str, Any]] = []
    for item in completed:
        mt = _find_matching_task(item)
        _, est_ai = _infer_complexity_and_minutes(item)
        spoken = extract_spoken_minutes(item)
        if mt is not None:
            exp_m = apply_timing_guardrail(float(getattr(mt, "estimated_hours", 1.5) or 1.5) * 60.0, fallback_minutes=est_ai)
            logged = float(getattr(mt, "logged_minutes", 0.0) or 0.0)
            act_m = apply_timing_guardrail(logged if logged > 0 else (spoken or exp_m), fallback_minutes=exp_m, max_min=720.0)
            done_dt = getattr(mt, "updated_at", None) or getattr(mt, "created_at", None) or now_ref
        else:
            exp_m = apply_timing_guardrail(est_ai)
            act_m = apply_timing_guardrail(spoken if spoken is not None else exp_m, fallback_minutes=exp_m, max_min=720.0)
            done_dt = now_ref
        if done_dt.tzinfo is None:
            done_dt = done_dt.replace(tzinfo=timezone.utc)
        comp_details.append({
            "text": item,
            "completed_at": done_dt.isoformat(),
            "completed_label": done_dt.strftime("%b %d, %I:%M %p"),
            "expected_minutes": int(exp_m),
            "expected_label": format_duration_label(exp_m),
            "actual_minutes": int(act_m),
            "actual_label": format_duration_label(act_m),
            "variance_label": compute_variance_label(exp_m, act_m),
        })

    pend_details: List[Dict[str, Any]] = []
    for item in pending:
        mt = _find_matching_task(item)
        _, est_ai = _infer_complexity_and_minutes(item)
        if mt is not None:
            exp_m = apply_timing_guardrail(float(getattr(mt, "estimated_hours", 1.5) or 1.5) * 60.0, fallback_minutes=est_ai)
            dl = getattr(mt, "deadline", None)
            target_lbl = f"Due {dl.strftime('%b %d')}" if dl else f"Due {now_ref.strftime('%b %d')}"
        else:
            exp_m = apply_timing_guardrail(est_ai)
            target_lbl = f"Due {now_ref.strftime('%b %d')}"
        pend_details.append({
            "text": item,
            "target_label": target_lbl,
            "expected_minutes": int(exp_m),
            "expected_label": format_duration_label(exp_m),
        })

    tmrw_dt = now_ref + timedelta(days=1)
    tmrw_details: List[Dict[str, Any]] = []
    for item in tomorrow:
        mt = _find_matching_task(item)
        _, est_ai = _infer_complexity_and_minutes(item)
        exp_m = apply_timing_guardrail(
            float(getattr(mt, "estimated_hours", 1.5) or 1.5) * 60.0 if mt is not None else est_ai,
            fallback_minutes=est_ai,
        )
        tmrw_details.append({
            "text": item,
            "target_label": f"Tomorrow ({tmrw_dt.strftime('%b %d')})",
            "expected_minutes": int(exp_m),
            "expected_label": format_duration_label(exp_m),
        })

    return {
        "completed_work_details": comp_details,
        "pending_work_details": pend_details,
        "tomorrow_plan_details": tmrw_details,
    }


def extract_voice_command(clause: str) -> Optional[ExtractedTaskItem]:
    """
    Alexa-style voice command & natural delegation parser:
      - "Add a task: fix payment bug, high priority, due Friday"
      - "Assign task API integration to Rahul, project Backend, due tomorrow"
      - "Hey TaskMeet, tell Rahul to fix login bug by tomorrow high priority"
      - "Ask Priya to review API docs, project Backend"
      - "Rahul needs to deploy QA build today"
      - "Remind me to complete QA testing tomorrow"
    """
    cleaned_clause = _strip_wake_words(clause)
    if not cleaned_clause or _is_non_task_chatter(cleaned_clause):
        return None
    leading_tomorrow = "tomorrow" in cleaned_clause.lower()
    cleaned_clause = re.sub(
        r"^(?:today|tomorrow|yesterday|now|then|next|also|finally)[,:\s]+",
        "",
        cleaned_clause,
        flags=re.IGNORECASE,
    ).strip()
    if not cleaned_clause:
        return None

    assignee_name: Optional[str] = None
    rest: Optional[str] = None
    is_explicit_cmd = False

    m_explicit = re.match(
        r"^(?:add\s+(?:a\s+)?task|create\s+(?:a\s+)?task|new\s+task|make\s+(?:a\s+)?task|assign\s+(?:a\s+)?task|give\s+(?:a\s+)?task|schedule\s+(?:a\s+)?task|remind\s+(?:me|us)\s+to)\s*[:,-]?\s*(.+)$",
        cleaned_clause,
        flags=re.IGNORECASE,
    )
    if m_explicit:
        rest = m_explicit.group(1).strip()
        is_explicit_cmd = True
    else:
        m_delegate = re.match(
            r"^(?:tell|ask|remind|instruct|have|assign)\s+([A-Za-z][a-zA-Z]+(?:\s+[A-Za-z][a-zA-Z]+)?)\s+(?:to|about|for)\s+(.+)$",
            cleaned_clause,
            flags=re.IGNORECASE,
        )
        if m_delegate:
            cand = m_delegate.group(1).strip()
            if cand.lower() in ("me", "us", "myself"):
                rest = m_delegate.group(2).strip()
            elif _looks_like_person_name(cand):
                assignee_name = cand.title()
                rest = m_delegate.group(2).strip()
        else:
            m_person = re.match(
                r"^([A-Za-z][a-zA-Z]+(?:\s+[A-Za-z][a-zA-Z]+)?)[,:]?\s+(?:needs?\s+to|has\s+to|have\s+to|should|must|will|please|kindly|can\s+you|could\s+you)\s+(.+)$",
                cleaned_clause,
                flags=re.IGNORECASE,
            )
            if m_person and _looks_like_person_name(m_person.group(1).strip()):
                assignee_name = m_person.group(1).strip().title()
                rest = m_person.group(2).strip()

    if not rest:
        # "assign the Kubernetes auto-scaling task to Dhrumi" — a delegation stated the other way
        # round, with the work first and the person last. Without this it became a Pending task on
        # the SPEAKER instead of an assignment to the person named.
        m_assign_to = re.match(
            r"^(?:assign|re-?assign|allocate|hand\s+over|hand\s+off|give|pass)\s+(.+?)\s+(?:to|over\s+to)\s+"
            r"([A-Za-z][a-zA-Z]+(?:\s+[A-Za-z][a-zA-Z]+)?)\s*[.,!]?$",
            cleaned_clause,
            flags=re.IGNORECASE,
        )
        if m_assign_to and _looks_like_person_name(m_assign_to.group(2).strip()):
            assignee_name = m_assign_to.group(2).strip().title()
            rest = m_assign_to.group(1).strip(" .,-:;")
            is_explicit_cmd = True
    if not rest:
        return None
    if not is_explicit_cmd and not is_genuine_task(rest):
        return None
    if is_social_or_noise(rest):
        return None

    prio = _infer_priority(rest)
    if "urgent" in rest.lower() or "asap" in rest.lower() or "immediately" in rest.lower():
        prio = "High"
    dl_days = 1 if ("tomorrow" in rest.lower() or leading_tomorrow) else (7 if "next week" in rest.lower() else (3 if "this week" in rest.lower() else 0))
    m_days = re.search(r"\bin\s+(\d+)\s+days?\b", rest, flags=re.IGNORECASE)
    if m_days:
        dl_days = max(0, min(60, int(m_days.group(1))))
    weekdays = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
    for idx, wd in enumerate(weekdays):
        if wd in rest.lower():
            cur = datetime.now(timezone.utc).weekday()
            diff = (idx - cur) % 7
            dl_days = diff if diff > 0 else 7
            break

    if not assignee_name:
        m_assign = re.search(
            r"(?:,?\s*\b(?:assign(?:ed)?\s+to|to|for)\s+)([A-Za-z][a-zA-Z]+(?:\s+[A-Za-z][a-zA-Z]+)?)(?=\s*(?:,|$|\b(?:high|medium|low|urgent|asap|due|by|project|tomorrow|today|next|this)\b))",
            rest,
            flags=re.IGNORECASE,
        )
        if m_assign:
            cand = m_assign.group(1).strip()
            if _looks_like_person_name(cand):
                assignee_name = cand.title()

    project_name = _infer_project(rest)
    if project_name == "Voice Update":
        project_name = "Voice Command"
    m_proj = re.search(
        r"\bproject\s+([A-Za-z0-9_-]+(?:\s+(?!asap\b|urgent(?:ly)?\b|high\b|medium\b|low\b|due\b|by\b|tomorrow\b|today\b|next\b|this\b|please\b)[A-Za-z0-9_-]+)?)",
        rest,
        flags=re.IGNORECASE,
    )
    if m_proj:
        project_name = m_proj.group(1).strip(" .,-:;")[:40]

    clean_title = re.sub(
        r",?\s*\b(?:with\s+)?(?:high|medium|low)\s+priority\b|,?\s*\b(?:due|by)\s+(?:today|tomorrow|next\s+week|this\s+week|\w+)\b|,?\s*\bin\s+\d+\s+days?\b|,?\s*\bproject\s+[A-Za-z0-9_-]+(?:\s+[A-Za-z0-9_-]+)?|,?\s*\b(?:asap|urgently|please)\b",
        "",
        rest,
        flags=re.IGNORECASE,
    )
    if assignee_name:
        clean_title = re.sub(
            rf",?\s*\b(?:assign(?:ed)?\s+to|to|for)\s+{re.escape(assignee_name)}\b",
            "",
            clean_title,
            flags=re.IGNORECASE,
        )
    clean_title = re.sub(r"\s+(?:tomorrow|today)\.?$", "", clean_title, flags=re.IGNORECASE).strip(" .,-:;")
    if not clean_title:
        return None
    comp, mins = _infer_complexity_and_minutes(clean_title)
    return ExtractedTaskItem(
        title=clean_title[0].upper() + clean_title[1:][:119],
        status="Pending",
        priority=prio,
        deadline_days=dl_days,
        project=project_name,
        notes="Created via smart voice summary & auto-assignment.",
        complexity=comp,
        estimated_minutes=mins,
        assignee_name=assignee_name,
    )


def generate_follow_up_questions(
    completed: List[str],
    pending: List[str],
    tomorrow: List[str],
    blockers: List[str],
) -> List[str]:
    """Ask targeted follow-up questions if stand-up details are missing."""
    questions: List[str] = []
    if not completed:
        questions.append("Which task or milestone did you complete today?")
    if not tomorrow:
        questions.append("What is your top priority planned for tomorrow?")
    if pending and not blockers:
        questions.append("Are there any blockers or dependencies slowing down your pending items?")
    return questions


def verify_proof_relevance(task_title: str, proof_text: str) -> str:
    """Offline proof-of-work verification against URLs, commit/PR refs, and title keywords."""
    p = (proof_text or "").strip()
    if not p:
        return "No proof attached."
    has_ref = bool(re.search(r"https?://|github\.com|gitlab\.com|pr\s*#?\d+|commit\s+[0-9a-f]{6,}|\b[0-9a-f]{7,40}\b", p, re.I))
    title_words = {w.lower() for w in re.findall(r"[a-zA-Z]{4,}", task_title or "")}
    proof_words = {w.lower() for w in re.findall(r"[a-zA-Z]{4,}", p)}
    overlap = title_words & proof_words
    if has_ref and overlap:
        return f"Verified link/commit & keyword match ({', '.join(sorted(overlap)[:3])})."
    if has_ref:
        return "Reference/commit link attached; keywords differ slightly — quick supervisor check suggested."
    if overlap:
        return f"Description aligns with task keywords ({', '.join(sorted(overlap)[:3])})."
    return "Low keyword overlap with task title — please clarify attachment link."


def summarize_work_update(english_text: str, speaker_name: Optional[str] = None) -> WorkSummaryResult:
    """
    Parse an English-translated voice update into structured work progress + actionable tasks.
    """
    raw_input = (english_text or "").strip()
    text = _strip_wake_words(raw_input)
    if not text:
        return WorkSummaryResult(
            english_summary=(
                f"{speaker_name + ': ' if speaker_name else ''}Greeting / speaker introduction noted (no work tasks mentioned)."
                if raw_input
                else "No speech content was captured."
            ),
            summarizer_used="local-nlp-v1",
        )

    # First detect Alexa-style spoken commands & bilingual natural task delegations across clauses
    cmd_pieces = re.split(
        r"(?<=[.!?।])\s+|;\s*|\s+\b(?:and|aur|ane)\s+(?=(?:add|create|new|make|assign|give|schedule|tell|ask|remind|instruct|i\b|we\b|today|tomorrow|[A-Za-z]+\s+(?:needs?\s+to|has\s+to|should|must|will|ko\b|ne\b|kal\b|kale\b)))",
        text,
        flags=re.IGNORECASE,
    )
    tasks: List[ExtractedTaskItem] = []
    voice_cmds: List[str] = []
    seen_titles: set[Tuple[str, str]] = set()
    delegated_notes: List[str] = []
    for raw_piece in cmd_pieces:
        cmd_item = extract_voice_command(raw_piece)
        if cmd_item is None:
            own = extract_owner(raw_piece)
            if own and is_genuine_task(own.remainder):
                clean_rem = normalize_task_title_v2(own.remainder)
                if clean_rem and len(clean_rem) >= 3:
                    due_hit = resolve_due_date(own.remainder)
                    prio_v, _ = infer_priority_v2(raw_piece)
                    comp_v, mins_v = _infer_complexity_and_minutes(clean_rem)
                    cmd_item = ExtractedTaskItem(
                        title=clean_rem,
                        status="Completed" if own.kind == "completed" else "Pending",
                        priority=prio_v,
                        deadline_days=max(0, due_hit.days_from_ref) if due_hit else 0,
                        project=_infer_project(clean_rem),
                        notes=f"Assigned via bilingual voice detection ({own.language}).",
                        complexity=comp_v,
                        estimated_minutes=apply_timing_guardrail(mins_v),
                        assignee_name=own.name,
                    )
        if cmd_item:
            tasks.append(cmd_item)
            voice_cmds.append(cmd_item.title)
            seen_titles.add((cmd_item.title.lower(), cmd_item.status))
            who_tag = f"{cmd_item.assignee_name}: " if cmd_item.assignee_name else ""
            delegated_notes.append(f"{who_tag}{cmd_item.title}")

    ollama_data = _try_ollama_summarize(text)
    tomorrow_deadline_titles: set[str] = set()
    if ollama_data:
        completed = [professionalize(str(x)) or str(x).strip() for x in ollama_data.get("completed", []) if str(x).strip() and not is_social_or_noise(str(x))]
        pending = [professionalize(str(x)) or str(x).strip() for x in ollama_data.get("pending", []) if str(x).strip() and not is_social_or_noise(str(x))]
        tomorrow = [professionalize(str(x)) or str(x).strip() for x in ollama_data.get("tomorrow", []) if str(x).strip() and not is_social_or_noise(str(x))]
        blockers = [professionalize(str(x)) or str(x).strip() for x in ollama_data.get("blockers", []) if str(x).strip() and not is_social_or_noise(str(x))]
        summary = str(ollama_data.get("summary", text)).strip()
        used = "local-ollama"
    else:
        used = "local-nlp-v1"
        # Split on sentence boundaries (including Devanagari danda '।') and contrasting/planning conjunctions across EN/HI/GU
        raw_parts = re.split(
            r"(?<=[.!?।])\s+|\s*।\s*|\b(?:but|however|while|although|whereas|lekin|magar|parantu|pan)\b",
            text,
            flags=re.IGNORECASE,
        )
        clauses: List[str] = []
        for p in raw_parts:
            sub = re.split(
                r"(?:,\s*|\s+\b(?:and|aur|ane)\s+)(?=(?:tomorrow|kal\b|kale\b|next\b|i\s+(?:will|'ll|plan|have|had|am|did|completed|finished|done|covered|handled|took|still|need)|my\s+|we\s+|please\b|can\s+you\b|could\s+you\b|don'?t\s+forget\b|remember\s+to\b|make\s+sure\b|look\s+into\b|follow\s+up\b|fix\b|deploy\b|update\b|check\b|review\b|send\b|share\b|prepare\b|test\b|resolve\b|assign\b|investigate\b|schedule\b|write\b|[A-Z][a-z]+\s+(?:please|kindly|needs\s+to|has\s+to|will)\b|(?:completed|finished|fixed|deployed|updated|created|built|implemented|tested|resolved|reviewed|submitted|merged|released|migrated|refactored|documented|configured|cleaned|handled|covered|wrapped\s+up|took\s+care\s+of|worked\s+on)\s+(?:the|a|an|our|my|its|all|both|these|those|some|two|three|four|[^\W\d_]{3,})|still\b|pending\b|remaining\b|currently\b|blocked\b|also\b|[^,.!?।]{1,60}\b(?:is|are|was|were|hai|hain|che|chhe)\s+(?:still\s+)?(?:pending|remaining|left|incomplete|blocked|done|completed|finished|baki|baaki|ruka|atkyu)\b))",
                p,
                flags=re.IGNORECASE,
            )
            for s in sub:
                if _is_non_task_chatter(s):
                    continue
                cleaned = _strip_wake_words(re.sub(r"^(?:hello|hi+|hey+|namaste|kem\s+cho|team|good\s+(?:morning|afternoon|evening|night))[,\s!]+", "", s, flags=re.IGNORECASE).strip(" ,.;:।"))
                cleaned = strip_social_suffix(strip_social_prefix(cleaned)).strip(" ,.;:।")
                if len(cleaned) >= 3 and not _is_non_task_chatter(cleaned):
                    clauses.append(cleaned)

        completed, pending, tomorrow, blockers = [], [], [], []
        for cl in clauses:
            if _is_non_task_chatter(cl) or extract_voice_command(cl):
                continue
            own_cl = extract_owner(cl)
            if own_cl and any(k[0] == (normalize_task_title_v2(own_cl.remainder) or "").lower() for k in seen_titles):
                continue
            if not is_genuine_task(cl):
                continue
            low = cl.lower()
            if any(k in low for k in ("blocked", "blocker", "waiting for", "waiting on", "stuck", "cannot proceed", "can't proceed", "issue with", "problem with", "error in", "dependency on", "on hold", "held up", "awaiting", "no response from", "has not shared", "have not shared", "hasn't shared", "haven't shared", "atka hua", "atki hui", "ruka hua", "atkyu", "अटका", "रुका", "અટકેલું", "રોકાયેલું")):
                blockers.append(cl)
                pending.append(cl)
            elif any(k in low for k in ("tomorrow", "next i will", "plan to", "going to", "will complete", "will finish", "will start", "will work", "kal tak", "kale", "parso", "aavti kale", "कल", "परसों", "કાલે", "આવતીકાલે")):
                tomorrow.append(cl)
            elif any(k in low for k in ("pending", "remaining", "is left", "are left", "left to", "work left", "task left", "incomplete", "not completed", "did not complete", "didn't complete", "could not complete", "couldn't complete", "unable to complete", "not finished", "haven't finished", "haven't done", "didn't finish", "didn't do", "not yet", "yet to", "still need to", "need to complete", "have to", "has to", "in progress", "still working", "ongoing", "due", "baki hai", "baaki hai", "baki che", "baaki che", "pending che", "chalu hai", "chalu che", "karna hai", "karni hai", "karvanu che", "बाकी", "लंबित", "करना है", "બાકી", "કરવાનું છે")):
                pending.append(cl)
            elif any(k in low for k in ("completed", "finished", "done", "built", "fixed", "deployed", "updated", "created", "implemented", "tested", "resolved", "submitted", "reviewed", "merged", "released", "migrated", "refactored", "documented", "configured", "integrated", "shipped", "verified", "rolled out", "cleaned up", "set up", "worked on", "took care of", "handled", "wrapped up", "covered", "took over", "looked after", "already did", "kar diya", "kar liya", "ho gaya", "puru karyu", "thai gayu", "kari didhu", "पूरा हो गया", "कर दिया", "પૂરું થઈ ગયું", "કરી દીધું")):
                completed.append(cl)
            elif has_task_signal(cl):
                # Unclassified but carries real task evidence (action verb, obligation, request, deadline)
                pending.append(cl)
            # else: not a genuine task (opinion, small talk, laughter) → never becomes a task

        # Resolve pronominal tomorrow plans like "I will do it tomorrow" -> link to latest pending task
        resolved_tomorrow: List[str] = []
        pronominal_pat = re.compile(
            r"^(?:i\s+(?:will|'ll|am\s+going\s+to|plan\s+to)\s+|we\s+(?:will|'ll)\s+)?(?:do|complete|finish|handle|work\s+on|take\s+care\s+of)\s+(?:it|that|this|them)(?:\s+tomorrow)?$",
            re.IGNORECASE,
        )
        for t in tomorrow:
            if pronominal_pat.match(t.strip(" .!?,;")):
                if pending:
                    ref_item = pending[-1]
                    tomorrow_deadline_titles.add(_clean_task_title(ref_item).lower())
                    if ref_item not in resolved_tomorrow:
                        resolved_tomorrow.append(ref_item)
                continue
            resolved_tomorrow.append(t)
        tomorrow = resolved_tomorrow

        # Build concise executive English summary
        who = speaker_name or "The speaker"
        parts = []
        if completed:
            parts.append(f"Completed: {'; '.join(_clean_task_title(c) for c in completed)}.")
        if pending:
            parts.append(f"Pending work: {'; '.join(_clean_task_title(p) for p in pending)}.")
        if delegated_notes:
            parts.append(f"Assigned tasks: {'; '.join(delegated_notes)}.")
        if tomorrow:
            parts.append(f"Tomorrow's plan: {'; '.join(_clean_task_title(t) for t in tomorrow)}.")
        if blockers:
            parts.append(f"Blockers noted: {'; '.join(professionalize(b) or b for b in blockers)}.")
        summary = (f"{who} update — " + " ".join(parts)) if parts else f"{who}: no work items were mentioned."

    # Build auto-assigned Task items (pending & tomorrow are Pending; completed are Completed)
    def _add_task(clause: str, status: str, deadline_days: int, is_blocker: bool = False):
        if _is_non_task_chatter(clause) or not has_task_signal(clause) or extract_voice_command(clause):
            return
        title = _clean_task_title(clause)
        key = (title.lower(), status)
        if key in seen_titles or len(title) < 3:
            return
        seen_titles.add(key)
        comp, mins = _infer_complexity_and_minutes(clause)
        tasks.append(
            ExtractedTaskItem(
                title=title,
                status=status,
                priority=_infer_priority(clause, is_blocker=is_blocker),
                deadline_days=deadline_days,
                project=_infer_project(clause),
                notes=f"Auto-extracted from voice update ({'blocker' if is_blocker else status.lower()}).",
                complexity=comp,
                estimated_minutes=apply_timing_guardrail(mins),
            )
        )

    for b in blockers:
        _add_task(b, "Pending", 0, is_blocker=True)
    for p in pending:
        is_in_prog = "in progress" in p.lower() or "working on" in p.lower()
        dl = 1 if _clean_task_title(p).lower() in tomorrow_deadline_titles else 0
        _add_task(p, "In Progress" if is_in_prog else "Pending", dl)
    for t in tomorrow:
        _add_task(t, "Pending", 1)
    for c in completed:
        _add_task(c, "Completed", 0)

    clean_completed = [_clean_task_title(x) for x in completed]
    clean_pending = [_clean_task_title(x) for x in pending]
    clean_tomorrow = [_clean_task_title(x) for x in tomorrow]
    follow_ups = generate_follow_up_questions(clean_completed, clean_pending, clean_tomorrow, blockers)
    timing_details = annotate_work_items_with_timing(clean_completed, clean_pending, clean_tomorrow)

    return WorkSummaryResult(
        english_summary=summary,
        completed_work=clean_completed,
        pending_work=clean_pending,
        tomorrow_plan=clean_tomorrow,
        completed_work_details=timing_details["completed_work_details"],
        pending_work_details=timing_details["pending_work_details"],
        tomorrow_plan_details=timing_details["tomorrow_plan_details"],
        blockers=blockers,
        follow_up_questions=follow_ups,
        voice_commands_detected=voice_cmds,
        tasks=tasks,
        summarizer_used=used,
    )


# ── Labelled summary sections (keeps edited summary text and work lists in sync) ──
# summarize_work_update() writes summaries as
#   "<Name> update — Completed: a; b. Pending work: c. Assigned tasks: ... Tomorrow's plan: d. Blockers noted: e."
# When a manager edits that text, the Completed / Pending / Tomorrow / Blockers lists must follow it.
_SUMMARY_SECTION_LABELS: List[Tuple[str, str]] = [
    ("completed_work", r"completed(?:\s+work)?"),
    ("pending_work", r"pending(?:\s+work)?"),
    ("_assigned", r"assigned\s+tasks"),
    ("tomorrow_plan", r"tomorrow(?:['’]s)?(?:\s+plan)?|plan\s+for\s+tomorrow"),
    ("blockers", r"blockers?(?:\s+noted)?"),
]
_SUMMARY_SECTION_TITLES = {
    "completed_work": "Completed",
    "pending_work": "Pending work",
    "_assigned": "Assigned tasks",
    "tomorrow_plan": "Tomorrow's plan",
    "blockers": "Blockers noted",
}
_SUMMARY_LIST_KEYS = ("completed_work", "pending_work", "tomorrow_plan", "blockers")
_SUMMARY_LABEL_RE = re.compile(
    r"(?<![A-Za-z'’])(?:"
    + "|".join(f"(?P<{key.lstrip('_')}>{pat})" for key, pat in _SUMMARY_SECTION_LABELS)
    + r")\s*:",
    re.IGNORECASE,
)


def _summary_label_matches(text: str) -> List[Tuple[str, "re.Match[str]"]]:
    out = []
    for m in _SUMMARY_LABEL_RE.finditer(text or ""):
        key = next(k for k, _ in _SUMMARY_SECTION_LABELS if m.group(k.lstrip("_")) is not None)
        out.append((key, m))
    return out


def _split_section_items(body: str) -> List[str]:
    items = []
    for part in re.split(r"[;\n]+|(?<=[.!?])\s+", body or ""):
        item = part.strip().lstrip("-*•·").strip().rstrip(" .;,").strip()
        if item:
            items.append(item)
    return items


def parse_summary_sections(text: str) -> Optional[Dict[str, List[str]]]:
    """
    Extract the Completed / Pending / Tomorrow / Blockers lists from labelled summary text.
    Returns None when the text has no section labels (free-form text). When labels are present,
    any section that is missing from the text comes back as an empty list (the manager removed it).
    """
    matches = _summary_label_matches(text)
    if not matches:
        return None
    sections: Dict[str, List[str]] = {k: [] for k in _SUMMARY_LIST_KEYS}
    for i, (key, m) in enumerate(matches):
        end = matches[i + 1][1].start() if i + 1 < len(matches) else len(text)
        if key in sections:
            sections[key].extend(_split_section_items(text[m.end():end]))
    return sections


def rebuild_summary_sections(
    text: str,
    completed_work: List[str],
    pending_work: List[str],
    tomorrow_plan: List[str],
    blockers: List[str],
) -> str:
    """
    Rewrite the labelled sections of a summary so they match the given lists, keeping the
    leading "<Name> update — " prefix and any "Assigned tasks:" section. Free-form text
    (no section labels) is returned unchanged.
    """
    matches = _summary_label_matches(text)
    if not matches:
        return text
    prefix = text[: matches[0][1].start()]
    assigned = ""
    for i, (key, m) in enumerate(matches):
        if key == "_assigned":
            end = matches[i + 1][1].start() if i + 1 < len(matches) else len(text)
            assigned = text[m.end():end].strip().rstrip(" .;")
    values = {
        "completed_work": completed_work,
        "pending_work": pending_work,
        "_assigned": [assigned] if assigned else [],
        "tomorrow_plan": tomorrow_plan,
        "blockers": blockers,
    }
    parts = []
    for key, _ in _SUMMARY_SECTION_LABELS:
        items = [str(x).strip() for x in values[key] if str(x).strip()]
        if items:
            parts.append(f"{_SUMMARY_SECTION_TITLES[key]}: {'; '.join(items)}.")
    return (prefix + (" ".join(parts) or "No work items listed.")).strip()


def extract_spoken_name_candidate(english_text: str) -> Tuple[Optional[str], str]:
    """
    Extract a speaker name when the speaker responds to 'Please tell me your name'.
    Returns (candidate_name_or_None, remaining_update_text).
    Examples:
      "My name is Rahul Sharma and today I completed the login screen" -> ("Rahul Sharma", "today I completed...")
      "I am Priya. API integration is pending." -> ("Priya", "API integration is pending.")
      "Harsh" -> ("Harsh", "")
    """
    text = (english_text or "").strip()
    if not text:
        return None, ""

    patterns = [
        r"(?:my name is|i am|this is|i'm|name is|myself)\s+([A-Za-z][A-Za-z\s]{1,35}?)(?:\s*(?:[,.!;]|\b(?:and|today|yesterday|tomorrow|speaking|here|so)\b)|$)",
        r"^([A-Za-z]{2,20}(?:\s+[A-Za-z]{2,20})?)[.!]?$",
    ]
    for pat in patterns:
        m = re.search(pat, text, flags=re.IGNORECASE)
        if m:
            name_cand = m.group(1).strip(" .,!")
            # Strip leftover words accidentally captured at end
            name_cand = re.sub(r"\b(speaking|here|today|hello|hi)\b", "", name_cand, flags=re.IGNORECASE).strip()
            remainder = (text[:m.start()] + " " + text[m.end():]).strip(" ,.;and")
            if name_cand and len(name_cand) >= 2:
                return name_cand, remainder

    return None, text


def match_user_by_spoken_name(candidate_name: str, users: list) -> Optional[Any]:
    """
    Match a spoken/typed name string against active User records using
    case-insensitive exact match, prefix/token match, then fuzzy similarity.
    """
    if not candidate_name or not users:
        return None

    target = candidate_name.strip().lower()
    # 1. Exact username or full_name match
    for u in users:
        if u.username.lower() == target or u.full_name.lower() == target:
            return u

    # 2. First name / token match (if unambiguous or best score)
    best_user = None
    best_ratio = 0.0
    for u in users:
        fn = u.full_name.lower()
        un = u.username.lower()
        tokens = fn.split() + [un]
        if target in tokens:
            return u
        for tok in [fn, un] + tokens:
            ratio = difflib.SequenceMatcher(None, target, tok).ratio()
            if ratio > best_ratio:
                best_ratio = ratio
                best_user = u

    if best_ratio >= 0.72:
        return best_user
    return None


# ══════════════════════════════════════════════════════════════════════════════
# v2 Phase 4 — richer, explainable extraction (additive; nothing above changes)
#   • owners:    "Amit will…", "assign to Neha", "tell Rahul to…",
#                Hinglish "Amit ko bolo …", "Neha kal tak report bhej dena", "Rahul ne … kar diya",
#                Gujlish  "Amit ne kehjo ke …", "Neha kale report mokli dejo", "Rahul e … puru karyu"
#   • dates:     today/EOD/tomorrow/day after/by Friday/next Monday/this week/end of month/in N days/
#                explicit dates + aaj/aaje/kal/kale/parso/parmdivase/somvar… → concrete dates
#   • priority:  urgent/asap/jaldi/turant/zaroori/important … with the matched phrase as the reason
#   • duplicates: Levenshtein ratio + token-set ratio (no rapidfuzz) against open tasks
# ══════════════════════════════════════════════════════════════════════════════
from datetime import date as _date  # noqa: E402

_WEEKDAYS_V2 = {
    "monday": 0, "somvar": 0, "somvaar": 0, "somwar": 0,
    "tuesday": 1, "mangalvar": 1, "mangalwar": 1, "mangalvaar": 1,
    "wednesday": 2, "budhvar": 2, "budhwar": 2, "budhvaar": 2,
    "thursday": 3, "guruvar": 3, "guruwar": 3, "guruvaar": 3, "brihaspativar": 3,
    "friday": 4, "shukravar": 4, "shukrawar": 4, "shukravaar": 4,
    "saturday": 5, "shanivar": 5, "shaniwar": 5, "shanivaar": 5,
    "sunday": 6, "ravivar": 6, "raviwar": 6, "ravivaar": 6, "itvar": 6,
}
_MONTHS_V2 = {m: i + 1 for i, m in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"))}
_WD_ALT = "|".join(sorted(_WEEKDAYS_V2, key=len, reverse=True))
_MON_ALT = r"jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?"

# Phrases are matched on lower-cased text; each rule → (regex, kind)
_DATE_RULES_V2 = [
    (re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b"), "iso"),
    (re.compile(rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?({_MON_ALT})\b"), "dmy"),
    (re.compile(rf"\b({_MON_ALT})\s+(\d{{1,2}})(?:st|nd|rd|th)?\b"), "mdy"),
    (re.compile(r"\b(?:day\s+after\s+tomorrow|parso|parson|parsoon|parmdivase|parmdivas|parm\s+divase)\b"), "d2"),
    (re.compile(rf"\b(?:next|agle|agla|agli|aavta|aavte|aavti|aavata)\s+({_WD_ALT})\b"), "next_wd"),
    (re.compile(rf"\b(?:this|is|aa|aavnar)\s+({_WD_ALT})\b"), "this_wd"),
    (re.compile(rf"\b({_WD_ALT})\b"), "wd"),
    (re.compile(r"\b(?:end\s+of\s+(?:the\s+)?month|eom|month\s+end|mahine\s+ke\s+(?:ant|end)|mahina\s+na\s+ante)\b"), "eom"),
    (re.compile(r"\b(?:next\s+week|agle\s+(?:hafte|hafta|week)|aavta\s+(?:athvadiye|athvadiya|week)|next\s+athvadiye)\b"), "next_week"),
    (re.compile(r"\b(?:end\s+of\s+(?:the\s+)?week|eow|this\s+week|is\s+(?:hafte|hafta|week)|aa\s+(?:athvadiye|athvadiya|week))\b"), "eow"),
    (re.compile(r"\b(?:in|within)\s+(\d{1,2})\s+days?\b|\b(\d{1,2})\s+(?:din|divas)\s*(?:mein|me|main|ma|maa|ni\s+andar|mai)\b"), "in_days"),
    (re.compile(r"\b(?:tomorrow|tmrw|tomorow|kal|kale|kaale|kaal|aavti\s*kale|awti\s*kale)\b"), "d1"),
    (re.compile(r"\b(?:today|tonight|eod|e\.o\.d|end\s+of\s+(?:the\s+)?day|aaj|aaje|aajે|aaj\s+raat|aaj\s+shaam|abhi)\b"), "d0"),
    (re.compile(r"\bby\s+(?:the\s+)?(\d{1,2})(?:st|nd|rd|th)\b"), "dom"),
]


@dataclass
class DueDateHit:
    due: _date
    phrase: str
    days_from_ref: int


def _ref_date(ref: Any = None) -> _date:
    if ref is None:
        return datetime.now(timezone.utc).date()
    if isinstance(ref, datetime):
        return ref.date()
    if isinstance(ref, _date):
        return ref
    try:
        return datetime.fromisoformat(str(ref)).date()
    except ValueError:
        return datetime.now(timezone.utc).date()


def resolve_due_date(text: str, ref: Any = None) -> Optional[DueDateHit]:
    """
    Resolve spoken/typed due dates (EN + Hinglish + Gujlish) to a concrete date relative to the
    meeting date `ref`. "next <weekday>" = that weekday in the following calendar week (Mon-start);
    a bare weekday = its next occurrence (a week ahead when it is today); "this week"/EOW = Friday.
    """
    low = (text or "").lower()
    if not low.strip():
        return None
    base = _ref_date(ref)
    for rx, kind in _DATE_RULES_V2:
        m = rx.search(low)
        if not m:
            continue
        due: Optional[_date] = None
        try:
            if kind == "iso":
                due = _date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            elif kind in ("dmy", "mdy"):
                day_s, mon_s = (m.group(1), m.group(2)) if kind == "dmy" else (m.group(2), m.group(1))
                mon = _MONTHS_V2[mon_s[:3]]
                due = _date(base.year, mon, int(day_s))
                if due < base - timedelta(days=31):
                    due = _date(base.year + 1, mon, int(day_s))
            elif kind == "d2":
                due = base + timedelta(days=2)
            elif kind == "next_wd":
                start_next_week = base + timedelta(days=7 - base.weekday())
                due = start_next_week + timedelta(days=_WEEKDAYS_V2[m.group(1)])
            elif kind == "this_wd":
                due = base + timedelta(days=(_WEEKDAYS_V2[m.group(1)] - base.weekday()) % 7)
            elif kind == "wd":
                diff = (_WEEKDAYS_V2[m.group(1)] - base.weekday()) % 7
                due = base + timedelta(days=diff or 7)
            elif kind == "eom":
                nxt = _date(base.year + (base.month // 12), base.month % 12 + 1, 1)
                due = nxt - timedelta(days=1)
            elif kind == "next_week":
                due = base + timedelta(days=7)
            elif kind == "eow":
                due = base + timedelta(days=max(0, 4 - base.weekday()))
            elif kind == "in_days":
                n = int(m.group(1) or m.group(2))
                due = base + timedelta(days=max(0, min(n, 120)))
            elif kind == "d1":
                due = base + timedelta(days=1)
            elif kind == "d0":
                due = base
            elif kind == "dom":
                dom = int(m.group(1))
                due = _date(base.year, base.month, dom)
                if due < base:
                    due = _date(base.year + (base.month // 12), base.month % 12 + 1, dom)
        except (ValueError, KeyError):
            due = None
        if due is not None:
            return DueDateHit(due=due, phrase=m.group(0), days_from_ref=(due - base).days)
    return None


_PRIORITY_HIGH_V2 = re.compile(
    r"\b(?:urgent(?:ly)?|asap|critical|top\s+priority|high\s+priority|highest\s+priority|p0|p1|immediately|"
    r"jaldi(?:\s+se)?|turant|fauran|zaroori|zaruri|jaroori|jaruri|bahut\s+important|important|"
    r"tatkal|jaldi\s+karo|vahela|vehla)\b", re.IGNORECASE)
_PRIORITY_LOW_V2 = re.compile(
    r"\b(?:low\s+priority|lowest\s+priority|no\s+rush|whenever|minor|nice\s+to\s+have|optional|baad\s+mein|"
    r"baad\s+me|aaram\s+se|araam\s+se|pachi|pachhi|nirante)\b", re.IGNORECASE)


def infer_priority_v2(text: str) -> Tuple[str, Optional[str]]:
    """(priority, reason phrase or None). Explicit words win; otherwise the legacy heuristic."""
    m = _PRIORITY_HIGH_V2.search(text or "")
    if m:
        return "High", m.group(0)
    m = _PRIORITY_LOW_V2.search(text or "")
    if m:
        return "Low", m.group(0)
    if re.search(r"\bmedium\s+priority\b", text or "", re.IGNORECASE):
        return "Medium", "medium priority"
    return _infer_priority(text or ""), None


_MIXED_STOP_V2 = {
    "ko", "se", "ne", "e", "kal", "aaj", "aaje", "kale", "parso", "tak", "sudhi", "bolo", "ye", "yeh", "woh", "wo",
    "ki", "ke", "ka", "hai", "toh", "bhi", "aur", "ane", "pan", "mane", "tame", "hum", "main", "mai", "maine",
    "mujhe", "hame", "apne", "aapne", "sab", "badha", "please", "kindly", "sir", "madam", "okay", "ok", "hello",
    "hi", "hey", "yes", "no", "haan", "nahi", "na", "aa", "pela", "pelo", "teh", "te", "tene", "unko", "usko",
}

_NAME1 = r"(?P<name>[A-Za-z][a-zA-Z]{1,24}(?:\s+(?-i:[A-Z][a-z]{1,24}))?)"
_VERB_MAP_V2 = {
    "check": "Check", "complete": "Complete", "finish": "Finish", "fix": "Fix", "test": "Test", "review": "Review",
    "deploy": "Deploy", "update": "Update", "send": "Send", "submit": "Submit", "verify": "Verify",
    "prepare": "Prepare", "share": "Share", "bhej": "Send", "bhejo": "Send", "dekh": "Review", "dekho": "Review",
    "bana": "Create", "banao": "Create", "mokal": "Send", "mokli": "Send", "moklo": "Send", "puru": "Complete",
    "pura": "Complete", "poora": "Complete", "taiyar": "Prepare", "taiyaar": "Prepare", "jama": "Submit",
    "khatam": "Finish", "likh": "Write", "likho": "Write", "call": "Call", "schedule": "Schedule",
    "setup": "Set up", "install": "Install", "merge": "Merge", "document": "Document", "plan": "Plan",
    "joi": "Review", "jo": "Review", "sudhar": "Fix", "sudharo": "Fix", "upload": "Upload", "release": "Release",
}
_AUX_TAIL_V2 = re.compile(
    r"\s+(?:kar\s+diya|kar\s+liya|kar\s+di|kar\s+li|kar\s+do|kar\s+dena|kar\s+lena|kar\s+lo|kar\s+dijiye|"
    r"karna\s+hai|karna|karo|karega|karegi|karenge|kar\s+lega|kar\s+legi|kiya|kiye|diya|di|liya|"
    r"dena|do|lena|lo|dijiye|kijiye|hai|ho\s+gaya|ho\s+gayi|"
    r"kari\s+dejo|kari\s+didhu|kari\s+lidhu|kari\s+dese|kari\s+lese|karjo|karyu|karse|kare|kar\s+jo|"
    r"dejo|lejo|didhu|lidhu|dese|lese|thai\s+gayu|ni|nu|na|che|chhe|"
    r"lega|legi|ega|egi)$", re.IGNORECASE)
_DATE_STRIP_V2 = re.compile(
    rf"(?:,?\s*\b(?:by|before|on|until|till|due|for)\s+)?\b(?:"
    rf"day\s+after\s+tomorrow|tomorrow|tmrw|today|tonight|eod|end\s+of\s+(?:the\s+)?(?:day|week|month)|eow|eom|"
    rf"next\s+week|this\s+week|in\s+\d{{1,2}}\s+days?|\d{{1,2}}\s+(?:din|divas)\s*(?:mein|me|ma|maa)?|"
    rf"(?:next|this|agle|aavta|is|aa)\s+(?:{_WD_ALT})|{_WD_ALT}|"
    rf"kal|kale|kaale|aaj|aaje|parso|parmdivase|agle\s+hafte|is\s+hafte|"
    rf"\d{{4}}-\d{{2}}-\d{{2}}|\d{{1,2}}(?:st|nd|rd|th)?\s+(?:of\s+)?(?:{_MON_ALT})|(?:{_MON_ALT})\s+\d{{1,2}}(?:st|nd|rd|th)?"
    rf")\b(?:\s+(?:tak|sudhi|sudhima|pehle|pahela|pahelan|se\s+pehle|evening|morning|night))?", re.IGNORECASE)
_PRIO_STRIP_V2 = re.compile(
    r",?\s*\b(?:(?:with\s+)?(?:high|medium|low|top|highest|lowest)\s+priority|urgent(?:ly)?|asap|immediately|"
    r"jaldi(?:\s+se)?|turant|fauran|zaroori|zaruri|jaroori|jaruri|important|please|plz|kindly|"
    r"no\s+rush|aaram\s+se|baad\s+mein|zara|jara)\b", re.IGNORECASE)


def normalize_task_title_v2(text: str) -> str:
    """Turn an owner-stripped clause (EN/Hinglish/Gujlish) into a short imperative English title."""
    s = (text or "").strip(" .,;:!?-")
    s = _DATE_STRIP_V2.sub(" ", s)
    s = _PRIO_STRIP_V2.sub(" ", s)
    s = re.sub(r"\s+", " ", s).strip(" .,;:!?-")
    s = re.sub(r"^(?:ki|ke|that|to|ye|yeh|woh|wo|aa|te|ke\s+te)\s+", "", s, flags=re.IGNORECASE)
    for _ in range(4):
        nxt = _AUX_TAIL_V2.sub("", s).strip(" .,;:!?-")
        if nxt == s:
            break
        s = nxt
    words = s.split()
    if len(words) >= 2 and words[-1].lower() in _VERB_MAP_V2 and words[0].lower() not in _VERB_MAP_V2:
        s = _VERB_MAP_V2[words[-1].lower()] + " " + " ".join(words[:-1])
    elif words and words[0].lower() in ("bhej", "bhejo", "mokal", "mokli", "moklo", "dekh", "dekho", "bana", "banao"):
        s = _VERB_MAP_V2[words[0].lower()] + (" " + " ".join(words[1:]) if len(words) > 1 else "")
    s = _clean_task_title(s) if s else ""
    s = re.sub(r"\s+", " ", s).strip(" .,;:!?-")
    return (s[0].upper() + s[1:])[:120] if s else ""


@dataclass
class OwnerHit:
    name: str
    kind: str        # delegation | assignment | commitment | completed
    phrase: str
    remainder: str
    language: str    # en | hinglish | gujlish


def _owner_rules_v2():
    N = _NAME1
    rules = [
        # ── Gujlish (before Hinglish: "ne" is dative in Gujarati, ergative in Hindi) ──
        (rf"^{N}\s+ne\s+(?:kehjo|kejo|kahejo|kehvu|kahi\s+dejo|kai\s+dejo|kaho|janavjo|kehi\s+dejo)\s+(?:ke\s+)?(?P<rest>.+)$", "delegation", "gujlish"),
        (rf"^{N}\s+ne\s+(?P<rest>.+?)\s+(?:aapo|aapjo|aapi\s+dejo|sopo|sompo|sompi\s+dejo|soppo)$", "assignment", "gujlish"),
        (rf"^{N}\s+e\s+(?P<rest>.+?\s+(?:karyu|kari\s+didhu|kari\s+lidhu|moklyu|mokli\s+didhu|thai\s+gayu|puru\s+karyu))$", "completed", "gujlish"),
        (rf"^{N}\s+(?P<rest>.+?\s+(?:karse|kari\s+dese|kari\s+lese|mokalse|joi\s+lese|sambhalse))$", "commitment", "gujlish"),
        (rf"^{N}\s+(?P<rest>.+?\s+(?:karjo|kari\s+dejo|mokli\s+dejo|moklo|mokaljo|joi\s+lejo|dejo|kar\s+jo))$", "delegation", "gujlish"),
        # ── Hinglish ──
        (rf"^{N}\s+(?:ko|se)\s+(?:bolo|bol\s+do|bolna|kaho|keh\s+do|kehna|batao|bata\s+do)\s+(?:ki\s+)?(?P<rest>.+)$", "delegation", "hinglish"),
        (rf"^{N}\s+ko\s+(?P<rest>.+?)\s+(?:de\s+do|dedo|dena|assign\s+karo|assign\s+kar\s+do|saunp\s+do|sonp\s+do)$", "assignment", "hinglish"),
        (rf"^{N}\s+ne\s+(?P<rest>.+?\s+(?:kar\s+diya|kar\s+liya|kar\s+di|kar\s+li|kiya|kiye|ho\s+gaya|ho\s+gayi|bhej\s+diya|bhej\s+di|khatam\s+kiya))$", "completed", "hinglish"),
        (rf"^{N}\s+(?P<rest>.+?\s+(?:karega|karegi|karenge|kar\s+lega|kar\s+legi|dekh\s+lega|dekh\s+legi|bhejega|bhejegi|sambhalega|sambhalegi))$", "commitment", "hinglish"),
        (rf"^{N}\s+(?P<rest>.+?\s+(?:kar\s+dena|kar\s+do|karo|kar\s+lena|kar\s+lo|bhej\s+dena|bhej\s+do|dekh\s+lena|dekh\s+lo|karna|dena|lena|dijiye|kijiye|karna\s+hai))$", "delegation", "hinglish"),
        # ── English ──
        (rf"^(?:please\s+)?(?:tell|ask|remind|instruct|have|get|request)\s+{N}\s+(?:to|about|for)\s+(?P<rest>.+)$", "delegation", "en"),
        (rf"^(?:please\s+)?(?:assign|give|hand)\s+(?:this|that|it)?\s*(?P<rest>.*?)\s*\bto\s+{N}(?P<tail>\b.*)$", "assignment", "en"),
        (rf"^(?P<rest>.+?),?\s+(?:assign(?:ed)?|give\s+(?:it|this)|hand\s+(?:it|this))\s+(?:it\s+|this\s+)?to\s+{N}(?P<tail>\b.*)$", "assignment", "en"),
        (rf"^(?:action\s+item|owner|assignee|ai)\s*(?:for|:|-)\s*{N}\s*[:,-]?\s*(?P<rest>.+)$", "assignment", "en"),
        (rf"^{N}\s+(?:has\s+|have\s+)?(?:completed|finished|fixed|deployed|shipped|wrapped\s+up|closed|resolved)\s+(?P<rest>.+)$", "completed", "en"),
        (rf"^{N},?\s+(?:please|can\s+you|could\s+you|kindly|would\s+you)\s+(?P<rest>.+)$", "delegation", "en"),
        (rf"^{N}\s+(?:will|'ll|shall|is\s+going\s+to|is\s+gonna|to|is\s+to)\s+(?P<rest>.+)$", "commitment", "en"),
        (rf"^{N}\s+(?:needs?\s+to|has\s+to|have\s+to|should|must|can)\s+(?P<rest>.+)$", "delegation", "en"),
    ]
    return [(re.compile(rx, re.IGNORECASE), kind, lang) for rx, kind, lang in rules]


_OWNER_RULES_V2 = _owner_rules_v2()


def _valid_owner_name(name: str) -> bool:
    toks = [t for t in (name or "").split() if t]
    if not toks or any(t.lower() in _MIXED_STOP_V2 for t in toks):
        return False
    return _looks_like_person_name(name)


def extract_owner(clause: str) -> Optional[OwnerHit]:
    """Detect who owns an action in one clause (EN + Hinglish + Gujlish). None when no named owner."""
    s = _strip_wake_words(clause or "")
    s = re.sub(r"^(?:and|then|also|so|aur|ane|pan)\s+", "", s, flags=re.IGNORECASE).strip(" ,.;:!?")
    # priority words ("… dena urgent", ", high priority") must not hide the verb ending
    s = re.sub(r"\s+", " ", _PRIO_STRIP_V2.sub(" ", s)).strip(" ,.;:!?")
    if not s:
        return None
    for rx, kind, lang in _OWNER_RULES_V2:
        m = rx.match(s)
        if not m:
            continue
        name = m.group("name").strip()
        if not _valid_owner_name(name):
            # a 2-token match may have swallowed a capitalised object word — retry on the first token only
            first = name.split()[0]
            if " " in name and _valid_owner_name(first):
                name = first
            else:
                continue
        rest = (m.group("rest") or "").strip()
        tail = (m.groupdict().get("tail") or "").strip()
        remainder = (rest + " " + tail).strip(" ,.;:")
        if not remainder:
            continue
        phrase = m.group(0)
        if tail:
            phrase = phrase[: len(phrase) - len(m.group("tail"))]
        if rest:
            phrase = phrase.replace(m.group("rest"), "\u2026", 1)
        return OwnerHit(name=name.title(), kind=kind, phrase=re.sub(r"\s+", " ", phrase).strip(" ,"),
                        remainder=remainder, language=lang)
    return None


@dataclass
class ActionCandidate:
    title: str
    owner_name: Optional[str]          # spoken owner (None → the speaker)
    owner_kind: str                    # self | delegation | assignment | commitment | completed
    status: str                        # Pending | In Progress | Completed
    priority: str
    priority_phrase: Optional[str]
    due: Optional[_date]
    due_phrase: Optional[str]
    project: str
    complexity: str
    estimated_minutes: float
    source_text: str
    explicit_command: bool
    language: str
    signals: List[str] = field(default_factory=list)


DECISION_RX_V2 = re.compile(
    r"\b(?:we\s+(?:have\s+)?decided|decided\s+to|decision\s+(?:is|was)|we\s+agreed|agreed\s+(?:to|that|on)|"
    r"let'?s\s+go\s+with|we(?:'ll|\s+will)\s+go\s+with|final(?:ised|ized)?\s+(?:decision|call)|approved|"
    r"sign(?:ed)?\s+off|tay\s+hua|tay\s+kiya|final\s+kiya|faisla|nakki\s+(?:karyu|thayu|che)|manzoor)\b",
    re.IGNORECASE)
RISK_RX_V2 = re.compile(
    r"\b(?:risk|risky|might\s+(?:slip|delay|miss|break|fail)|may\s+(?:slip|delay|miss|break|fail)|could\s+(?:slip|delay|break|fail)|"
    r"concern(?:ed)?|worried|at\s+risk|deadline\s+(?:is\s+)?tight|tight\s+deadline|single\s+point\s+of\s+failure|"
    r"delay\s+ho\s+sakta|delay\s+thai\s+shake|khatra|dar\s+hai|chinta)\b", re.IGNORECASE)
BLOCKER_RX_V2 = re.compile(
    r"\b(?:blocked|blocker|blocking|stuck|waiting\s+(?:for|on)|cannot\s+proceed|can'?t\s+proceed|dependency\s+on|"
    r"atka\s+hua|atki\s+hui|atak\s+gaya|ruka\s+hua|rukavat|atki\s+gayu|atkyu)\b", re.IGNORECASE)


_CMD_SPLIT_V2 = re.compile(
    r"(?<=[.!?])\s+|;\s*|\s+\b(?:and|aur|ane|pan)\s+(?=(?:add|create|assign|give|tell|ask|remind|please|"
    r"[A-Z][a-z]+\s+(?:will|should|must|needs?|has|ko|ne|e|se|to)\b))")


def extract_action_items(text: str, speaker_name: Optional[str] = None, ref_date: Any = None) -> List[ActionCandidate]:
    """
    Explainable action-item extraction for meeting review. Every candidate carries the signals that
    produced it (owner phrase, due phrase, priority phrase, command form) so the review panel can show
    *why* it was proposed. Rule-based, deterministic, offline.
    """
    out: List[ActionCandidate] = []
    seen: set = set()
    raw = (text or "").strip()
    if not raw:
        return out
    for piece in _CMD_SPLIT_V2.split(raw):
        clause = (piece or "").strip(" ,.;:")
        if len(clause) < 4 or _is_non_task_chatter(clause):
            continue
        due = resolve_due_date(clause, ref_date)
        prio, prio_phrase = infer_priority_v2(clause)
        owner = extract_owner(clause)
        cands: List[ActionCandidate] = []
        if owner and is_genuine_task(owner.remainder):
            title = normalize_task_title_v2(owner.remainder)
            if title and len(title) >= 3:
                comp, mins = _infer_complexity_and_minutes(title)
                sig = [f"owner phrase “{owner.phrase}” ({owner.language})"]
                cands.append(ActionCandidate(
                    title=title, owner_name=owner.name, owner_kind=owner.kind,
                    status="Completed" if owner.kind == "completed" else "Pending",
                    priority=prio, priority_phrase=prio_phrase, due=due.due if due else None,
                    due_phrase=due.phrase if due else None, project=_infer_project(title), complexity=comp,
                    estimated_minutes=mins, source_text=clause, explicit_command=owner.kind in ("delegation", "assignment"),
                    language=owner.language, signals=sig))
        elif DECISION_RX_V2.search(clause) or RISK_RX_V2.search(clause):
            continue  # decisions / risks belong in the minutes, not in the task list
        else:
            res = summarize_work_update(clause, speaker_name=speaker_name)
            for it in res.tasks:
                if not it.title or len(it.title) < 3:
                    continue
                is_cmd = it.title in res.voice_commands_detected
                kind = "delegation" if it.assignee_name else ("self" if is_cmd else "self")
                d_hit = due
                if d_hit is None and it.deadline_days:
                    base = _ref_date(ref_date)
                    d_hit = DueDateHit(base + timedelta(days=int(it.deadline_days)), f"in {it.deadline_days} day(s)",
                                       int(it.deadline_days))
                p2, p2_phrase = infer_priority_v2(clause)
                sig = ["spoken command" if is_cmd else f"{it.status.lower()} work statement"]
                cands.append(ActionCandidate(
                    title=normalize_task_title_v2(it.title) or it.title, owner_name=it.assignee_name,
                    owner_kind=kind, status=it.status, priority=it.priority if not p2_phrase else p2,
                    priority_phrase=p2_phrase, due=d_hit.due if d_hit else None,
                    due_phrase=d_hit.phrase if d_hit else None, project=it.project, complexity=it.complexity,
                    estimated_minutes=it.estimated_minutes, source_text=clause, explicit_command=is_cmd,
                    language="en", signals=sig))
        for c in cands:
            key = (c.title.lower(), (c.owner_name or "").lower(), c.status)
            if key in seen:
                continue
            seen.add(key)
            out.append(c)
    return out


# ── Fuzzy duplicate detection (no rapidfuzz) ──────────────────────────────────
_DUP_STOP_V2 = {"the", "a", "an", "to", "for", "of", "on", "in", "and", "with", "please", "task", "this", "that",
                "it", "by", "at", "from", "our", "my", "is", "be"}


def levenshtein_distance(a: str, b: str) -> int:
    """Classic two-row dynamic-programming edit distance."""
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    if len(a) < len(b):
        a, b = b, a
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def levenshtein_ratio(a: str, b: str) -> float:
    a, b = (a or "").lower().strip(), (b or "").lower().strip()
    if not a and not b:
        return 1.0
    return 1.0 - levenshtein_distance(a, b) / float(max(len(a), len(b)))


def _dup_tokens(s: str) -> List[str]:
    return [t for t in re.findall(r"[a-z0-9]+", (s or "").lower()) if t not in _DUP_STOP_V2]


def token_set_ratio(a: str, b: str) -> float:
    """rapidfuzz-style token-set ratio in [0, 1] built on levenshtein_ratio."""
    ta, tb = set(_dup_tokens(a)), set(_dup_tokens(b))
    if not ta or not tb:
        return 0.0
    inter = " ".join(sorted(ta & tb))
    da = " ".join(sorted(ta - tb))
    db = " ".join(sorted(tb - ta))
    t1 = (inter + " " + da).strip()
    t2 = (inter + " " + db).strip()
    scores = [levenshtein_ratio(t1, t2)]
    if inter:
        scores += [levenshtein_ratio(inter, t1), levenshtein_ratio(inter, t2)]
    return max(scores)


def task_title_similarity(a: str, b: str) -> float:
    """Blend: full-string edit ratio, or token-set ratio when enough meaningful words overlap."""
    ta, tb = set(_dup_tokens(a)), set(_dup_tokens(b))
    plain = levenshtein_ratio(" ".join(_dup_tokens(a)), " ".join(_dup_tokens(b)))
    if not ta or not tb:
        return plain
    overlap = len(ta & tb)
    need = max(2, int(round(0.6 * min(len(ta), len(tb)))))
    if min(len(ta), len(tb)) == 1:
        need = 1
    ts = token_set_ratio(a, b) if overlap >= need else 0.0
    return round(max(plain, ts), 4)


def find_possible_duplicates(title: str, tasks: list, threshold: float = 0.82, limit: int = 3) -> List[Tuple[Any, float]]:
    """Return [(task, score)] of open tasks whose titles look like `title` (best first)."""
    scored = []
    for t in tasks or []:
        if (getattr(t, "status", "") or "") == "Completed":
            continue
        sc = task_title_similarity(title, getattr(t, "title", "") or "")
        if sc >= threshold:
            scored.append((t, sc))
    scored.sort(key=lambda x: -x[1])
    return scored[:limit]
