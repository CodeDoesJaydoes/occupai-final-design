"""Prepared TablePulse SARIMAX candidate. No fitting occurs on import or preflight.

Pure-Python calendar/data preparation; lazy statistical imports. Parameter fitting
is restricted to a hosted Colab process. Offline inference only filters fixed
parameters. This package is separate from the deployed dashboard.
"""
from __future__ import annotations

import argparse
import csv
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from fractions import Fraction
import hashlib
import importlib
import importlib.metadata
import importlib.util
import json
import math
import os
from pathlib import Path
from statistics import NormalDist
import sys
from zoneinfo import ZoneInfo
from operating_hours import FULL_DAY, in_window, weekly_slots, validate_schedule, schedule_label

UTC = timezone.utc
ZA = ZoneInfo("Africa/Johannesburg")
STEP = 1800
DAY = 48
WEEK = 336
EVENTS = ("holiday", "payday15", "payday25")
VERSIONS = {"numpy": "2.2.6", "scipy": "1.15.3", "pandas": "2.2.3", "statsmodels": "0.14.6"}
FIELDS = (
    "interval_start_utc", "interval_end_utc", "mean_people", "covered_seconds",
    "available_at_utc", "room_id", "source", "measurement_regime_id",
    "configuration_version", "session_ids", "quality_ok",
)


def parse_time(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("Timestamps must include a UTC offset.")
    return parsed.astimezone(UTC)


def stamp(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def aligned(value: datetime) -> bool:
    return value.timestamp() % STEP == 0


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def save_json(path: Path, value) -> None:
    path.write_text(json.dumps(value, indent=2, allow_nan=False) + "\n")


class Calendar:
    def __init__(self, data: dict):
        if data.get("timezone") != "Africa/Johannesburg":
            raise ValueError("This candidate requires the confirmed South African timezone.")
        self.data = data
        self.schedule = validate_schedule(data.get('operating_schedule', FULL_DAY))
        self.first = date.fromisoformat(data["coverage_start"])
        self.last = date.fromisoformat(data["coverage_end"])
        self.records = {}
        for record in data["holidays"]:
            day = date.fromisoformat(record["date"])
            if not self.first <= day <= self.last:
                raise ValueError("Holiday outside calendar coverage.")
            parse_time(record["known_from_utc"])
            self.records.setdefault(day, []).append(record)

    def holidays(self, day: date, as_of: datetime) -> list[str]:
        if not self.first <= day <= self.last:
            raise ValueError(f"Holiday cache does not cover {day}; update the reviewed calendar.")
        return [r["name"] for r in self.records.get(day, [])
                if parse_time(r["known_from_utc"]) <= as_of]

    def payday(self, year: int, month: int, nominal_day: int, as_of: datetime) -> date:
        effective = date(year, month, nominal_day)
        # Query even weekend dates so uncovered dates never silently pass.
        while True:
            holiday = bool(self.holidays(effective, as_of))
            if effective.weekday() < 5 and not holiday:
                return effective
            effective -= timedelta(days=1)

    def annotations(self, start: datetime, as_of: datetime) -> dict:
        day = start.astimezone(ZA).date()
        holidays = self.holidays(day, as_of)
        paydays = []
        # Look at next month too: a long closure could shift its event backward.
        following = (day.replace(day=28) + timedelta(days=4)).replace(day=1)
        for month in (day.replace(day=1), following):
            for nominal in (15, 25):
                nominal_date = month.replace(day=nominal)
                if nominal_date > self.last:
                    continue
                effective = self.payday(month.year, month.month, nominal, as_of)
                if effective == day:
                    paydays.append({"type": nominal, "nominal_date": nominal_date.isoformat(),
                                    "effective_date": effective.isoformat()})
        return {"local_date": day.isoformat(), "holidays": holidays, "paydays": paydays,
                "in_operating_hours": in_window(start, self.schedule),
                "holiday": int(bool(holidays)),
                "payday15": int(any(p["type"] == 15 for p in paydays)),
                "payday25": int(any(p["type"] == 25 for p in paydays))}


def harmonic_columns(daily_order=3, weekly_order=2):
    seen = set()
    columns = []
    for label, period, order in (("daily", DAY, daily_order), ("weekly", WEEK, weekly_order)):
        if type(order) is not int or not 1 <= order < period // 2:
            raise ValueError("Invalid Fourier order.")
        for harmonic in range(1, order + 1):
            frequency = Fraction(harmonic, period)
            if frequency in seen:
                continue
            seen.add(frequency)
            for trig in ("sin", "cos"):
                columns.append((f"{label}_{trig}_{harmonic}", period, harmonic, trig))
    return columns


def design(starts, calendar: Calendar, as_of: datetime, events=(), daily_order=3, weekly_order=2):
    if any(e not in EVENTS for e in events) or len(set(events)) != len(events):
        raise ValueError("Invalid event feature list.")
    harmonics = harmonic_columns(daily_order, weekly_order)
    names = ["constant"] + [c[0] for c in harmonics] + list(events)
    matrix, annotations = [], []
    for start in starts:
        if not aligned(start):
            raise ValueError("Intervals must start on the UTC half-hour grid.")
        local = start.astimezone(ZA)
        slot = local.weekday() * DAY + local.hour * 2 + local.minute // 30
        row = [1.0]
        for _, period, harmonic, trig in harmonics:
            angle = 2 * math.pi * harmonic * slot / period
            row.append(math.sin(angle) if trig == "sin" else math.cos(angle))
        annotation = calendar.annotations(start, as_of)
        row.extend(float(annotation[e]) for e in events)
        matrix.append(row)
        annotations.append(annotation)
    return names, matrix, annotations


@dataclass(frozen=True)
class Bin:
    start: datetime
    available: datetime
    value: float | None
    coverage: float
    quality: bool
    identity: tuple[str, str, str, str]


def read_bins(path: Path) -> list[Bin]:
    bins = []
    seen = set()
    with path.open(newline="") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames != list(FIELDS):
            raise ValueError("Use the exact columns/order in templates/occupancy_bins.csv.")
        for number, row in enumerate(reader, 2):
            try:
                if None in row or any(value is None for value in row.values()):
                    raise ValueError("Missing or extra cells.")
                start = parse_time(row["interval_start_utc"])
                end = parse_time(row["interval_end_utc"])
                available = parse_time(row["available_at_utc"])
                if not aligned(start) or end - start != timedelta(seconds=STEP):
                    raise ValueError("Require exactly aligned 30-minute intervals.")
                if available < end:
                    raise ValueError("Aggregate availability must be at or after interval end.")
                if start in seen:
                    raise ValueError("Duplicate interval; revisions require explicit as-of handling.")
                seen.add(start)
                coverage = float(row["covered_seconds"])
                if not math.isfinite(coverage) or not 0 <= coverage <= STEP:
                    raise ValueError("Invalid observation-time coverage.")
                if row["quality_ok"] not in ("0", "1"):
                    raise ValueError("quality_ok must be 0 or 1.")
                value = float(row["mean_people"]) if row["mean_people"] else None
                if value is not None and (not math.isfinite(value) or value < 0):
                    raise ValueError("Mean people must be finite and nonnegative.")
                identity = tuple(row[k].strip() for k in
                                 ("room_id", "source", "measurement_regime_id", "configuration_version"))
                if not all(identity) or identity[1] not in ("ai", "sensor"):
                    raise ValueError("Require room, source, regime and configuration identities.")
                if not row["session_ids"].strip():
                    raise ValueError("Require contributing session/ledger identifiers.")
                bins.append(Bin(start, available, value, coverage, row["quality_ok"] == "1", identity))
            except (ValueError, TypeError) as exc:
                raise ValueError(f"CSV row {number}: {exc}") from exc
    if len({b.identity for b in bins}) > 1:
        raise ValueError("Do not mix room/source/regime/configuration series.")
    return sorted(bins, key=lambda b: b.start)


def grid(bins: list[Bin], issue: datetime, schedule=None):
    if not aligned(issue):
        raise ValueError("Issue time must be on a UTC half-hour boundary.")
    past = [b for b in bins if b.start < issue]
    if not past:
        return [], []
    count = int((issue - past[0].start).total_seconds() // STEP)
    if count > 2 * 366 * DAY:
        raise ValueError("Input spans over two years; explicitly revise the development scope.")
    indexed = {b.start: b for b in past}
    starts = [past[0].start + timedelta(seconds=i * STEP) for i in range(count)]
    values = []
    for start in starts:
        b = indexed.get(start)
        values.append(b.value if b and b.available <= issue and b.quality
                      and (schedule is None or in_window(start, schedule))
                      and b.coverage >= 1440 else None)
    return starts, values


def preflight(bins, provenance, calendar, issue, *, evaluation=False):
    starts, values = grid(bins, issue, calendar.schedule)
    reasons = []
    if provenance.get("data_kind") != "real_occupancy":
        reasons.append("real_occupancy_required")
    if provenance.get("availability_clock") != "immutable_ingestion":
        reasons.append("immutable_availability_provenance_required")
    if provenance.get("source_quality_verified") is not True:
        reasons.append("measurement_quality_not_verified")
    if not all(isinstance(provenance.get(key), str) and provenance[key].strip() for key in
               ("source_quality_evidence", "availability_provenance_evidence", "measurement_regime_description")):
        reasons.append("source_availability_and_regime_evidence_required")
    if provenance.get("target") != "mean_people_present" or not provenance.get("aggregation_version"):
        reasons.append("document_target_and_aggregation")
    if provenance.get("coverage_method") != "distinct_5_second_slots":
        reasons.append("document_distinct_observation_slot_coverage")
    if provenance.get('operating_schedule') is not None:
        if validate_schedule(provenance['operating_schedule']) != calendar.schedule:
            reasons.append('export_and_model_operating_schedules_differ')
    minimum_days = 112 if evaluation else 56
    local_issue = issue.astimezone(ZA)
    history_days = ((local_issue.date() - starts[0].astimezone(ZA).date()).days +
                    int(local_issue.hour * 60 + local_issue.minute >= calendar.schedule['end_minute'])) if starts else 0
    if history_days < minimum_days:
        reasons.append(f"at_least_{minimum_days}_days_required")
    usable = sum(v is not None for v in values)
    expected = [in_window(start, calendar.schedule) for start in starts]
    expected_count = sum(expected)
    coverage = usable / expected_count if expected_count else 0.0
    if coverage < 0.8:
        reasons.append("less_than_80_percent_usable_half_hours")
    slot_totals, slot_valid = [0] * WEEK, [0] * WEEK
    for start, value in zip(starts, values):
        local = start.astimezone(ZA)
        slot = local.weekday() * DAY + local.hour * 2 + local.minute // 30
        slot_totals[slot] += 1
        slot_valid[slot] += value is not None
    if any(slot_totals[i] < 8 or slot_valid[i] / max(slot_totals[i], 1) < 0.5
           for i in weekly_slots(calendar.schedule)):
        reasons.append("insufficient_support_for_full_week_time_windows")
    if values and any(sum(v is not None for v in values[i:i + WEEK]) < 0.8 * sum(expected[i:i + WEEK])
                      for i in range(0, len(values), WEEK) if any(expected[i:i + WEEK])):
        reasons.append("a_history_week_has_less_than_80_percent_coverage")
    recent = [v for v, scheduled in zip(values, expected) if scheduled][-2:]
    if not recent or all(v is None for v in recent):
        reasons.append("no_usable_observation_in_latest_operating_hour")
    try:
        if starts:
            calendar.holidays(starts[0].astimezone(ZA).date(), issue)
        calendar.annotations(issue + timedelta(days=7) - timedelta(seconds=STEP), issue)
    except ValueError as exc:
        reasons.append(str(exc))
    return {"status": "eligible_for_controlled_fit" if not reasons else "collecting_history",
            "ready": not reasons, "reasons": reasons, "issued_at": stamp(issue),
            "input_intervals": len(bins), "grid_intervals": len(starts),
            "usable_intervals": usable, "usable_fraction": coverage,
            "expected_intervals": expected_count, "history_calendar_days": history_days,
            "schedule_label": schedule_label(calendar.schedule),
            "latest_interval_missing": not recent or recent[-1] is None,
            "minimum_history_days": minimum_days, "evaluation_layout_ready": evaluation and not reasons,
            "fitted": False, "accuracy_validated": False}


def supported_events(starts, values, calendar, issue):
    dates = {event: set() for event in EVENTS}
    for start, value in zip(starts, values):
        if value is None:
            continue
        annotation = calendar.annotations(start, issue)
        for event in EVENTS:
            if annotation[event]:
                dates[event].add(annotation["local_date"])
    enabled = [e for e in EVENTS if len(dates[e]) >= 6]
    unsupported = {e: {"status": "not_estimated", "distinct_training_dates": len(dates[e]),
                       "required_dates": 6} for e in EVENTS if e not in enabled}
    return enabled, unsupported


def require_hosted_colab():
    # Accident-prevention guard, not a substitute for human authorisation.
    if not (os.environ.get("COLAB_RELEASE_TAG") and Path("/content").is_dir()
            and importlib.util.find_spec("google.colab") is not None):
        raise RuntimeError("Parameter fitting is restricted to hosted Colab; local preparation/inference only.")
    import torch
    if not torch.cuda.is_available():
        raise RuntimeError("Select the project-required GPU Colab runtime; SARIMAX itself still fits on CPU.")


def check_versions():
    if sys.version_info[:2] not in ((3, 11), (3, 12)):
        raise RuntimeError("Use the prepared Python 3.11/3.12 environment.")
    actual = {name: importlib.metadata.version(name) for name in VERSIONS}
    loaded = {name: importlib.import_module(name).__version__ for name in VERSIONS}
    if actual != VERSIONS or loaded != VERSIONS:
        raise RuntimeError(f"Use requirements-colab.txt and restart the runtime after installation: {actual}, loaded={loaded}")
    return actual


def build_model(values, matrix):
    import numpy as np
    from statsmodels.tsa.statespace.sarimax import SARIMAX
    y = np.array([math.log1p(v) if v is not None else np.nan for v in values])
    x = np.asarray(matrix, dtype=float)
    observed = np.isfinite(y)
    if not np.isfinite(x).all() or np.linalg.matrix_rank(x[observed]) != x.shape[1]:
        raise ValueError("Training feature matrix is nonfinite or rank deficient.")
    return SARIMAX(y, exog=x, order=(1, 0, 0), seasonal_order=(0, 0, 0, 0),
                   trend="n", enforce_stationarity=True, enforce_invertibility=True)


def people_distribution(mu: float, variance: float) -> dict:
    """Exact marginals for Y=max(0, exp(Z)-1), Z normal; parameters treated fixed."""
    if not math.isfinite(mu) or not math.isfinite(variance) or variance < -1e-8:
        raise ValueError("Invalid predictive normal distribution.")
    variance = max(0.0, variance)
    sigma = math.sqrt(variance)
    normal = NormalDist()
    if sigma:
        mean = math.exp(mu + variance / 2) * normal.cdf((mu + variance) / sigma) - normal.cdf(mu / sigma)
    else:
        mean = max(0.0, math.expm1(mu))
    result = {"mean_people": max(0.0, mean), "median_people": max(0.0, math.expm1(mu))}
    for level, probability in (("80", 0.8), ("95", 0.95)):
        q = normal.inv_cdf((1 + probability) / 2)
        result[f"lower_{level}"] = max(0.0, math.expm1(mu - q * sigma))
        result[f"upper_{level}"] = max(0.0, math.expm1(mu + q * sigma))
    if not all(math.isfinite(v) for v in result.values()):
        raise ValueError("Predictive transform overflow; reject candidate.")
    return result


def forecast_result(result, calendar, issue, events, days=7):
    if type(days) is not int or not 1 <= days <= 7:
        raise ValueError("Choose an integer forecast horizon from 1 to 7 days.")
    starts = [issue + timedelta(seconds=i * STEP) for i in range(days * DAY)]
    names, matrix, annotations = design(starts, calendar, issue, events)
    prediction = result.get_forecast(steps=len(starts), exog=matrix)
    points = []
    for start, mu, var, annotation in zip(starts, prediction.predicted_mean,
                                         prediction.var_pred_mean, annotations):
        distribution = (people_distribution(float(mu), float(var)) if annotation['in_operating_hours'] else
                        {key: None for key in ('mean_people', 'median_people', 'lower_80', 'upper_80', 'lower_95', 'upper_95')})
        points.append({"interval_start_utc": stamp(start),
                       "interval_end_utc": stamp(start + timedelta(seconds=STEP)),
                       **distribution, 'status': 'forecast' if annotation['in_operating_hours'] else 'outside_planning_window',
                       "calendar": annotation})
    return {"issued_at": stamp(issue), "timezone": "Africa/Johannesburg", "horizon_days": days,
            "interval_seconds": STEP, "target": "mean_people_present",
            "intervals": points, "feature_names": names,
            "uncertainty": "conditional Gaussian errors, fixed parameters; calibration unvalidated"}


def fit_candidate(bins, provenance, calendar, issue):
    require_hosted_colab()
    versions = check_versions()
    readiness = preflight(bins, provenance, calendar, issue)
    if not readiness["ready"]:
        raise ValueError(f"Data not eligible: {readiness['reasons']}")
    starts, values = grid(bins, issue, calendar.schedule)
    events, unsupported = supported_events(starts, values, calendar, issue)
    names, matrix, _ = design(starts, calendar, issue, events)
    result = build_model(values, matrix).fit(disp=False, maxiter=100)
    import numpy as np
    if not result.mle_retvals.get("converged") or not np.isfinite(result.params).all():
        raise ValueError("Fit did not converge to finite parameters; no model exported.")
    artifact = {"schema_version": 1, "model_id": "tablepulse-calendar-sarimax-v2",
                "candidate_status": "fitted_research_candidate_not_promoted",
                "target": "mean_people_present", "series": list(bins[0].identity),
                "training_cutoff": stamp(issue), "feature_names": names,
                "event_features": events, "unsupported_effects": unsupported,
                "order": [1, 0, 0], "daily_fourier_order": 3, "weekly_fourier_order": 2,
                "transform": "log1p_then_positive_part_expm1",
                "parameters": result.params.tolist(), "parameter_names": list(result.model.param_names),
                "filter_history_people": values, "filter_history_exog": matrix,
                "filter_history_start": stamp(starts[0]),
                "calendar": calendar.data, "calendar_sha256": digest(calendar.data),
                "dependencies": versions, "provenance": provenance,
                "accuracy_validated": False, "automatic_promotion": False}
    forecast = forecast_result(result, calendar, issue, events)
    return artifact, forecast


def infer_artifact(artifact, days=7):
    """Rebuild the saved filter with fixed parameters. Never calls fit/start_params."""
    check_versions()
    if (artifact.get("schema_version") != 1 or artifact.get("order") != [1, 0, 0]
            or artifact.get("daily_fourier_order") != 3 or artifact.get("weekly_fourier_order") != 2
            or artifact.get("transform") != "log1p_then_positive_part_expm1"
            or artifact.get("dependencies") != VERSIONS):
        raise ValueError("Unsupported model artifact specification.")
    calendar = Calendar(artifact["calendar"])
    if digest(calendar.data) != artifact["calendar_sha256"]:
        raise ValueError("Calendar checksum mismatch.")
    values = artifact["filter_history_people"]
    start = parse_time(artifact["filter_history_start"])
    issue = parse_time(artifact["training_cutoff"])
    if start + timedelta(seconds=STEP * len(values)) != issue:
        raise ValueError("Saved filter history is not contiguous to cutoff.")
    if any(v is not None and (type(v) not in (int, float) or not math.isfinite(v) or v < 0)
           for v in values):
        raise ValueError("Invalid saved observations.")
    starts = [start + timedelta(seconds=i * STEP) for i in range(len(values))]
    names, expected_x, _ = design(starts, calendar, issue, artifact["event_features"])
    if names != artifact["feature_names"] or expected_x != artifact["filter_history_exog"]:
        raise ValueError("Saved feature ordering or values do not match the calendar/model.")
    model = build_model(values, expected_x)
    parameters = artifact["parameters"]
    if (list(model.param_names) != artifact["parameter_names"] or len(parameters) != model.k_params
            or any(type(v) not in (int, float) or not math.isfinite(v) for v in parameters)):
        raise ValueError("Invalid parameter vector.")
    if abs(parameters[-2]) >= 1 or parameters[-1] <= 0:
        raise ValueError("Require a stationary AR(1) and positive innovation variance.")
    result = model.filter(parameters)
    forecast = forecast_result(result, calendar, issue, artifact["event_features"], days)
    forecast.update({"series": artifact["series"], "model_id": artifact["model_id"],
                     "unsupported_effects": artifact["unsupported_effects"],
                     "accuracy_validated": artifact["accuracy_validated"],
                     "candidate_status": artifact["candidate_status"]})
    return forecast


def rolling_origins(first, end, schedule=None):
    """One frozen model; four weekly development origins then four final origins."""
    complete_days = ((end.astimezone(ZA).date() - first.astimezone(ZA).date()).days +
                     int(end.astimezone(ZA).hour * 60 + end.astimezone(ZA).minute >= schedule['end_minute'])) if schedule else None
    if (complete_days < 112 if schedule else (end - first).total_seconds() < 112 * 86400):
        raise ValueError("The evaluation layout needs at least 112 days.")
    # End-aligned 16-week layout; earlier history may expand the training window.
    boundary = end - timedelta(days=56)
    return [(phase, boundary + timedelta(days=offset))
            for phase, offsets in (("development", range(0, 28, 7)), ("final", range(28, 56, 7)))
            for offset in offsets]


def score_points(actual, predicted, training_values):
    pairs = [(y, p) for y, p in zip(actual, predicted) if y is not None and p is not None]
    if not pairs:
        return {"n": 0, "mae": None, "rmse": None, "bias": None, "mase": None}
    errors = [p - y for y, p in pairs]
    scale = [abs(y - training_values[i - WEEK]) for i, y in enumerate(training_values)
             if i >= WEEK and y is not None and training_values[i - WEEK] is not None]
    denominator = sum(scale) / len(scale) if scale else 0
    mae = sum(abs(e) for e in errors) / len(errors)
    return {"n": len(errors), "mae": mae, "rmse": math.sqrt(sum(e * e for e in errors) / len(errors)),
            "bias": sum(errors) / len(errors), "mase": mae / denominator if denominator else None}


def evaluate_fold(bins, provenance, calendar, issue, labels_as_of):
    artifact, prediction = fit_candidate(bins, provenance, calendar, issue)
    _, past = grid(bins, issue, calendar.schedule)
    all_starts, all_values = grid(bins, labels_as_of, calendar.schedule)
    lookup = dict(zip(all_starts, all_values))
    points = prediction["intervals"]
    actual = [lookup.get(parse_time(p["interval_start_utc"])) for p in points]
    baseline = {}
    last = next((v for v in reversed(past) if v is not None), None)
    baseline["last_value"] = [last] * WEEK
    for name, lag in (("daily_seasonal", DAY), ("weekly_seasonal", WEEK)):
        # Recycle only pre-issue values, never observed future lags.
        reference = past[-lag:]
        baseline[name] = [reference[i % lag] for i in range(WEEK)]
    predicted = [p["mean_people"] for p in points]
    common = [i for i, y in enumerate(actual) if y is not None
              and all(values[i] is not None for values in baseline.values())]
    compare = {name: score_points([actual[i] for i in common], [values[i] for i in common], past)
               for name, values in {"sarimax": predicted, **baseline}.items()}
    lead_days = {str(day + 1): score_points(actual[day * DAY:(day + 1) * DAY],
                                          predicted[day * DAY:(day + 1) * DAY], past) for day in range(7)}
    groups = {}
    for event in ("ordinary", *EVENTS):
        indices = [i for i, p in enumerate(points) if actual[i] is not None and
                   (not any(p["calendar"][e] for e in EVENTS) if event == "ordinary"
                    else p["calendar"][event])]
        groups[event] = score_points([actual[i] for i in indices], [predicted[i] for i in indices], past)
        groups[event]["distinct_dates"] = len({points[i]["calendar"]["local_date"] for i in indices})
        groups[event]["evidence_status"] = "descriptive_only_not_acceptance"
    intervals = {}
    observed = [i for i, y in enumerate(actual) if y is not None]
    for level in ("80", "95"):
        intervals[level] = {
            "n": len(observed),
            "coverage": (sum(points[i][f"lower_{level}"] <= actual[i] <= points[i][f"upper_{level}"]
                             for i in observed) / len(observed)) if observed else None,
            "mean_width": (sum(points[i][f"upper_{level}"] - points[i][f"lower_{level}"]
                               for i in observed) / len(observed)) if observed else None}
    return {"issued_at": stamp(issue), "eligible_labels": len(observed), "forecast_points": len(points),
            "common_comparison_labels": len(common), "comparison": compare,
            "all_eligible_sarimax": score_points(actual, predicted, past),
            "lead_days": lead_days, "event_groups": groups, "intervals": intervals,
            "unsupported_effects": artifact["unsupported_effects"],
            "predictions": [{**point, "actual_people": actual[i],
                             "baselines": {name: values[i] for name, values in baseline.items()}}
                            for i, point in enumerate(points)]}


def run_colab(csv_path: Path, provenance_path: Path, calendar_path: Path, output: Path, issue: datetime):
    require_hosted_colab()
    check_versions()
    bins = read_bins(csv_path)
    provenance = json.loads(provenance_path.read_text())
    calendar = Calendar(json.loads(calendar_path.read_text()))
    readiness = preflight(bins, provenance, calendar, issue, evaluation=True)
    if not readiness["ready"]:
        raise ValueError(f"Evaluation data not eligible: {readiness['reasons']}")
    # Create-new output prevents accidental replacement of prior evidence.
    output.mkdir(parents=True, exist_ok=False)
    manifest = {"dataset_sha256": hashlib.sha256(csv_path.read_bytes()).hexdigest(),
                "code_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                "provenance_sha256": digest(provenance), "calendar_sha256": digest(calendar.data),
                "labels_as_of": stamp(issue), "candidate": "fixed_d3_w2_AR1_log1p_operating_window_v2",
                'operating_schedule': calendar.schedule,
                "selection": "one preregistered candidate, no hyperparameter search",
                "maximum_fits": 9, "max_iterations_per_fit": 100}
    save_json(output / "input_manifest.json", manifest)
    results = []
    for phase, origin in rolling_origins(bins[0].start, issue, calendar.schedule):
        results.append({"phase": phase, **evaluate_fold(bins, provenance, calendar, origin, issue)})
        save_json(output / "rolling_evaluation.json", {"folds": results, "automatic_promotion": False})
    artifact, forecast = fit_candidate(bins, provenance, calendar, issue)
    artifact["input_manifest"] = manifest
    reconstructed = infer_artifact(artifact)
    comparisons = []
    for a, b in zip(forecast['intervals'], reconstructed['intervals']):
        for key in ('mean_people', 'median_people', 'lower_80', 'upper_80', 'lower_95', 'upper_95'):
            if a[key] is None or b[key] is None:
                if a[key] is not b[key]:
                    raise ValueError('Export operating-window parity failed.')
            else:
                comparisons.append(abs(a[key] - b[key]))
    delta = max(comparisons, default=0.0)
    if delta > 1e-8:
        raise ValueError("Export parity failed; no model exported.")
    save_json(output / "candidate_model.json", artifact)
    save_json(output / "candidate_forecast.json", reconstructed)
    save_json(output / "completion.json", {"status": "fitted_candidate_requires_review",
              "export_max_absolute_point_or_bound_difference": delta, "fits": 9,
              "automatic_promotion": False, "real_accuracy_accepted": False})
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    prep = sub.add_parser("preflight", help="Validate data without importing statistical libraries or fitting.")
    prep.add_argument("--data", type=Path, required=True)
    prep.add_argument("--provenance", type=Path, required=True)
    prep.add_argument("--calendar", type=Path, default=Path(__file__).with_name("za_calendar.json"))
    prep.add_argument("--issue", required=True)
    prep.add_argument("--evaluation", action="store_true")
    infer = sub.add_parser("forecast", help="Offline fixed-parameter inference only.")
    infer.add_argument("--model", type=Path, required=True)
    infer.add_argument("--days", type=int, default=7)
    fit = sub.add_parser("fit-colab", help="Future hosted-only, bounded evaluation and fitting.")
    fit.add_argument("--data", type=Path, required=True)
    fit.add_argument("--provenance", type=Path, required=True)
    fit.add_argument("--calendar", type=Path, default=Path(__file__).with_name("za_calendar.json"))
    fit.add_argument("--issue", required=True)
    fit.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "preflight":
        report = preflight(read_bins(args.data), json.loads(args.provenance.read_text()),
                           Calendar(json.loads(args.calendar.read_text())), parse_time(args.issue),
                           evaluation=args.evaluation)
        print(json.dumps(report, indent=2, allow_nan=False))
        return 0 if report["ready"] else 2
    if args.command == "forecast":
        print(json.dumps(infer_artifact(json.loads(args.model.read_text()), args.days),
                         indent=2, allow_nan=False))
        return 0
    run_colab(args.data, args.provenance, args.calendar, args.output, parse_time(args.issue))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, RuntimeError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(2)
