"""
app/core/live/voting.py
Sliding-window voter with a STICKY LOCK (hysteresis) to stabilize live speaker predictions.

The problem this solves
───────────────────────
The live stream re-decides the speaker every ~0.25 s on a ~2.8 s window. Those windows overlap
heavily, so one noisy frame that happens to score above the instant-lock bar used to wipe the vote
history and hand the turn to somebody else — the identity visibly flipped back and forth mid
sentence. The old `instant_conf_threshold` path did exactly that: `self.history.clear()` on any
high-confidence frame for a different speaker.

The model here
──────────────
1. ACQUIRE fast. With nobody locked, a single clearly-confident frame locks immediately
   (`instant_conf_threshold`), otherwise the usual majority-plurality rule locks. Locking on is
   meant to feel instant.
2. HOLD. Once locked, that speaker is returned for every window until something beats them.
   Isolated Unknown / low-confidence frames do not break the lock — they only count toward
   `unknown_release_windows`.
3. SWITCH deliberately. A different enrolled speaker must win `switch_confirm_windows`
   CONSECUTIVE windows, and lead the locked speaker's rolling confidence by `switch_margin_pct`,
   before the lock moves. A genuine hand-off (new person starts talking) therefore takes ~2
   windows instead of flipping on 1 noisy frame; the caller can also pass `handoff=True` to make
   one window enough, or call `reset()` on real silence.
4. NEVER hold over a stranger. Holding through Unknown frames is only safe while the Unknown is a
   quality dip — a short or noisy window. When the caller can see it is solid evidence of a voice
   that matches nobody (`unknown_is_reliable=True`: enough clean speech, raw score well under the
   threshold), the lock is dropped in that same window. Otherwise an un-enrolled speaker would be
   captioned, and their tasks assigned, under the previous person's name.
"""
from collections import Counter, deque
from dataclasses import dataclass
from typing import Deque, Optional

from app.config.settings import get_config

_UNKNOWN = "UNKNOWN"


@dataclass
class VoteOutcome:
    speaker_id: Optional[str]
    speaker_name: str
    decision: str
    confidence_pct: float
    votes: int
    window_count: int
    # v3 additive: what the sticky lock is doing, for the HUD / debugging.
    locked: bool = False
    challenger_name: str = ""
    challenger_streak: int = 0


class SlidingWindowVoter:
    def __init__(
        self,
        history_size: Optional[int] = None,
        min_votes: Optional[int] = None,
        instant_conf_threshold: Optional[float] = None,
        switch_confirm_windows: Optional[int] = None,
        switch_margin_pct: Optional[float] = None,
        unknown_release_windows: Optional[int] = None,
    ):
        cfg = get_config().get("live", {})
        h = int(cfg.get("voting_history_size", 5) if history_size is None else history_size)
        mv = int(cfg.get("voting_min_votes", 2) if min_votes is None else min_votes)
        self.history: Deque[dict] = deque(maxlen=max(1, h))
        self.min_votes = max(1, mv)
        self.instant_conf_threshold = instant_conf_threshold
        self.switch_confirm_windows = max(
            1,
            int(cfg.get("switch_confirm_windows", 2) if switch_confirm_windows is None else switch_confirm_windows),
        )
        self.switch_margin_pct = float(
            cfg.get("switch_margin_pct", 6.0) if switch_margin_pct is None else switch_margin_pct
        )
        self.unknown_release_windows = max(
            1,
            int(cfg.get("unknown_release_windows", 4) if unknown_release_windows is None else unknown_release_windows),
        )
        self._clear_lock()

    # ── lock state ────────────────────────────────────────────────────────────
    def _clear_lock(self) -> None:
        self.locked_key: Optional[str] = None
        self.locked_id: Optional[str] = None
        self.locked_name: str = ""
        self.locked_conf: float = 0.0
        self._challenger_key: Optional[str] = None
        self._challenger_id: Optional[str] = None
        self._challenger_name: str = ""
        self._challenger_conf: float = 0.0
        self._challenger_streak: int = 0
        self._unknown_streak: int = 0

    def reset(self) -> None:
        """Clear vote window AND the sticky lock (call after real silence / confirmed hand-off)."""
        self.history.clear()
        self._clear_lock()

    def _lock_onto(self, entry: dict) -> None:
        self.locked_key = entry["key"]
        self.locked_id = entry["speaker_id"]
        self.locked_name = entry["speaker_name"]
        self.locked_conf = entry["confidence_pct"]
        self._challenger_key = None
        self._challenger_id = None
        self._challenger_name = ""
        self._challenger_conf = 0.0
        self._challenger_streak = 0
        self._unknown_streak = 0

    def _locked_outcome(self, decision: str = "ACCEPT") -> VoteOutcome:
        votes = sum(1 for item in self.history if item["key"] == self.locked_key)
        return VoteOutcome(
            speaker_id=self.locked_id,
            speaker_name=self.locked_name,
            decision=decision,
            confidence_pct=round(self.locked_conf, 1),
            votes=votes,
            window_count=len(self.history),
            locked=True,
            challenger_name=self._challenger_name,
            challenger_streak=self._challenger_streak,
        )

    # ── main entry point ──────────────────────────────────────────────────────
    def push(
        self,
        speaker_id: Optional[str],
        speaker_name: str,
        decision: str,
        confidence_pct: float,
        handoff: bool = False,
        unknown_is_reliable: bool = False,
    ) -> VoteOutcome:
        """Feed one window's raw match.

        handoff              the tracker saw the voice physically change — a challenger may take
                             the lock in a single window instead of waiting for confirmation.
        unknown_is_reliable  this Unknown is trustworthy (enough clean speech, score far below the
                             threshold), not a quality dip — release the lock immediately so a
                             stranger is never captioned under the locked speaker's name.
        """
        key = speaker_id if (decision == "ACCEPT" and speaker_id) else _UNKNOWN
        conf = float(confidence_pct)
        entry = {
            "key": key,
            "speaker_id": speaker_id if key != _UNKNOWN else None,
            "speaker_name": speaker_name if key != _UNKNOWN else "Unknown Speaker",
            "decision": decision,
            "confidence_pct": conf,
        }
        self.history.append(entry)

        # ── Nothing locked yet: acquire as fast as the evidence allows ────────
        if self.locked_key is None:
            if (
                key != _UNKNOWN
                and self.instant_conf_threshold is not None
                and conf >= float(self.instant_conf_threshold)
            ):
                self._lock_onto(entry)
                return self._locked_outcome()
            majority = self._majority_outcome(conf)
            if majority.decision == "ACCEPT":
                self._lock_onto({
                    "key": majority.speaker_id,
                    "speaker_id": majority.speaker_id,
                    "speaker_name": majority.speaker_name,
                    "confidence_pct": majority.confidence_pct,
                })
                return self._locked_outcome()
            return majority

        # ── Locked speaker keeps speaking: hold and smooth the confidence ─────
        if key == self.locked_key:
            self.locked_conf = round(0.45 * conf + 0.55 * self.locked_conf, 1)
            self._unknown_streak = 0
            self._challenger_key = None
            self._challenger_name = ""
            self._challenger_streak = 0
            return self._locked_outcome()

        # ── Unknown frame: hold through a quality dip, but never over a stranger ──
        if key == _UNKNOWN:
            self._unknown_streak += 1
            self._challenger_streak = 0
            self._challenger_key = None
            self._challenger_name = ""
            if not unknown_is_reliable and self._unknown_streak < self.unknown_release_windows:
                return self._locked_outcome()
            self._clear_lock()
            return VoteOutcome(
                speaker_id=None,
                speaker_name="Unknown Speaker",
                decision="UNKNOWN_SPEAKER",
                confidence_pct=round(conf, 1),
                votes=sum(1 for i in self.history if i["key"] == _UNKNOWN),
                window_count=len(self.history),
            )

        # ── A different enrolled speaker is challenging the lock ──────────────
        if key == self._challenger_key:
            self._challenger_streak += 1
            self._challenger_conf = round(0.5 * conf + 0.5 * self._challenger_conf, 1)
        else:
            self._challenger_key = key
            self._challenger_id = entry["speaker_id"]
            self._challenger_name = entry["speaker_name"]
            self._challenger_conf = conf
            self._challenger_streak = 1
        self._unknown_streak = 0

        confirmed = self._challenger_streak >= self.switch_confirm_windows
        clears_margin = self._challenger_conf >= (self.locked_conf + self.switch_margin_pct)
        very_confident = (
            self.instant_conf_threshold is not None
            and self._challenger_conf >= float(self.instant_conf_threshold)
        )
        if handoff or (confirmed and (clears_margin or very_confident)):
            self._lock_onto({
                "key": key,
                "speaker_id": self._challenger_id,
                "speaker_name": self._challenger_name,
                "confidence_pct": self._challenger_conf,
            })
            return self._locked_outcome()

        # Not enough evidence yet — the previous speaker stays on screen.
        return self._locked_outcome()

    # ── plain majority rule, used only before a lock exists ───────────────────
    def _majority_outcome(self, latest_conf: float) -> VoteOutcome:
        counts = Counter(item["key"] for item in self.history)
        unknown_votes = counts.get(_UNKNOWN, 0)
        known_counts = [(k, v) for k, v in counts.most_common() if k != _UNKNOWN]

        if not known_counts:
            return VoteOutcome(
                speaker_id=None,
                speaker_name="Unknown Speaker",
                decision="UNKNOWN_SPEAKER",
                confidence_pct=round(latest_conf, 1),
                votes=unknown_votes,
                window_count=len(self.history),
            )

        best_key, best_votes = known_counts[0]
        second_votes = known_counts[1][1] if len(known_counts) > 1 else 0
        strict_plurality = (best_votes > unknown_votes) or (len(self.history) < 3 and best_votes >= unknown_votes)
        leads_rival = best_votes > second_votes

        if best_votes < self.min_votes or not strict_plurality or not leads_rival:
            return VoteOutcome(
                speaker_id=None,
                speaker_name="Unknown Speaker",
                decision="UNKNOWN_SPEAKER" if unknown_votes >= best_votes else "STEP_UP",
                confidence_pct=round(latest_conf, 1),
                votes=best_votes,
                window_count=len(self.history),
            )

        matching = [item for item in self.history if item["key"] == best_key]
        avg_conf = sum(item["confidence_pct"] for item in matching) / len(matching)
        return VoteOutcome(
            speaker_id=matching[-1]["speaker_id"],
            speaker_name=matching[-1]["speaker_name"],
            decision="ACCEPT",
            confidence_pct=round(avg_conf, 1),
            votes=best_votes,
            window_count=len(self.history),
        )
