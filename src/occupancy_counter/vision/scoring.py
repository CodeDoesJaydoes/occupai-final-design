"""Score camera-only crossing events against manually recorded reference events."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence


@dataclass(frozen=True)
class TimedEvent:
    """An entry or exit event at a video timestamp."""

    timestamp_seconds: float
    decision: str
    event_id: str = ""

    def __post_init__(self) -> None:
        if self.timestamp_seconds < 0:
            raise ValueError("event timestamp cannot be negative")
        if self.decision not in {"entry", "exit"}:
            raise ValueError("event decision must be entry or exit")


def score_timed_events(
    reference: Sequence[TimedEvent],
    predicted: Sequence[TimedEvent],
    *,
    tolerance_seconds: float,
) -> dict[str, object]:
    """Greedily pair nearest events, then score detection and direction.

    Pairing ignores direction so a temporally correct event with the wrong
    direction is surfaced as a direction conflict rather than two unmatched
    events.
    """

    if tolerance_seconds <= 0:
        raise ValueError("tolerance_seconds must be positive")
    candidates = sorted(
        (
            abs(truth.timestamp_seconds - guess.timestamp_seconds),
            truth_index,
            guess_index,
        )
        for truth_index, truth in enumerate(reference)
        for guess_index, guess in enumerate(predicted)
        if abs(truth.timestamp_seconds - guess.timestamp_seconds) <= tolerance_seconds
    )
    matched_reference: set[int] = set()
    matched_predicted: set[int] = set()
    pairs: list[dict[str, object]] = []
    correct = 0
    conflicts = 0
    for difference, truth_index, guess_index in candidates:
        if truth_index in matched_reference or guess_index in matched_predicted:
            continue
        matched_reference.add(truth_index)
        matched_predicted.add(guess_index)
        truth = reference[truth_index]
        guess = predicted[guess_index]
        direction_correct = truth.decision == guess.decision
        correct += int(direction_correct)
        conflicts += int(not direction_correct)
        pairs.append(
            {
                "reference_event_id": truth.event_id or str(truth_index + 1),
                "reference_timestamp_seconds": truth.timestamp_seconds,
                "reference_decision": truth.decision,
                "predicted_event_id": guess.event_id or str(guess_index + 1),
                "predicted_timestamp_seconds": guess.timestamp_seconds,
                "predicted_decision": guess.decision,
                "absolute_time_error_seconds": difference,
                "direction_correct": direction_correct,
            }
        )
    unmatched_reference = [
        event.event_id or str(index + 1)
        for index, event in enumerate(reference)
        if index not in matched_reference
    ]
    unmatched_predicted = [
        event.event_id or str(index + 1)
        for index, event in enumerate(predicted)
        if index not in matched_predicted
    ]
    reference_total = len(reference)
    predicted_total = len(predicted)
    temporal_matches = len(pairs)
    precision = correct / predicted_total if predicted_total else 0.0
    recall = correct / reference_total if reference_total else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    return {
        "reference_events": reference_total,
        "predicted_events": predicted_total,
        "temporal_matches": temporal_matches,
        "correct_direction_matches": correct,
        "direction_conflicts": conflicts,
        "missed_reference_events": len(unmatched_reference),
        "unmatched_predicted_events": len(unmatched_predicted),
        "event_precision": precision,
        "event_recall": recall,
        "event_f1": f1,
        "direction_accuracy_on_temporal_matches": (
            correct / temporal_matches if temporal_matches else None
        ),
        "mean_absolute_time_error_seconds": (
            sum(float(pair["absolute_time_error_seconds"]) for pair in pairs)
            / temporal_matches
            if temporal_matches
            else None
        ),
        "pairs": pairs,
        "unmatched_reference_event_ids": unmatched_reference,
        "unmatched_predicted_event_ids": unmatched_predicted,
    }
