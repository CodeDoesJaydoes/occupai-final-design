"""Operating-point detection matching and uncertainty helpers."""

from __future__ import annotations

import math
import random
import statistics
from dataclasses import dataclass
from typing import Iterable, Sequence


Box = tuple[float, float, float, float]


@dataclass(frozen=True)
class Detection:
    box: Box
    confidence: float


@dataclass(frozen=True)
class MatchResult:
    matched_pairs: tuple[tuple[int, int, float], ...]
    unmatched_ground_truth: tuple[int, ...]
    unmatched_predictions: tuple[int, ...]

    @property
    def true_positives(self) -> int:
        return len(self.matched_pairs)

    @property
    def false_positives(self) -> int:
        return len(self.unmatched_predictions)

    @property
    def false_negatives(self) -> int:
        return len(self.unmatched_ground_truth)


def xywh_to_xyxy(
    x_center: float,
    y_center: float,
    width: float,
    height: float,
) -> Box:
    return (
        x_center - width / 2,
        y_center - height / 2,
        x_center + width / 2,
        y_center + height / 2,
    )


def box_iou_xyxy(first: Box, second: Box) -> float:
    intersection_width = max(0.0, min(first[2], second[2]) - max(first[0], second[0]))
    intersection_height = max(0.0, min(first[3], second[3]) - max(first[1], second[1]))
    intersection = intersection_width * intersection_height
    first_area = max(0.0, first[2] - first[0]) * max(0.0, first[3] - first[1])
    second_area = max(0.0, second[2] - second[0]) * max(0.0, second[3] - second[1])
    union = first_area + second_area - intersection
    return intersection / union if union > 0 else 0.0


def greedy_match(
    ground_truth: Sequence[Box],
    predictions: Sequence[Detection],
    *,
    iou_threshold: float = 0.5,
) -> MatchResult:
    """Match confidence-sorted predictions to at most one ground-truth box."""

    available_ground_truth = set(range(len(ground_truth)))
    matched: list[tuple[int, int, float]] = []
    unmatched_predictions: list[int] = []
    prediction_order = sorted(
        range(len(predictions)),
        key=lambda index: predictions[index].confidence,
        reverse=True,
    )
    for prediction_index in prediction_order:
        candidates = [
            (
                ground_truth_index,
                box_iou_xyxy(
                    ground_truth[ground_truth_index],
                    predictions[prediction_index].box,
                ),
            )
            for ground_truth_index in available_ground_truth
        ]
        best = max(candidates, key=lambda item: item[1], default=None)
        if best is None or best[1] < iou_threshold:
            unmatched_predictions.append(prediction_index)
            continue
        ground_truth_index, overlap = best
        available_ground_truth.remove(ground_truth_index)
        matched.append((ground_truth_index, prediction_index, overlap))

    return MatchResult(
        matched_pairs=tuple(matched),
        unmatched_ground_truth=tuple(sorted(available_ground_truth)),
        unmatched_predictions=tuple(unmatched_predictions),
    )


def precision_recall_f1(counts: Iterable[tuple[int, int, int]]) -> dict[str, float]:
    true_positives = 0
    false_positives = 0
    false_negatives = 0
    for tp, fp, fn in counts:
        true_positives += tp
        false_positives += fp
        false_negatives += fn
    precision = (
        true_positives / (true_positives + false_positives)
        if true_positives + false_positives
        else 0.0
    )
    recall = (
        true_positives / (true_positives + false_negatives)
        if true_positives + false_negatives
        else 0.0
    )
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    return {
        "precision": precision,
        "recall": recall,
        "f1": f1,
        "true_positives": true_positives,
        "false_positives": false_positives,
        "false_negatives": false_negatives,
    }


def occupancy_count_metrics(
    count_pairs: Iterable[tuple[int, int]],
) -> dict[str, float | int]:
    """Summarize image-level person-count error at a fixed confidence threshold."""

    pairs = list(count_pairs)
    if not pairs:
        raise ValueError("At least one ground-truth/prediction count pair is required")
    errors = [prediction - ground_truth for ground_truth, prediction in pairs]
    absolute_errors = [abs(error) for error in errors]
    squared_errors = [error * error for error in errors]
    ground_truth_total = sum(ground_truth for ground_truth, _ in pairs)
    return {
        "images": len(pairs),
        "ground_truth_people": ground_truth_total,
        "predicted_people": sum(prediction for _, prediction in pairs),
        "mean_absolute_error": statistics.fmean(absolute_errors),
        "root_mean_squared_error": math.sqrt(statistics.fmean(squared_errors)),
        "mean_signed_error": statistics.fmean(errors),
        "maximum_absolute_error": max(absolute_errors),
        "exact_count_accuracy": sum(error == 0 for error in errors) / len(errors),
        "within_one_accuracy": sum(error <= 1 for error in absolute_errors) / len(errors),
        "weighted_absolute_percentage_error": (
            sum(absolute_errors) / ground_truth_total if ground_truth_total else 0.0
        ),
    }


def bootstrap_intervals(
    image_counts: Sequence[tuple[int, int, int]],
    *,
    iterations: int = 2000,
    seed: int = 2026,
) -> dict[str, dict[str, float]]:
    """Image-level non-parametric 95% intervals for operating-point metrics."""

    if not image_counts:
        raise ValueError("At least one image is required for bootstrap intervals")
    if iterations < 100:
        raise ValueError("Use at least 100 bootstrap iterations")
    rng = random.Random(seed)
    samples: dict[str, list[float]] = {"precision": [], "recall": [], "f1": []}
    for _ in range(iterations):
        resampled = [rng.choice(image_counts) for _ in image_counts]
        metrics = precision_recall_f1(resampled)
        for name in samples:
            samples[name].append(float(metrics[name]))

    intervals: dict[str, dict[str, float]] = {}
    for name, values in samples.items():
        ordered = sorted(values)
        lower_index = int(0.025 * (len(ordered) - 1))
        upper_index = int(0.975 * (len(ordered) - 1))
        intervals[name] = {
            "lower_95": ordered[lower_index],
            "upper_95": ordered[upper_index],
        }
    return intervals
