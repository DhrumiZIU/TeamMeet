"""v2 careful listening: audio conditioning, hallucination filtering, confidence."""
from types import SimpleNamespace

import numpy as np

from app.services.whisper_service import _collect, _confidence, condition_audio_for_asr


def _tone(sec=2.0, amp=0.01, sr=16000):
    """Speech-like: 200 ms voiced bursts separated by pauses (non-stationary, high SNR)."""
    t = np.arange(int(sr * sec)) / sr
    gate = ((t * 1000) % 400 < 200).astype(np.float32)
    return (amp * gate * np.sin(2 * np.pi * 220 * t)).astype(np.float32)


def test_quiet_speech_is_lifted_padded_and_never_clips():
    x = _tone(amp=0.005) + 0.3          # very quiet + DC offset
    y = condition_audio_for_asr(x)
    assert len(y) > len(x)                                  # edge padding protects first/last words
    core = y[int(16000 * 0.35): -int(16000 * 0.35)]
    assert abs(float(np.mean(core))) < 0.01                 # DC removed
    assert np.sqrt(np.mean(core ** 2)) > 8 * np.sqrt(np.mean((x - 0.3) ** 2))   # quiet speaker lifted (>+18 dB)
    assert np.max(np.abs(y)) <= 1.0                         # soft limiter, no hard clipping


def test_hallucinations_and_loops_are_dropped():
    S = lambda t, lp=-0.3, ns=0.0: SimpleNamespace(text=t, avg_logprob=lp, no_speech_prob=ns)
    text, lp, dropped = _collect([S("I finished the login page."), S("I finished the login page."),
                                  S("Thank you for watching!"), S("um", lp=-1.5, ns=0.9),
                                  S("Music team shipped the release.")])
    assert text == "I finished the login page. Music team shipped the release."
    assert dropped == 3 and lp > -1.0


def test_confidence_is_bounded():
    assert _confidence(0.0) == 1.0 and 0.0 < _confidence(-0.7) < 1.0 and _confidence(-50) == 0.0


def test_live_fast_mode_uses_single_greedy_pass(monkeypatch):
    from app.services import whisper_service as ws

    calls = []

    class FakeModel:
        def transcribe(self, audio, **kwargs):
            calls.append(kwargs)
            seg = SimpleNamespace(text="I finished the API task.", avg_logprob=-0.25, no_speech_prob=0.05)
            info = SimpleNamespace(language=kwargs.get("language") or "en", language_probability=0.98)
            return [seg], info

    monkeypatch.setattr(ws, "get_whisper_model_for", lambda _=None: (FakeModel(), "base"))
    pcm = _tone(sec=1.2, amp=0.01)

    res_en = ws.transcribe_to_english(pcm, 16000, language_hint="en", live_fast=True)
    assert "finished the api task" in res_en.english_text.lower()
    assert len(calls) == 1
    assert calls[0]["beam_size"] == 1 and calls[0]["best_of"] == 1 and calls[0]["task"] == "transcribe"
    assert res_en.second_listen is False

    calls.clear()
    res_hi = ws.transcribe_to_english(pcm, 16000, language_hint="hi", live_fast=True)
    assert len(calls) == 1
    assert calls[0]["task"] == "translate" and calls[0]["language"] == "hi"
    assert res_hi.detected_language == "hi"


def test_translate_only_runs_on_models_that_can_translate():
    """large-v3-turbo (and the distil models) were distilled on TRANSCRIPTION only: they silently
    ignore task="translate" and return the source language. Verified live — Hindi speech came back
    as Devanagari on turbo where base/small both returned English. Since the whole app downstream
    assumes English, the translate pass must never be routed to such a model."""
    from app.services import whisper_service as ws

    assert not ws.can_translate("large-v3-turbo")
    assert not ws.can_translate("turbo")
    assert not ws.can_translate("distil-large-v3")
    for m in ("tiny", "base", "small", "medium", "large-v3"):
        assert ws.can_translate(m), m

    # A transcription-only model is swapped for a translate-capable one...
    picked = ws.translate_capable("large-v3-turbo")
    assert ws.can_translate(picked), picked
    assert picked not in ws.ASR_ENGLISH_ONLY, picked
    # ...and a capable model is left alone.
    assert ws.translate_capable("small") == "small"

    # Hindi/Gujarati must never be handed an English-only model either.
    assert ws.multilingual_safe("distil-large-v3") not in ws.ASR_ENGLISH_ONLY
    assert ws.multilingual_safe("small") == "small"


def test_hotwords_never_repeat_a_word_and_skip_generic_names():
    """A repetitive hotword prompt makes Whisper repeat itself — so it must not be repetitive.

    The effective vocabulary carries a person's full name AND each part of it, because people are
    addressed by first name in a stand-up. Joining that list naively produced
    "Arjun Mehta Arjun Mehta Dhrumi Khatri Dhrumi Khatri Daniel Speaker Daniel Speaker ..." and
    Whisper copied the pattern: on a 36 s two-speaker meeting the last turn came back as
    "Noted. Noted" and the decoder then hallucinated three more segments, one of them timestamped
    past the end of a 35.9 s file.
    """
    from app.services.whisper_service import build_hotwords

    vocab = ["Arjun Mehta", "Arjun", "Mehta", "Dhrumi Khatri", "Dhrumi", "Khatri",
             "Daniel Speaker", "Daniel", "Speaker", "Samantha Host", "Samantha", "Host",
             "System Administrator", "System", "Administrator", "Team Lead", "Team", "Lead",
             "Backend", "DevOps", "TaskMeet"]
    hot = build_hotwords(vocab)
    assert hot
    words = [w.lower().strip(",") for w in hot.split() if w.strip(",")]
    assert len(words) == len(set(words)), f"hotwords repeat a word: {hot}"
    # Full names survive; their parts are already covered by them, so they are not repeated.
    assert "Arjun Mehta" in hot and "Dhrumi Khatri" in hot
    # Ordinary English words that only arrived as a surname are not boosted on their own
    # (the multi-word names they came from — "Daniel Speaker", "Team Lead" — are still listed).
    terms = [t.strip() for t in hot.split(",")]
    for generic in ("Speaker", "Host", "Team", "Lead", "System", "Administrator"):
        assert generic not in terms, f"{generic} boosted as a name of its own: {terms}"
    assert "Daniel Speaker" in terms and "Team Lead" in terms
    assert len(hot) <= 240


def test_meeting_transcript_drops_hallucinated_and_looped_segments():
    """Validation on the decoder's output: no text past the audio, no line twice."""
    import numpy as np

    from app.services import whisper_service as ws

    class _Seg:
        def __init__(self, start, end, text, nsp=0.0, lp=-0.2):
            self.start, self.end, self.text = start, end, text
            self.no_speech_prob, self.avg_logprob = nsp, lp

    class _Info:
        language, language_probability = "en", 0.99

    fake = [
        _Seg(0.0, 5.0, "Good evening team."),
        _Seg(5.0, 9.0, "Noted."),
        _Seg(9.0, 10.0, "Noted"),                     # the same line again = a repetition loop
        _Seg(10.0, 12.0, "Please prepare the release notes."),
        _Seg(12.0, 40.0, "and the rest of the list of the"),  # runs past the end of the audio
        _Seg(36.0, 60.0, "The first time we find out on the list"),  # starts past the end entirely
    ]
    audio = np.zeros(int(16000 * 12.0), dtype="float32")  # 12 s of audio

    orig = ws._run_meeting_transcribe
    ws._run_meeting_transcribe = lambda model, a, common: (iter(fake), _Info())
    orig_get = ws.get_whisper_model_for
    ws.get_whisper_model_for = lambda wanted=None: (object(), "base")
    try:
        tr = ws.transcribe_meeting_timed(audio, sr=16000, language_hint="en")
    finally:
        ws._run_meeting_transcribe = orig
        ws.get_whisper_model_for = orig_get

    texts = [s.text for s in tr.segments]
    assert texts.count("Noted.") + texts.count("Noted") == 1, texts
    assert not any("first time we find out" in t for t in texts), texts
    assert tr.dropped_segments >= 2
    assert all(s.end <= 12.0 + 1e-6 for s in tr.segments), [(s.start, s.end) for s in tr.segments]
