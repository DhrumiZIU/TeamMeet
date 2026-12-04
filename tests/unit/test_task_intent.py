"""Only GENUINE tasks are assigned — never greetings, thanks, farewells, small talk or laughter (EN / HI / GU)."""
import pytest

from app.services.task_intent import has_task_signal, is_genuine_task, is_social_or_noise, professionalize
from app.services.work_summarizer import extract_action_items, summarize_work_update

SOCIAL = [
    "Hiii everyone!", "Hello team", "Good morning all", "Hey guys", "Thank you so much", "Thanks everyone", "thx",
    "Thankyou very much team", "Many thanks all", "Much appreciated!", "Welcome aboard everyone",
    "Bye", "Bye bye, see you tomorrow", "Catch you tomorrow", "Talk to you soon", "Have a wonderful weekend",
    "Take care", "Have a nice weekend", "hahaha", "ha ha ha", "hehe", "lol", "lmao", "[laughter]", "(giggles)",
    "(laughs)", "Great job everyone", "Well done team", "Congratulations", "Okay", "Alright", "Sure", "Got it",
    "Can you hear me?", "Is my mic working", "No updates from me", "That's all from me", "Nothing else",
    "Namaste sabko", "Shukriya", "Bahut dhanyavaad", "Theek hai", "Accha", "Haan ji", "Alvida", "Phir milenge", "Kal milte hai", "Kaise ho",
    "Bahut badhiya", "Kem cho", "Tame kem cho", "Majama", "Aavjo", "Kale malishu", "Aabhar", "Khub aabhar", "Saru che", "Jai shree krishna",
    "नमस्ते", "बहुत धन्यवाद", "शुक्रिया", "अलविदा", "कल मिलते हैं", "ठीक है", "हाहा",
    "નમસ્તે", "ખૂબ આભાર", "આવજો", "કાલે મળીશું", "કેમ છો", "હાહા",
]
TASKS = [
    "Please fix the login bug by Friday", "I will deploy the release tomorrow", "Can you send the client invoice?",
    "We need to update the API docs", "The payment API is blocked", "Make sure backups run tonight",
    "Look into the Redis timeout today", "Follow up with the vendor ASAP",
    "login bug fix karna hai", "Report kal tak bhej dena", "Dashboard design review karna", "Client ko call lagani hai",
    "invoice mokli dejo", "test cases karvanu che", "API check karvano che",
    "लॉगिन बग ठीक करना है", "क्लाइंट को रिपोर्ट भेजनी है",
    "રિપોર્ટ મોકલવાનો છે", "આજે બિલ્ડ ડિપ્લોય કરવાનું છે",
]


@pytest.mark.parametrize("text", SOCIAL)
def test_social_phrases_are_never_tasks(text):
    assert is_social_or_noise(text)
    assert not is_genuine_task(text)


@pytest.mark.parametrize("text", TASKS)
def test_real_tasks_are_detected(text):
    assert has_task_signal(text) and is_genuine_task(text)


def test_noisy_standup_produces_only_genuine_tasks():
    transcript = ("Hiii everyone, good morning! Haha. Thank you all for joining. "
                  "Today I completed the login page. Please fix the payment bug by Friday. "
                  "Nice weather today, lol. Thanks guys, bye!")
    res = summarize_work_update(transcript, speaker_name="Priya")
    titles = [t.title.lower() for t in res.tasks]
    assert any("payment bug" in t for t in titles)
    assert any("login page" in t for t in titles)
    for junk in ("hi", "good morning", "haha", "thank", "bye", "weather", "lol", "joining"):
        assert not any(junk in t for t in titles), (junk, titles)


def test_pure_chatter_meeting_creates_no_tasks():
    for transcript in ("Hello everyone! Good morning. Hahaha. Thank you, bye!",
                       "Namaste sabko. Kaise ho? Theek hai. Shukriya, phir milenge.",
                       "Kem cho badha? Majama. Aabhar, aavjo!"):
        assert summarize_work_update(transcript).tasks == []
        assert extract_action_items(transcript) == []


def test_meeting_extraction_ignores_greetings_and_keeps_tasks():
    text = "Hi team! Thanks. Amit will prepare the client proposal by Monday. Hahaha good one. Bye everyone."
    items = extract_action_items(text)
    assert items and all("thank" not in i.title.lower() and "bye" not in i.title.lower() for i in items)
    assert any("proposal" in i.title.lower() for i in items)


@pytest.mark.parametrize("raw,expected", [
    ("Can you send the client invoice?", "Send the client invoice"),
    ("Hi team, umm basically we gonna fix the API asap yaar", "Fix the API as soon as possible"),
    ("login bug fix karna hai", "Fix login bug"),
    ("invoice mokli dejo", "Send invoice"),
    ("test cases karvanu che", "Complete test cases"),
    ("This damn build is broken, fix it", "This build is broken, fix it"),
    ("kal tak login bug fix karna hai", "Fix login bug by tomorrow"),
])
def test_professional_wording(raw, expected):
    assert professionalize(raw, imperative=True) == expected


def test_multilingual_greetings_vs_sensitive_task_assignment():
    chatter = summarize_work_update(
        "Hiii team! Thankyouuu so much, hahahehe! Catch you tomorrow, byee!",
        speaker_name="Harsh",
    )
    assert chatter.tasks == []

    compound = summarize_work_update(
        "Namaste team, yaar kal tak login bug fix karna hai, thanks haha, alvida.",
        speaker_name="Harsh",
    )
    assert any(t.title == "Fix login bug" and t.deadline_days == 1 for t in compound.tasks)

    guj = summarize_work_update(
        "Kem cho! ભાઈ આજે રિપોર્ટ મોકલવાનો છે. હાહા આભાર આવજો.",
        speaker_name="Harsh",
    )
    assert len(guj.tasks) == 1
    assert "Kem" not in guj.tasks[0].title and "આભાર" not in guj.tasks[0].title
    assert "send" in guj.tasks[0].title.lower() and "report" in guj.tasks[0].title.lower()

    indirect = summarize_work_update(
        "Hii everyone lol! Follow up with the vendor ASAP and look into the Redis timeout. Thank you, bye!",
        speaker_name="Priya",
    )
    titles = [t.title.lower() for t in indirect.tasks]
    assert len(titles) == 2
    assert any("vendor" in x for x in titles)
    assert any("redis timeout" in x for x in titles)


def test_chatter_with_tomorrow_and_bilingual_delegation_and_windows_helpers(monkeypatch):
    # Social chatter mentioning "tomorrow" / "thank you" / laughter must NEVER become a task
    social_cases = [
        "Thanks for joining today's meeting, see you tomorrow everyone haha!",
        "Tell Rahul thank you very much and bye for now.",
        "Priya will see you tomorrow, have a good evening haha lol!",
        "धन्यवाद सभी को, कल मिलते हैं, अलविदा हाहा!",
        "ખૂબ ખૂબ આભાર મિત્રો, મળીએ કાલે, આવજો બધા!",
    ]
    for txt in social_cases:
        res = summarize_work_update(txt, speaker_name="Harsh")
        assert res.tasks == [], f"Social speech leaked into tasks: {txt} -> {res.tasks}"
        assert extract_action_items(txt) == [], f"Action item leaked for social: {txt}"

    # Native Hindi + Hinglish/Gujlish sensitive assignment -> professional English
    hi_native = summarize_work_update("नमस्ते, कल तक लॉगिन बग ठीक करना है, शुक्रिया हाहा!", speaker_name="Harsh")
    assert len(hi_native.tasks) == 1
    assert "fix" in hi_native.tasks[0].title.lower() and "login bug" in hi_native.tasks[0].title.lower()

    deleg = summarize_work_update(
        "Rahul ko login bug fix karna hai aur Priya kale client invoice mokli dejo.",
        speaker_name="Manager",
    )
    by_who = {t.assignee_name: t.title.lower() for t in deleg.tasks}
    assert "Rahul" in by_who and "login bug" in by_who["Rahul"]
    assert "Priya" in by_who and "invoice" in by_who["Priya"]

    # Windows copy strategy & RFC-8089 SQLite URI safety
    from app.core.embedding import model_loader as _ml
    kw = _ml._speechbrain_from_hparams_kwargs("speechbrain/spkrec-ecapa-voxceleb", "data/models/speechbrain/ecapa", os_name="nt")
    assert "local_strategy" in kw and str(kw["local_strategy"]).lower().endswith("copy")
    from scripts.backup import _sqlite_ro_uri
    assert _sqlite_ro_uri("data/voicemanager.db").startswith("file:///") and _sqlite_ro_uri("data/voicemanager.db").endswith("?mode=ro")


def test_signpost_fragments_and_reported_work_are_extracted_correctly():
    """Meeting speech is signposted and conjoined — neither may corrupt the Task list.

    These are the exact defects a two-speaker stand-up through /live/diarize-meeting produced:
    "One blocker." became a High-priority task of its own (because `_infer_priority` keys on the
    word "blocker"), and "Today I completed the payment gateway integration and fixed the login
    API timeout bug" collapsed into one task titled "The payment gateway integration and fixed
    the login API timeout bug".
    """
    from app.services.work_summarizer import is_announcement_fragment

    # 1. Signposts name a CATEGORY of work, never a piece of work.
    for frag in ("One blocker", "one blocker.", "Two issues", "Quick update", "A couple of things",
                 "One more thing", "Some updates", "Next point", "My update", "One question",
                 "And one blocker", "Three items here", "A few blockers", "One update from my side"):
        assert is_announcement_fragment(frag), f"signpost not detected: {frag!r}"
    # ...and real work that merely mentions those nouns must still be a task.
    for real in ("Fix the login blocker", "Two issues remain in the payment flow",
                 "One blocker is the missing OAuth secret", "Prepare the release notes",
                 "The QA regression suite is still pending"):
        assert not is_announcement_fragment(real), f"real task rejected as signpost: {real!r}"

    blocker_turn = summarize_work_update(
        "One blocker. The vendor has not shared the OAuth client secret so onboarding is on hold.",
        speaker_name="Arjun Mehta",
    )
    titles = [t.title for t in blocker_turn.tasks]
    assert not any(is_announcement_fragment(t) for t in titles), f"signpost became a task: {titles}"
    assert len(titles) == 1 and "OAuth client secret" in titles[0]
    # "on hold" is blocker phrasing, so the one real item is both a blocker and High priority.
    assert blocker_turn.tasks[0].priority == "High"
    assert blocker_turn.blockers and "OAuth" in blocker_turn.blockers[0]

    # 2. Conjoined reported work splits into one task per deliverable, each marked Completed.
    done = summarize_work_update(
        "Good evening, team. Today I completed the payment gateway integration and fixed the login API timeout bug.",
        speaker_name="Arjun Mehta",
    )
    assert len(done.tasks) == 2, [t.title for t in done.tasks]
    assert all(t.status == "Completed" for t in done.tasks), [(t.title, t.status) for t in done.tasks]
    joined = " | ".join(t.title.lower() for t in done.tasks)
    assert "payment gateway integration" in joined and "login api timeout bug" in joined
    assert "integration and fixed" not in joined, f"clause never split: {joined}"

    # 3. "reviewed" is finished work, not pending work, and speaker framing is not task text.
    reviewed = summarize_work_update(
        "Thanks Daniel. On my side I reviewed the manager dashboard pull request and updated the analytics queries.",
        speaker_name="Dhrumi Khatri",
    )
    assert reviewed.tasks and all(t.status == "Completed" for t in reviewed.tasks), \
        [(t.title, t.status) for t in reviewed.tasks]
    assert not any(t.title.lower().startswith(("on my side", "i reviewed")) for t in reviewed.tasks), \
        [t.title for t in reviewed.tasks]


def test_delegation_is_recognised_in_both_word_orders():
    """"<Name> please <do X>" and "assign <X> to <Name>" both name an owner other than the speaker."""
    please = summarize_work_update(
        "Noted. Dhrumi please prepare the release notes before Friday's sprint review.",
        speaker_name="Arjun Mehta",
    )
    assert len(please.tasks) == 1
    assert please.tasks[0].assignee_name == "Dhrumi"
    assert "release notes" in please.tasks[0].title.lower()
    assert not please.tasks[0].title.lower().startswith("dhrumi"), please.tasks[0].title

    reverse = summarize_work_update(
        "I will deploy the analytics reports tomorrow morning and assign the Kubernetes auto-scaling task to Dhrumi.",
        speaker_name="Arjun Mehta",
    )
    by_owner = {t.assignee_name: t.title.lower() for t in reverse.tasks}
    assert "Dhrumi" in by_owner and "kubernetes" in by_owner["Dhrumi"], [
        (t.assignee_name, t.title) for t in reverse.tasks
    ]
    # The speaker's own plan stays with the speaker.
    assert any(t.assignee_name is None and "analytics reports" in t.title.lower() for t in reverse.tasks), [
        (t.assignee_name, t.title) for t in reverse.tasks
    ]
