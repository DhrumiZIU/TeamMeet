"""
app/core/live/voting.py
Sliding-window majority voter (3-5 windows) to stabilize live speaker predictions
and prevent rapid flickering between speakers or Unknown Speaker.
Supports optional fast instant-lock threshold for high-confidence real-time speech.
"""
from collections import Counter, deque
from dataclasses import dataclass
from typing import Deque, Optional

from app.config.settings import get_config


@dataclass
class VoteOutcome:
    speaker_id: Optional[str]
    speaker_name: str
    decision: str
    confidence_pct: float
    votes: int
    window_count: int


class SlidingWindowVoter:
    def __init__(
        self,
        history_size: Optional[int] = None,
        min_votes: Optional[int] = None,
        instant_conf_threshold: Optional[float] = None,
    ):
        cfg = get_config().get("live", {})
        h = int(cfg.get("voting_history_size", 5) if history_size is None else history_size)
        mv = int(cfg.get("voting_min_votes", 2) if min_votes is None else min_votes)
        self.history: Deque[dict] = deque(maxlen=max(1, h))
        self.min_votes = max(1, mv)
        self.instant_conf_threshold = instant_conf_threshold

    def reset(self) -> None:
        """Clear vote window after extended silence so stale speaker history does not bleed."""
        self.history.clear()

    def push(
        self,
        speaker_id: Optional[str],
        speaker_name: str,
        decision: str,
        confidence_pct: float,
    ) -> VoteOutcome:
        key = speaker_id if (decision == "ACCEPT" and speaker_id) else "UNKNOWN"
        entry = {
            "key": key,
            "speaker_id": speaker_id if key != "UNKNOWN" else None,
            "speaker_name": speaker_name if key != "UNKNOWN" else "Unknown Speaker",
            "decision": decision,
            "confidence_pct": float(confidence_pct),
        }

        # Instant lock when a live window hits high confidence cleanly (no multi-window delay)
        if (
            self.instant_conf_threshold is not None
            and key != "UNKNOWN"
            and float(confidence_pct) >= self.instant_conf_threshold
        ):
            # If switching directly from a previous known speaker with high confidence, reset stale speaker history
            if self.history and any(item["key"] not in ("UNKNOWN", key) for item in self.history):
                self.history.clear()
            self.history.append(entry)
            self.history.append(dict(entry))
            matching = [item for item in self.history if item["key"] == key]
            avg_conf = sum(item["confidence_pct"] for item in matching) / len(matching)
            return VoteOutcome(
                speaker_id=entry["speaker_id"],
                speaker_name=entry["speaker_name"],
                decision="ACCEPT",
                confidence_pct=round(avg_conf, 1),
                votes=len(matching),
                window_count=len(self.history),
            )

        self.history.append(entry)
        counts = Counter(item["key"] for item in self.history)
        unknown_votes = counts.get("UNKNOWN", 0)
        known_counts = [(k, v) for k, v in counts.most_common() if k != "UNKNOWN"]

        if not known_counts:
            return VoteOutcome(
                speaker_id=None,
                speaker_name="Unknown Speaker",
                decision="UNKNOWN_SPEAKER",
                confidence_pct=round(float(confidence_pct), 1),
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
                confidence_pct=round(float(confidence_pct), 1),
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
