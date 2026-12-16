#!/usr/bin/env python3
"""Analyze held-out, two-coordinate TCC_BUSY symbols at the whole-run level."""

from __future__ import annotations

import argparse
import csv
import json
import random
import statistics
from pathlib import Path


LANE_VECTOR_SLOTS = {"lane0": 26, "lane1": 17}
PROFILER_PERMISSION_WARNING = "could not be locked for profiling due to lack of permissions"


def median(values: list[float]) -> float | None:
    return statistics.median(values) if values else None


def bootstrap_median_ci(values: list[float], seed: int,
                        iterations: int = 10000) -> tuple[float | None, float | None]:
    if not values:
        return None, None
    rng = random.Random(seed)
    estimates = sorted(statistics.median(rng.choices(values, k=len(values)))
                       for _ in range(iterations))
    return (estimates[int(0.025 * iterations)],
            estimates[min(iterations - 1, int(0.975 * iterations))])


def read_csv(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as stream:
        return list(csv.DictReader(stream))


def write_csv(path: Path, rows: list[dict], fields: tuple[str, ...] | None = None) -> None:
    if not rows and fields is None:
        return
    fieldnames = fields or tuple(dict.fromkeys(key for row in rows for key in row))
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=fieldnames,
                                extrasaction="ignore", lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def read_vectors(path: Path) -> tuple[
        dict[int, list[tuple[int, int, float]]],
        list[tuple[int, int, float]], int]:
    samples: dict[int, dict[int, tuple[int, float]]] = {}
    with path.open(newline="", encoding="utf-8") as stream:
        for row in csv.DictReader(stream):
            if row["counter"] != "TCC_BUSY":
                continue
            sample = int(row["sample"])
            dimension = row["dimensions"]
            vector_prefix = "VECTOR_SLOT="
            if dimension.startswith(vector_prefix):
                vector_slot = int(dimension[len(vector_prefix):].split(";", 1)[0])
            else:
                # The SDK dimension-position query has returned the same value
                # for every vector row on this setup; legacy analyses therefore
                # key by returned-array index, not by that query result.
                vector_slot = int(row["record_index"])
            value = float(row["value"])
            epoch_ns = int(row["epoch_ns"])
            samples.setdefault(sample, {})[vector_slot] = (epoch_ns, value)
    indices = {sample: set(values) for sample, values in samples.items()}
    full = set(range(32))
    partial_samples = sum(index_set != full for index_set in indices.values())
    by_vector_slot: dict[int, list[tuple[int, int, float]]] = {
        vector_slot: [] for vector_slot in range(32)
    }
    aggregate_records: list[tuple[int, int, float]] = []
    for sample in sorted(samples):
        vector_values = samples[sample]
        if set(vector_values) == full:
            epochs = {epoch_ns for epoch_ns, _ in vector_values.values()}
            if len(epochs) == 1:
                aggregate_records.append((
                    sample, next(iter(epochs)),
                    sum(value for _, value in vector_values.values())))
        for vector_slot, (epoch_ns, value) in samples[sample].items():
            by_vector_slot.setdefault(vector_slot, []).append((sample, epoch_ns, value))
    return by_vector_slot, aggregate_records, partial_samples


def slot_rate(records: list[tuple[int, int, float]], lower_ns: int,
              upper_ns: int) -> tuple[float | None, int, float, int]:
    selected: list[tuple[float, float]] = []
    resets = 0
    ordered = sorted(records)
    for previous, current in zip(ordered, ordered[1:]):
        _, previous_ns, previous_value = previous
        _, current_ns, current_value = current
        if previous_ns < lower_ns or current_ns > upper_ns or current_ns <= previous_ns:
            continue
        delta = current_value - previous_value
        if delta < 0:
            resets += 1
            continue
        selected.append((delta, (current_ns - previous_ns) / 1e9))
    observed_seconds = sum(span for _, span in selected)
    if len(selected) < 2 or observed_seconds <= 0:
        return None, len(selected), observed_seconds, resets
    return sum(delta for delta, _ in selected) / observed_seconds, len(selected), observed_seconds, resets


def collect_slots(root: Path) -> tuple[list[dict], list[dict]]:
    slots: list[dict] = []
    quality: list[dict] = []
    plan = json.loads((root / "plan.json").read_text(encoding="utf-8"))
    timing_tolerance_us = float(plan.get("max_slot_lateness_us", 1000.0))
    for run_dir in sorted(path for path in root.iterdir() if path.is_dir()):
        complete_path = run_dir / "complete.json"
        if not complete_path.is_file():
            continue
        metadata = json.loads(complete_path.read_text(encoding="utf-8"))
        if metadata.get("status") != "complete":
            continue
        schedule = read_csv(run_dir / "schedule.csv")
        vectors, aggregate_records, partial = read_vectors(run_dir / "samples.csv")
        monitor_log = run_dir / "monitor.log"
        profiler_permission_warning = (
            monitor_log.is_file() and
            PROFILER_PERMISSION_WARNING in monitor_log.read_text(
                encoding="utf-8", errors="replace"))
        start_ns = int(float(metadata["start_epoch"]) * 1e9)
        victim_rows = read_csv(run_dir / "victim.csv")
        begin_drifts_us = []
        lateness_us = []
        for index, victim_row in enumerate(victim_rows):
            duration_ns = int(float(schedule[index]["seconds"]) * 1e9)
            expected_begin_ns = start_ns + index * duration_ns
            begin_drifts_us.append(
                (int(victim_row["begin_epoch_ns"]) - expected_begin_ns) / 1000.0)
            lateness_us.append(float(victim_row["slot_lateness_us"]))
        max_abs_begin_drift_us = max((abs(value) for value in begin_drifts_us), default=float("inf"))
        max_slot_lateness_us = max(lateness_us, default=float("inf"))
        timing_valid = (max_abs_begin_drift_us <= timing_tolerance_us and
                        max_slot_lateness_us <= timing_tolerance_us)
        reset_count = 0
        for index, slot in enumerate(schedule):
            duration_ns = int(float(slot["seconds"]) * 1e9)
            begin_ns = start_ns + index * duration_ns
            lower_ns = begin_ns + duration_ns // 5
            upper_ns = begin_ns + 4 * duration_ns // 5
            lane_features = {}
            lane_intervals = {}
            for lane, vector_slot in LANE_VECTOR_SLOTS.items():
                feature, count, span, resets = slot_rate(
                    vectors.get(vector_slot, []), lower_ns, upper_ns)
                lane_features[lane] = feature
                lane_intervals[lane] = count
                reset_count += resets
            aggregate_feature, aggregate_interval_count, _, aggregate_resets = slot_rate(
                aggregate_records, lower_ns, upper_ns)
            reset_count += aggregate_resets
            slots.append({
                "run_id": run_dir.name,
                "group": metadata["group"],
                "slot": index,
                "symbol": slot["symbol"],
                "lane0_label": int(slot["symbol"][0]),
                "lane1_label": int(slot["symbol"][1]),
                "lane0_vector_slot": LANE_VECTOR_SLOTS["lane0"],
                "lane1_vector_slot": LANE_VECTOR_SLOTS["lane1"],
                "lane0_busy_delta_per_s": lane_features["lane0"],
                "lane1_busy_delta_per_s": lane_features["lane1"],
                "aggregate_busy_delta_per_s": aggregate_feature,
                "lane0_intervals": lane_intervals["lane0"],
                "lane1_intervals": lane_intervals["lane1"],
                "aggregate_intervals": aggregate_interval_count,
                "lane0_prediction": "",
                "lane1_prediction": "",
                "symbol_prediction": "",
                "lane0_correct": "",
                "lane1_correct": "",
                "symbol_correct": "",
                "active_count_prediction": "",
                "active_count_correct": "",
                "timing_valid": timing_valid,
            })
        quality.append({
            "run_id": run_dir.name,
            "group": metadata["group"],
            "sample_vectors": len({sample for values in vectors.values()
                                    for sample, _, _ in values}),
            "complete_32_record_samples": len(aggregate_records),
            "partial_vectors": partial,
            "target_vector_slots_present": all(
                bool(vectors.get(LANE_VECTOR_SLOTS[lane])) for lane in LANE_VECTOR_SLOTS),
            "counter_negative_resets": reset_count,
            "profiler_permission_warning": profiler_permission_warning,
            "max_abs_slot_begin_drift_us": max_abs_begin_drift_us,
            "max_slot_lateness_us": max_slot_lateness_us,
            "timing_tolerance_us": timing_tolerance_us,
            "timing_valid": timing_valid,
            "valid_lane0_slots": sum(row["lane0_busy_delta_per_s"] is not None
                                      for row in slots if row["run_id"] == run_dir.name),
            "valid_lane1_slots": sum(row["lane1_busy_delta_per_s"] is not None
                                      for row in slots if row["run_id"] == run_dir.name),
            "valid_aggregate_slots": sum(row["aggregate_busy_delta_per_s"] is not None
                                          for row in slots if row["run_id"] == run_dir.name),
        })
    return slots, quality


def fit_threshold(rows: list[dict], lane: str,
                  other_lane_fixed_zero: bool = False) -> dict:
    field = f"{lane}_busy_delta_per_s"
    label_field = f"{lane}_label"
    other_lane = "lane1" if lane == "lane0" else "lane0"
    by_run: dict[str, dict[int, list[float]]] = {}
    for row in rows:
        if (row["group"] != "target_train" or row[field] is None or
                not row["timing_valid"]):
            continue
        if other_lane_fixed_zero and int(row[f"{other_lane}_label"]) != 0:
            continue
        by_run.setdefault(row["run_id"], {0: [], 1: []})[
            int(row[label_field])].append(float(row[field]))
    run_medians = {
        bit: [statistics.median(values[bit]) for values in by_run.values()
              if values[bit]] for bit in (0, 1)
    }
    center0, center1 = median(run_medians[0]), median(run_medians[1])
    if center0 is None or center1 is None or center0 == center1:
        raise ValueError(f"cannot fit {lane}: training class medians are missing or equal")
    return {
        "lane": lane,
        "vector_slot": LANE_VECTOR_SLOTS[lane],
        "train_runs_per_class": {"0": len(run_medians[0]), "1": len(run_medians[1])},
        "run_level_medians": {"0": run_medians[0], "1": run_medians[1]},
        "class_median": {"0": center0, "1": center1},
        "threshold": (center0 + center1) / 2.0,
        "active_is_higher": center1 > center0,
        "fitted_from": "target_train only",
        "other_lane_fixed_zero": other_lane_fixed_zero,
    }


def fit_active_count_thresholds(rows: list[dict]) -> dict:
    """Fit 0/1/2-active-lane thresholds from training whole-run medians only."""
    by_run: dict[str, dict[int, list[float]]] = {}
    for row in rows:
        value = row["aggregate_busy_delta_per_s"]
        if row["group"] != "target_train" or value is None or not row["timing_valid"]:
            continue
        count = int(row["symbol"].count("1"))
        by_run.setdefault(row["run_id"], {0: [], 1: [], 2: []})[count].append(float(value))
    run_medians = {
        count: [statistics.median(values[count]) for values in by_run.values()
                if values[count]]
        for count in (0, 1, 2)
    }
    centers = {count: median(run_medians[count]) for count in (0, 1, 2)}
    if any(value is None for value in centers.values()):
        raise ValueError("cannot fit activity-count thresholds: a training class is missing")
    if not (centers[0] < centers[1] < centers[2]):
        raise ValueError(f"activity-count training centers are not increasing: {centers}")
    return {
        "class_median": {str(count): centers[count] for count in (0, 1, 2)},
        "run_level_medians": {str(count): run_medians[count] for count in (0, 1, 2)},
        "thresholds": [(centers[0] + centers[1]) / 2.0,
                       (centers[1] + centers[2]) / 2.0],
        "train_runs_per_class": {str(count): len(run_medians[count])
                                 for count in (0, 1, 2)},
        "fitted_from": "target_train only; median within each complete run, then median across runs",
        "feature": "sum of TCC_BUSY values across 32 complete VECTOR_SLOT records, delta per second",
    }


def summarize_active_count_runs(rows: list[dict]) -> list[dict]:
    by_run: dict[str, list[dict]] = {}
    for row in rows:
        by_run.setdefault(row["run_id"], []).append(row)
    summaries = []
    for run_id, run_rows in sorted(by_run.items()):
        valid = [row for row in run_rows if row["active_count_correct"] != ""]
        recalls = {}
        for count in (0, 1, 2):
            class_rows = [row for row in valid
                          if int(row["symbol"].count("1")) == count]
            recalls[str(count)] = (
                sum(int(row["active_count_correct"]) == 1 for row in class_rows) /
                len(class_rows) if class_rows else None)
        present_recalls = [value for value in recalls.values() if value is not None]
        summaries.append({
            "run_id": run_id,
            "group": run_rows[0]["group"],
            "valid_slots": len(valid),
            "accuracy": (sum(int(row["active_count_correct"]) == 1 for row in valid) /
                         len(valid) if valid else None),
            "balanced_accuracy": (sum(present_recalls) / len(present_recalls)
                                  if present_recalls else None),
            "recall_count_0": recalls["0"],
            "recall_count_1": recalls["1"],
            "recall_count_2": recalls["2"],
        })
    return summaries


def summarize_active_count_effects(rows: list[dict]) -> list[dict]:
    """Describe label-conditioned within-run levels; this is not a decoder metric."""
    by_run: dict[str, list[dict]] = {}
    for row in rows:
        by_run.setdefault(row["run_id"], []).append(row)
    summaries = []
    for run_id, run_rows in sorted(by_run.items()):
        values = {
            count: [float(row["aggregate_busy_delta_per_s"])
                    for row in run_rows
                    if row["aggregate_busy_delta_per_s"] is not None and
                    int(row["symbol"].count("1")) == count]
            for count in (0, 1, 2)
        }
        centers = {count: median(values[count]) for count in (0, 1, 2)}
        low, middle, high = centers[0], centers[1], centers[2]
        delta_1_minus_0 = middle - low if low is not None and middle is not None else None
        delta_2_minus_1 = high - middle if middle is not None and high is not None else None
        summaries.append({
            "run_id": run_id,
            "group": run_rows[0]["group"],
            "valid_count_0_slots": len(values[0]),
            "valid_count_1_slots": len(values[1]),
            "valid_count_2_slots": len(values[2]),
            "median_count_0": low,
            "median_count_1": middle,
            "median_count_2": high,
            "delta_count_1_minus_0": delta_1_minus_0,
            "delta_count_2_minus_1": delta_2_minus_1,
            "strictly_monotonic": (low < middle < high
                                   if low is not None and middle is not None and high is not None
                                   else None),
        })
    return summaries


def summarize_runs(rows: list[dict]) -> list[dict]:
    by_run: dict[str, list[dict]] = {}
    for row in rows:
        by_run.setdefault(row["run_id"], []).append(row)
    summary = []
    for run_id, run_rows in sorted(by_run.items()):
        valid0 = [row for row in run_rows if row["lane0_correct"] != ""]
        valid1 = [row for row in run_rows if row["lane1_correct"] != ""]
        valid_both = [row for row in run_rows if row["symbol_correct"] != ""]
        errors0 = sum(int(row["lane0_correct"]) == 0 for row in valid0)
        errors1 = sum(int(row["lane1_correct"]) == 0 for row in valid1)
        errors_symbol = sum(int(row["symbol_correct"]) == 0 for row in valid_both)
        summary.append({
            "run_id": run_id,
            "group": run_rows[0]["group"],
            "timing_valid": run_rows[0]["timing_valid"],
            "valid_lane0_slots": len(valid0),
            "lane0_errors": errors0,
            "lane0_BER": errors0 / len(valid0) if valid0 else None,
            "valid_lane1_slots": len(valid1),
            "lane1_errors": errors1,
            "lane1_BER": errors1 / len(valid1) if valid1 else None,
            "valid_symbol_slots": len(valid_both),
            "symbol_errors": errors_symbol,
            "symbol_error_rate": errors_symbol / len(valid_both) if valid_both else None,
            "exact_two_bit_accuracy": (sum(int(row["symbol_correct"]) == 1 for row in valid_both) /
                                       len(valid_both) if valid_both else None),
            "lane0_feature_median": median([float(row["lane0_busy_delta_per_s"])
                                             for row in run_rows
                                             if row["lane0_busy_delta_per_s"] is not None]),
            "lane1_feature_median": median([float(row["lane1_busy_delta_per_s"])
                                             for row in run_rows
                                             if row["lane1_busy_delta_per_s"] is not None]),
        })
    return summary


def symbol_features(rows: list[dict]) -> list[dict]:
    grouped: dict[tuple[str, str], list[dict]] = {}
    for row in rows:
        grouped.setdefault((row["group"], row["symbol"]), []).append(row)
    out = []
    for (group, symbol), subset in sorted(grouped.items()):
        out.append({
            "group": group,
            "symbol": symbol,
            "slots": len(subset),
            "lane0_feature_median": median([
                float(row["lane0_busy_delta_per_s"]) for row in subset
                if row["lane0_busy_delta_per_s"] is not None]),
            "lane1_feature_median": median([
                float(row["lane1_busy_delta_per_s"]) for row in subset
                if row["lane1_busy_delta_per_s"] is not None]),
            "aggregate_feature_median": median([
                float(row["aggregate_busy_delta_per_s"]) for row in subset
                if row["aggregate_busy_delta_per_s"] is not None]),
        })
    return out


def isolated_lane_summary(rows: list[dict], lane: str,
                          threshold_info: dict) -> list[dict]:
    field = f"{lane}_busy_delta_per_s"
    label_field = f"{lane}_label"
    other_lane = "lane1" if lane == "lane0" else "lane0"
    grouped: dict[str, list[dict]] = {}
    for row in rows:
        if (row["timing_valid"] and int(row[f"{other_lane}_label"]) == 0 and
                row[field] is not None):
            grouped.setdefault(row["run_id"], []).append(row)
    summaries = []
    for run_id, subset in sorted(grouped.items()):
        errors = 0
        for row in subset:
            active = (float(row[field]) > float(threshold_info["threshold"])
                      if threshold_info["active_is_higher"] else
                      float(row[field]) < float(threshold_info["threshold"]))
            errors += int(bool(active) != bool(int(row[label_field])))
        summaries.append({
            "run_id": run_id,
            "group": subset[0]["group"],
            "lane": lane,
            "other_lane_fixed": 0,
            "valid_slots": len(subset),
            "errors": errors,
            "BER": errors / len(subset) if subset else None,
        })
    return summaries


def lane_effects(rows: list[dict]) -> list[dict]:
    by_run: dict[str, list[dict]] = {}
    for row in rows:
        if row["group"] != "target_test" or not row["timing_valid"]:
            continue
        by_run.setdefault(row["run_id"], []).append(row)
    effects = []
    for run_id, run_rows in sorted(by_run.items()):
        for lane, own, other in (("lane0", 0, 1), ("lane1", 1, 0)):
            feature = f"{lane}_busy_delta_per_s"
            label = f"{lane}_label"
            for other_bit in (0, 1):
                low = [float(row[feature]) for row in run_rows
                       if row[feature] is not None and int(row[label]) == 0 and
                       int(row[f"lane{other}_label"]) == other_bit]
                high = [float(row[feature]) for row in run_rows
                        if row[feature] is not None and int(row[label]) == 1 and
                        int(row[f"lane{other}_label"]) == other_bit]
                effects.append({
                    "run_id": run_id, "lane": lane,
                    "other_lane_bit": other_bit,
                    "median_feature_bit0": median(low),
                    "median_feature_bit1": median(high),
                    "active_minus_idle": (median(high) - median(low)
                                          if low and high else None),
                })
    return effects


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("campaign_dir", type=Path)
    args = parser.parse_args()
    root = args.campaign_dir.resolve()
    if not root.is_dir():
        parser.error(f"campaign directory does not exist: {root}")

    rows, quality = collect_slots(root)
    write_csv(root / "run_quality.csv", quality)
    all_valid_runs = {item["run_id"] for item in quality if item["timing_valid"]}
    valid_rows = [row for row in rows if row["run_id"] in all_valid_runs]
    try:
        thresholds = {lane: fit_threshold(rows, lane)
                      for lane in ("lane0", "lane1")}
        isolated_thresholds = {
            lane: fit_threshold(rows, lane, other_lane_fixed_zero=True)
            for lane in ("lane0", "lane1")
        }
        active_count_thresholds = fit_active_count_thresholds(rows)
    except ValueError as exc:
        (root / "analysis_failed.json").write_text(
            json.dumps({"error": str(exc)}, indent=2) + "\n", encoding="utf-8")
        invalid = [item for item in quality if not item["timing_valid"]]
        report = [
            "# Two-lane TCC_BUSY analysis not valid",
            "",
            f"Cannot fit frozen lane thresholds from timing-valid training runs: {exc}",
            f"Timing rule: absolute slot-start drift and slot-end lateness must each be <= {quality[0]['timing_tolerance_us'] if quality else 1000} us.",
            f"Runs passing timing checks: {len(all_valid_runs)}/{len(quality)}.",
            "BER and throughput are not reported because timing-invalid runs cannot support per-slot labels.",
            "",
            "Invalid runs:",
            *[f"- {item['run_id']}: begin drift={item['max_abs_slot_begin_drift_us']:.3f} us, lateness={item['max_slot_lateness_us']:.3f} us"
              for item in invalid],
        ]
        (root / "analysis.txt").write_text("\n".join(report) + "\n", encoding="utf-8")
        print(f"ANALYSIS_FAILED: {exc}")
        return 1

    for row in rows:
        predictions = []
        for lane in ("lane0", "lane1"):
            value = row[f"{lane}_busy_delta_per_s"]
            if value is None or not row["timing_valid"]:
                row[f"{lane}_prediction"] = ""
                row[f"{lane}_correct"] = ""
                predictions.append(None)
                continue
            info = thresholds[lane]
            active = (float(value) > float(info["threshold"]) if info["active_is_higher"]
                      else float(value) < float(info["threshold"]))
            prediction = int(active)
            truth = int(row[f"{lane}_label"])
            row[f"{lane}_prediction"] = prediction
            row[f"{lane}_correct"] = int(prediction == truth)
            predictions.append(prediction)
        if None in predictions:
            row["symbol_prediction"] = ""
            row["symbol_correct"] = ""
        else:
            predicted_symbol = "".join(str(bit) for bit in predictions)
            row["symbol_prediction"] = predicted_symbol
            row["symbol_correct"] = int(predicted_symbol == row["symbol"])
        aggregate_value = row["aggregate_busy_delta_per_s"]
        if aggregate_value is None or not row["timing_valid"]:
            row["active_count_prediction"] = ""
            row["active_count_correct"] = ""
        else:
            lower, upper = active_count_thresholds["thresholds"]
            value = float(aggregate_value)
            prediction = 0 if value < lower else 1 if value < upper else 2
            truth = int(row["symbol"].count("1"))
            row["active_count_prediction"] = prediction
            row["active_count_correct"] = int(prediction == truth)

    run_rows = summarize_runs(valid_rows)
    active_count_runs = summarize_active_count_runs(valid_rows)
    active_count_effects = summarize_active_count_effects(valid_rows)
    effects = lane_effects(valid_rows)
    sym_features = symbol_features(valid_rows)
    isolated_rows = [summary for lane in ("lane0", "lane1")
                     for summary in isolated_lane_summary(
                         rows, lane, isolated_thresholds[lane])]
    write_csv(root / "lane_slot_features.csv", rows)
    write_csv(root / "run_summary.csv", run_rows)
    write_csv(root / "activity_count_run_summary.csv", active_count_runs)
    write_csv(root / "activity_count_within_run_effects.csv", active_count_effects)
    write_csv(root / "isolated_lane_summary.csv", isolated_rows)
    write_csv(root / "symbol_feature_summary.csv", sym_features)
    write_csv(root / "within_run_lane_effects.csv", effects)
    (root / "frozen_lane_thresholds.json").write_text(
        json.dumps(thresholds, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    (root / "frozen_isolated_lane_thresholds.json").write_text(
        json.dumps(isolated_thresholds, indent=2, sort_keys=True) + "\n",
        encoding="utf-8")
    (root / "frozen_activity_count_thresholds.json").write_text(
        json.dumps(active_count_thresholds, indent=2, sort_keys=True) + "\n",
        encoding="utf-8")

    lines = [
        "# Two-lane TCC_BUSY feasibility analysis",
        "",
        "Each lane is decoded from one previously selected sampler vector slot: lane0=26 (relative offset 0), lane1=17 (relative offset 256 B). Vector slots are empirical return-array positions, not verified DIMENSION_INSTANCE positions or physical TCC IDs.",
        "The observer is a separate process and receives no schedule path or symbol labels. The victim uses a separate HIP allocation and sends balanced synthetic 00/01/10/11 symbols.",
        "Thresholds are fitted separately per lane using target_train whole-run class medians only; target_test and sham labels are held out from fitting.",
        "Independent unit: complete run. Slots and counter samples are nested observations.",
        "Each slot feature is the positive TCC_BUSY counter delta per second over the central 60% of the slot, requiring at least two complete sample intervals.",
        f"Timing validity requires absolute slot-start drift and slot-end lateness <= {quality[0]['timing_tolerance_us'] if quality else 1000:.0f} us; runs failing this rule are excluded as a whole.",
        f"Timing-valid runs: {len(all_valid_runs)}/{len(quality)}.",
        f"Profiler permission warnings: {sum(bool(item['profiler_permission_warning']) for item in quality)}/{len(quality)}.",
        "The warning states that the profiler could not obtain the PMC profiling lock with the current permissions and that readings may be inaccurate/system counter collection degraded. It is a measurement caveat: it does not mean no readings were collected and does not by itself invalidate observed effects. Treat results as provisional and weigh target versus sham and repeatability controls.",
        "",
        "## Frozen thresholds",
        "",
    ]
    for lane in ("lane0", "lane1"):
        info = thresholds[lane]
        lines.append(
            f"- {lane} vector slot {info['vector_slot']}: threshold={info['threshold']:.6f}, active_is_higher={info['active_is_higher']}, training run medians={info['class_median']}.")

    lines.extend(["", "## Aggregate activity-count decoding", "",
                  "This exploratory decoder sums all 32 complete TCC_BUSY VECTOR_SLOT records in each sample, then computes the positive interval delta per second over each slot's central 60%. It classifies the number of active synthetic addresses (0, 1, or 2); 01 and 10 intentionally map to the same class.",
                  "Thresholds use target_train only: first take each class median within each complete run, then the median across training runs. target_test is held out; sham is a negative control.",
                  f"Training class centers={active_count_thresholds['class_median']}; thresholds={active_count_thresholds['thresholds']}.",
                  "This is a sum across sampler return-array positions; it does not establish that positions are distinct physical TCCs or identify which address lane is active."])
    for group in ("target_train", "target_test", "sham"):
        subset = [row for row in active_count_runs if row["group"] == group]
        effect_subset = [row for row in active_count_effects
                         if row["group"] == group and
                         row["delta_count_1_minus_0"] is not None and
                         row["delta_count_2_minus_1"] is not None]
        all_group_runs = sum(item["group"] == group for item in quality)
        accuracies = [float(row["accuracy"]) for row in subset if row["accuracy"] is not None]
        balanced = [float(row["balanced_accuracy"]) for row in subset
                    if row["balanced_accuracy"] is not None]
        acc_ci = bootstrap_median_ci(accuracies, 20261226 + len(group))
        ba_ci = bootstrap_median_ci(balanced, 20261227 + len(group))
        delta_1_0 = [float(row["delta_count_1_minus_0"]) for row in effect_subset]
        delta_2_1 = [float(row["delta_count_2_minus_1"]) for row in effect_subset]
        delta_1_0_ci = bootstrap_median_ci(delta_1_0, 20261228 + len(group))
        delta_2_1_ci = bootstrap_median_ci(delta_2_1, 20261229 + len(group))
        monotonic = sum(row["strictly_monotonic"] is True for row in effect_subset)
        delta_1_0_median = median(delta_1_0)
        delta_2_1_median = median(delta_2_1)
        delta_1_0_text = (f"{delta_1_0_median / 1e6:.3f}"
                           if delta_1_0_median is not None else "NA")
        delta_2_1_text = (f"{delta_2_1_median / 1e6:.3f}"
                           if delta_2_1_median is not None else "NA")
        lines.append(
            f"- {group}: timing-valid runs={len(subset)}/{all_group_runs}, median run accuracy={median(accuracies)} CI95={acc_ci}, median run balanced accuracy={median(balanced)} CI95={ba_ci}.")
        lines.append(
            f"  - Label-aware within-run diagnostic (not a decoder score): strictly increasing class medians in {monotonic}/{len(effect_subset)} runs; median delta 1-minus-0={delta_1_0_text} M/s CI95=[{delta_1_0_ci[0] / 1e6 if delta_1_0_ci[0] is not None else None}, {delta_1_0_ci[1] / 1e6 if delta_1_0_ci[1] is not None else None}], median delta 2-minus-1={delta_2_1_text} M/s CI95=[{delta_2_1_ci[0] / 1e6 if delta_2_1_ci[0] is not None else None}, {delta_2_1_ci[1] / 1e6 if delta_2_1_ci[1] is not None else None}].")
        for item in subset:
            lines.append(
                f"  - {item['run_id']}: valid slots={item['valid_slots']}, accuracy={item['accuracy']}, balanced accuracy={item['balanced_accuracy']}, recalls(0/1/2)={item['recall_count_0']}/{item['recall_count_1']}/{item['recall_count_2']}")
    lines.extend(["", "## Performance by split", "",
                  "target_train is a fit diagnostic because its labels were used to select thresholds; only target_test is held out. sham is a negative control."])
    for group in ("target_train", "target_test", "sham"):
        subset = [row for row in run_rows if row["group"] == group]
        all_group_runs = sum(item["group"] == group for item in quality)
        lane0_bers = [float(row["lane0_BER"]) for row in subset if row["lane0_BER"] is not None]
        lane1_bers = [float(row["lane1_BER"]) for row in subset if row["lane1_BER"] is not None]
        symbol_errors = [float(row["symbol_error_rate"]) for row in subset
                         if row["symbol_error_rate"] is not None]
        exact = [float(row["exact_two_bit_accuracy"]) for row in subset
                 if row["exact_two_bit_accuracy"] is not None]
        ci0 = bootstrap_median_ci(lane0_bers, 20261220 + len(group))
        ci1 = bootstrap_median_ci(lane1_bers, 20261221 + len(group))
        cis = bootstrap_median_ci(symbol_errors, 20261222 + len(group))
        lines.append(
            f"- {group}: timing-valid runs={len(subset)}/{all_group_runs}, median lane0 BER={median(lane0_bers)} CI95={ci0}, median lane1 BER={median(lane1_bers)} CI95={ci1}, median two-bit symbol error={median(symbol_errors)} CI95={cis}, median exact-symbol accuracy={median(exact)}.")
        for row in subset:
            lines.append(
                f"  - {row['run_id']}: valid lane slots={row['valid_lane0_slots']}/{row['valid_lane1_slots']}, BER={row['lane0_BER']}/{row['lane1_BER']}, symbol error={row['symbol_error_rate']}, exact accuracy={row['exact_two_bit_accuracy']}")

    lines.extend(["", "## Isolated-lane decoding (other lane fixed at 0)", "",
                  "This secondary analysis fits a separate threshold using only target_train slots where the other address lane is idle. It tests one sender address at a time and does not demonstrate simultaneous two-lane transmission."])
    for lane in ("lane0", "lane1"):
        info = isolated_thresholds[lane]
        lines.append(
            f"- {lane} (vector slot {info['vector_slot']}): isolated threshold={info['threshold']:.6f}, active_is_higher={info['active_is_higher']}; training class centers={info['class_median']}.")
        for group in ("target_train", "target_test", "sham"):
            subset = [row for row in isolated_rows
                      if row["lane"] == lane and row["group"] == group]
            bers = [float(row["BER"]) for row in subset if row["BER"] is not None]
            ci = bootstrap_median_ci(bers, 20261223 + len(group) + len(lane))
            lines.append(
                f"  - {group}: timing-valid runs={len(subset)}, median run BER={median(bers)}, run-bootstrap 95% CI={ci}; per-run={[(row['run_id'], row['BER']) for row in subset]}")

    test_runs = [row for row in run_rows if row["group"] == "target_test"]
    correct_bits = sum(
        (int(row["valid_lane0_slots"]) - int(row["lane0_errors"])) +
        (int(row["valid_lane1_slots"]) - int(row["lane1_errors"]))
        for row in test_runs)
    valid_bits = sum(int(row["valid_lane0_slots"]) + int(row["valid_lane1_slots"])
                     for row in test_runs)
    slot_ms = float(json.loads((root / "plan.json").read_text(encoding="utf-8"))["slot_ms"])
    gross_rate = 2.0 / (slot_ms / 1000.0)
    lines.extend([
        "",
        "## Rate interpretation",
        "",
        f"The nominal input rate is {gross_rate:.1f} uncoded bits/s (two bits per {slot_ms:g} ms symbol). This is only the offered rate; do not treat it as usable goodput unless held-out decoding clearly beats sham.",
        f"Descriptive bit decisions={correct_bits}/{valid_bits}; target_test complete runs={len(test_runs)}. Slots are nested within runs and are not independent samples.",
        "",
        "## Limits and reading the pilot",
        "",
        "A result supports two separately decodable synthetic lanes only if both target_test BERs are clearly below the sham BERs and the two-bit symbol error is low across independent runs. A strong aggregate signal alone is insufficient.",
        "When all held-out run BERs are identical (for example, all zero), a run-bootstrap interval is degenerate; it does not establish a zero population BER.",
        "Sham should be near chance: lane BER about 0.5 and exact two-bit accuracy about 0.25. Strong sham decoding indicates schedule leakage, temporal drift, or analysis error.",
        "The experiment tests vector slots 26 and 17 from a prior empirical address map. It neither validates all 32 physical TCCs nor proves vector-slot-to-TCC identity.",
        "The victim and observer share a Unix account, slot boundaries are harness-aligned, and the traffic is synthetic. No real secret is recovered.",
        "",
    ])
    (root / "analysis.txt").write_text("\n".join(lines), encoding="utf-8")
    print(root / "analysis.txt")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
