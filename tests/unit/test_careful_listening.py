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
