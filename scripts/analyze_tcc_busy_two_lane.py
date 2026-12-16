#!/usr/bin/env python3
"""Analyze held-out, two-coordinate TCC_BUSY symbols at the whole-run level."""

from __future__ import annotations

import argparse
import bisect
import csv
import json
import random
import statistics
from pathlib import Path


LANE_VECTOR_SLOTS = {"lane0": 26, "lane1": 17}
SYMBOLS = ("00", "01", "10", "11")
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


def read_allocation_base(path: Path) -> str:
    if not path.is_file():
        return ""
    for token in path.read_text(encoding="utf-8", errors="replace").split():
        if token.startswith("allocation_base="):
            return token.split("=", 1)[1]
    return ""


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
              upper_ns: int, timestamps: list[int] | None = None
              ) -> tuple[float | None, int, float, int]:
    selected: list[tuple[float, float]] = []
    resets = 0
    ordered = records if timestamps is not None else sorted(records)
    if timestamps is None:
        timestamps = [record[1] for record in ordered]
    begin = bisect.bisect_left(timestamps, lower_ns)
    end = bisect.bisect_right(timestamps, upper_ns)
    for previous, current in zip(ordered[begin:end], ordered[begin + 1:end]):
        _, previous_ns, previous_value = previous
        _, current_ns, current_value = current
        if current_ns <= previous_ns:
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


def collect_slots(root: Path) -> tuple[list[dict], list[dict], list[dict]]:
    slots: list[dict] = []
    quality: list[dict] = []
    counter_position_rows: list[dict] = []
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
        allocation_base = read_allocation_base(run_dir / "victim.log")
        vector_timestamps = {
            vector_slot: [record[1] for record in records]
            for vector_slot, records in vectors.items()
        }
        aggregate_timestamps = [record[1] for record in aggregate_records]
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
            phase = slot.get("phase", "all")
            begin_ns = start_ns + index * duration_ns
            lower_ns = begin_ns + duration_ns // 5
            upper_ns = begin_ns + 4 * duration_ns // 5
            vector_features = {}
            for vector_slot in range(32):
                records = vectors.get(vector_slot, [])
                feature, count, span, resets = slot_rate(
                    records, lower_ns, upper_ns,
                    vector_timestamps.get(vector_slot, []))
                vector_features[vector_slot] = (feature, count)
                reset_count += resets
                counter_position_rows.append({
                    "run_id": run_dir.name,
                    "group": metadata["group"],
                    "allocation_base": allocation_base,
                    "slot": index,
                    "phase": phase,
                    "symbol": slot["symbol"],
                    "lane0_label": int(slot["symbol"][0]),
                    "lane1_label": int(slot["symbol"][1]),
                    "active_address_count": int(slot["symbol"].count("1")),
                    "counter_position": vector_slot,
                    "busy_delta_per_s": feature,
                    "intervals": count,
                    "timing_valid": timing_valid,
                })
            lane_features = {
                lane: vector_features[vector_slot][0]
                for lane, vector_slot in LANE_VECTOR_SLOTS.items()
            }
            lane_intervals = {
                lane: vector_features[vector_slot][1]
                for lane, vector_slot in LANE_VECTOR_SLOTS.items()
            }
            aggregate_feature, aggregate_interval_count, _, aggregate_resets = slot_rate(
                aggregate_records, lower_ns, upper_ns, aggregate_timestamps)
            reset_count += aggregate_resets
            slots.append({
                "run_id": run_dir.name,
                "group": metadata["group"],
                "slot": index,
                "phase": phase,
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
            "allocation_base": allocation_base,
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
    return slots, quality, counter_position_rows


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
    if center0 is None or center1 is None:
        counts = {bit: sum(bool(values[bit]) for values in by_run.values())
                  for bit in (0, 1)}
        raise ValueError(
            f"cannot fit {lane}: missing training class feature values "
            f"(runs with bit-0/bit-1 values={counts[0]}/{counts[1]})")
    if center0 == center1:
        raise ValueError(
            f"cannot fit {lane}: training class medians are equal "
            f"({center0}); runs with bit-0/bit-1 values="
            f"{len(run_medians[0])}/{len(run_medians[1])}")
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


def summarize_counter_position_run_effects(rows: list[dict]) -> list[dict]:
    """Compute within-run counter-position contrasts for fixed address stimuli."""
    by_key: dict[tuple[str, str, int, str], list[float]] = {}
    allocation_bases: dict[tuple[str, str], str] = {}
    for row in rows:
        allocation_bases[(row["run_id"], row["group"])] = row.get("allocation_base", "")
        if not row["timing_valid"] or row["busy_delta_per_s"] is None:
            continue
        key = (row["run_id"], row["group"], int(row["counter_position"]),
               row["symbol"])
        by_key.setdefault(key, []).append(float(row["busy_delta_per_s"]))

    run_ids = sorted({(run_id, group) for run_id, group, _, _ in by_key})
    output = []
    for run_id, group in run_ids:
        positions = sorted({position for candidate_run, candidate_group, position, _ in by_key
                            if candidate_run == run_id and candidate_group == group})
        for position in positions:
            centers = {
                symbol: median(by_key.get((run_id, group, position, symbol), []))
                for symbol in SYMBOLS
            }
            if any(value is None for value in centers.values()):
                continue
            output.append({
                "run_id": run_id,
                "group": group,
                "allocation_base": allocation_bases.get((run_id, group), ""),
                "counter_position": position,
                "median_00": centers["00"],
                "median_01": centers["01"],
                "median_10": centers["10"],
                "median_11": centers["11"],
                "valid_00_slots": len(by_key[(run_id, group, position, "00")]),
                "valid_01_slots": len(by_key[(run_id, group, position, "01")]),
                "valid_10_slots": len(by_key[(run_id, group, position, "10")]),
                "valid_11_slots": len(by_key[(run_id, group, position, "11")]),
                "delta_a_only_10_minus_00": centers["10"] - centers["00"],
                "delta_b_only_01_minus_00": centers["01"] - centers["00"],
                "delta_both_11_minus_00": centers["11"] - centers["00"],
                "interaction_11_minus_10_minus_01_plus_00": (
                    centers["11"] - centers["10"] - centers["01"] + centers["00"]),
            })
    return output


def summarize_counter_position_effects(run_effects: list[dict]) -> list[dict]:
    contrasts = {
        "A_only_10_minus_00": "delta_a_only_10_minus_00",
        "B_only_01_minus_00": "delta_b_only_01_minus_00",
        "both_11_minus_00": "delta_both_11_minus_00",
        "interaction": "interaction_11_minus_10_minus_01_plus_00",
    }
    output = []
    for group in ("target_train", "target_test", "sham"):
        for position in range(32):
            subset = [row for row in run_effects
                      if row["group"] == group and
                      int(row["counter_position"]) == position]
            for contrast, field in contrasts.items():
                values = [float(row[field]) for row in subset]
                if not values:
                    continue
                ci = bootstrap_median_ci(
                    values, 20261230 + len(group) + position + len(contrast))
                output.append({
                    "group": group,
                    "counter_position": position,
                    "contrast": contrast,
                    "n_runs": len(values),
                    "median_delta_per_s": median(values),
                    "ci95_low": ci[0],
                    "ci95_high": ci[1],
                    "positive_runs": sum(value > 0 for value in values),
                    "negative_runs": sum(value < 0 for value in values),
                    "zero_runs": sum(value == 0 for value in values),
                })
    return output


def summarize_per_run_counter_mapping(run_effects: list[dict]) -> list[dict]:
    """Expose the dominant returned-vector position separately for each allocation."""
    by_run: dict[tuple[str, str], dict[int, dict]] = {}
    for row in run_effects:
        by_run.setdefault((row["run_id"], row["group"]), {})[
            int(row["counter_position"])] = row

    output = []
    for (run_id, group), positions in sorted(by_run.items()):
        if not positions:
            continue

        def top_two(field: str) -> tuple[dict, dict | None]:
            ranked = sorted(positions.values(),
                            key=lambda row: float(row[field]), reverse=True)
            return ranked[0], ranked[1] if len(ranked) > 1 else None

        a_top, a_second = top_two("delta_a_only_10_minus_00")
        b_top, b_second = top_two("delta_b_only_01_minus_00")
        both_top, _ = top_two("delta_both_11_minus_00")
        a_pos = int(a_top["counter_position"])
        b_pos = int(b_top["counter_position"])
        a_row = positions[a_pos]
        b_row = positions[b_pos]
        output.append({
            "run_id": run_id,
            "group": group,
            "allocation_base": a_top.get("allocation_base", ""),
            "A_peak_position": a_pos,
            "A_peak_delta_per_s": float(a_top["delta_a_only_10_minus_00"]),
            "A_second_position": (int(a_second["counter_position"])
                                  if a_second else ""),
            "A_second_delta_per_s": (float(a_second["delta_a_only_10_minus_00"])
                                     if a_second else ""),
            "A_peak_margin_per_s": (
                float(a_top["delta_a_only_10_minus_00"]) -
                float(a_second["delta_a_only_10_minus_00"]) if a_second else ""),
            "B_peak_position": b_pos,
            "B_peak_delta_per_s": float(b_top["delta_b_only_01_minus_00"]),
            "B_second_position": (int(b_second["counter_position"])
                                  if b_second else ""),
            "B_second_delta_per_s": (float(b_second["delta_b_only_01_minus_00"])
                                     if b_second else ""),
            "B_peak_margin_per_s": (
                float(b_top["delta_b_only_01_minus_00"]) -
                float(b_second["delta_b_only_01_minus_00"]) if b_second else ""),
            "B_minus_A_mod32": (b_pos - a_pos) % 32,
            "A_B_distinct_positions": a_pos != b_pos,
            "both_delta_at_A_per_s": float(a_row["delta_both_11_minus_00"]),
            "both_delta_at_B_per_s": float(b_row["delta_both_11_minus_00"]),
            "interaction_at_A_per_s": float(
                a_row["interaction_11_minus_10_minus_01_plus_00"]),
            "interaction_at_B_per_s": float(
                b_row["interaction_11_minus_10_minus_01_plus_00"]),
            "both_peak_position": int(both_top["counter_position"]),
            "both_peak_delta_per_s": float(both_top["delta_both_11_minus_00"]),
            "both_peak_on_A_or_B": int(both_top["counter_position"]) in (a_pos, b_pos),
        })
    return output


def evaluate_within_run_scan_decoder(rows: list[dict]) -> list[dict]:
    """Calibrate a 32-position decoder on even slots and evaluate odd slots."""
    by_run: dict[tuple[str, str], dict[int, dict]] = {}
    for row in rows:
        if not row["timing_valid"]:
            continue
        key = (row["run_id"], row["group"])
        slot = int(row["slot"])
        item = by_run.setdefault(key, {}).setdefault(slot, {
            "symbol": row["symbol"],
            "lane0_label": int(row["lane0_label"]),
            "lane1_label": int(row["lane1_label"]),
            "features": {},
        })
        if row["busy_delta_per_s"] is not None:
            item["features"][int(row["counter_position"])] = float(
                row["busy_delta_per_s"])

    output = []
    for (run_id, group), slots in sorted(by_run.items()):
        fitted = {}
        for lane in ("lane0", "lane1"):
            label_key = f"{lane}_label"
            other_key = "lane1_label" if lane == "lane0" else "lane0_label"
            centers_by_position = []
            for position in range(32):
                values = {0: [], 1: []}
                for slot_index, item in slots.items():
                    if slot_index % 2 != 0 or item[other_key] != 0:
                        continue
                    feature = item["features"].get(position)
                    if feature is not None:
                        values[item[label_key]].append(feature)
                if len(values[0]) >= 2 and len(values[1]) >= 2:
                    center0 = statistics.median(values[0])
                    center1 = statistics.median(values[1])
                    centers_by_position.append((abs(center1 - center0),
                                                position, center0, center1,
                                                len(values[0]), len(values[1])))
            if not centers_by_position:
                fitted[lane] = None
                continue
            _, position, center0, center1, n0, n1 = max(
                centers_by_position, key=lambda value: (value[0], -value[1]))
            fitted[lane] = {
                "position": position,
                "center0": center0,
                "center1": center1,
                "threshold": (center0 + center1) / 2.0,
                "active_is_higher": center1 > center0,
                "separation": abs(center1 - center0),
                "calibration_n0": n0,
                "calibration_n1": n1,
            }

        result = {"run_id": run_id, "group": group,
                  "calibration_slots": sum(slot % 2 == 0 for slot in slots),
                  "heldout_slots": sum(slot % 2 == 1 for slot in slots)}
        predictions_by_slot: dict[int, dict[str, int]] = {}
        for lane in ("lane0", "lane1"):
            info = fitted[lane]
            label_key = f"{lane}_label"
            if info is None:
                result.update({f"{lane}_position": "",
                               f"{lane}_separation_per_s": "",
                               f"{lane}_calibration_n0": 0,
                               f"{lane}_calibration_n1": 0,
                               f"{lane}_heldout_BER": "",
                               f"{lane}_heldout_slots": 0})
                continue
            errors = 0
            count = 0
            for slot_index, item in slots.items():
                if slot_index % 2 == 0:
                    continue
                feature = item["features"].get(info["position"])
                if feature is None:
                    continue
                prediction = int(feature > info["threshold"] if info[
                    "active_is_higher"] else feature < info["threshold"])
                truth = item[label_key]
                errors += int(prediction != truth)
                count += 1
                predictions_by_slot.setdefault(slot_index, {})[lane] = prediction
            result.update({
                f"{lane}_position": info["position"],
                f"{lane}_separation_per_s": info["separation"],
                f"{lane}_calibration_n0": info["calibration_n0"],
                f"{lane}_calibration_n1": info["calibration_n1"],
                f"{lane}_heldout_BER": errors / count if count else "",
                f"{lane}_heldout_slots": count,
            })
        symbol_errors = 0
        symbol_count = 0
        for slot_index, predictions in predictions_by_slot.items():
            if set(predictions) != {"lane0", "lane1"}:
                continue
            truth = slots[slot_index]["symbol"]
            predicted = f"{predictions['lane0']}{predictions['lane1']}"
            symbol_errors += int(predicted != truth)
            symbol_count += 1
        result["heldout_symbol_accuracy"] = (
            1.0 - symbol_errors / symbol_count if symbol_count else "")
        result["heldout_symbol_slots"] = symbol_count
        output.append(result)
    return output


def within_run_scan_report(rows: list[dict]) -> list[str]:
    lines = [
        "",
        "## Within-run all-32-position two-lane scan",
        "",
        "Each run selects a counter position and threshold per lane from even-numbered slots, using only calibration slots where the other lane is idle; odd-numbered slots are held out. This is per-allocation supervised calibration, not cross-allocation generalization or a blind attack.",
    ]
    for group in ("target_train", "target_test", "sham"):
        subset = [row for row in rows if row["group"] == group]
        lane0 = [float(row["lane0_heldout_BER"]) for row in subset
                 if row["lane0_heldout_BER"] != ""]
        lane1 = [float(row["lane1_heldout_BER"]) for row in subset
                 if row["lane1_heldout_BER"] != ""]
        symbols = [float(row["heldout_symbol_accuracy"]) for row in subset
                   if row["heldout_symbol_accuracy"] != ""]
        if not subset:
            lines.append(f"- {group}: no valid runs")
            continue
        ci0 = bootstrap_median_ci(lane0, 20261241 + len(group))
        ci1 = bootstrap_median_ci(lane1, 20261242 + len(group))
        cis = bootstrap_median_ci(symbols, 20261243 + len(group))
        positions0: dict[int, int] = {}
        positions1: dict[int, int] = {}
        for row in subset:
            if row["lane0_position"] != "":
                position = int(row["lane0_position"])
                positions0[position] = positions0.get(position, 0) + 1
            if row["lane1_position"] != "":
                position = int(row["lane1_position"])
                positions1[position] = positions1.get(position, 0) + 1
        lines.append(
            f"- {group}: runs={len(subset)}, median held-out lane BER={median(lane0)} CI95={ci0} / {median(lane1)} CI95={ci1}; median exact two-bit accuracy={median(symbols)} CI95={cis}; selected positions lane0={dict(sorted(positions0.items()))}, lane1={dict(sorted(positions1.items()))}.")
    return lines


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

    rows, quality, counter_position_rows = collect_slots(root)
    write_csv(root / "run_quality.csv", quality)
    all_valid_runs = {item["run_id"] for item in quality if item["timing_valid"]}
    valid_rows = [row for row in rows if row["run_id"] in all_valid_runs]
    counter_position_run_effects = summarize_counter_position_run_effects(
        counter_position_rows)
    counter_position_effects = summarize_counter_position_effects(
        counter_position_run_effects)
    per_run_counter_mapping = summarize_per_run_counter_mapping(
        counter_position_run_effects)
    within_run_scan = evaluate_within_run_scan_decoder(counter_position_rows)
    write_csv(root / "counter_position_slot_features.csv", counter_position_rows)
    write_csv(root / "counter_position_run_effects.csv", counter_position_run_effects)
    write_csv(root / "counter_position_effect_summary.csv", counter_position_effects)
    write_csv(root / "counter_run_mapping.csv", per_run_counter_mapping)
    write_csv(root / "within_run_scan_decoder.csv", within_run_scan)
    try:
        thresholds = {lane: fit_threshold(rows, lane)
                      for lane in ("lane0", "lane1")}
        isolated_thresholds = {
            lane: fit_threshold(rows, lane, other_lane_fixed_zero=True)
            for lane in ("lane0", "lane1")
        }
        active_count_thresholds = fit_active_count_thresholds(rows)
    except ValueError as exc:
        lane_feature_diagnostics = {}
        for lane in ("lane0", "lane1"):
            field = f"{lane}_busy_delta_per_s"
            label = f"{lane}_label"
            lane_feature_diagnostics[lane] = {
                str(bit): sum(
                    row["group"] == "target_train" and row["timing_valid"] and
                    int(row[label]) == bit and row[field] is not None
                    for row in rows)
                for bit in (0, 1)
            }
        (root / "analysis_failed.json").write_text(
            json.dumps({"error": str(exc),
                        "training_lane_feature_counts_by_label": lane_feature_diagnostics,
                        "timing_valid_runs": len(all_valid_runs),
                        "complete_runs_seen": len(quality),
                        "per_run_mapping_rows": len(per_run_counter_mapping)},
                       indent=2) + "\n", encoding="utf-8")
        invalid = [item for item in quality if not item["timing_valid"]]
        report = [
            "# Two-lane TCC_BUSY analysis not valid",
            "",
            f"Cannot fit frozen lane thresholds from timing-valid training runs: {exc}",
            f"Timing rule: absolute slot-start drift and slot-end lateness must each be <= {quality[0]['timing_tolerance_us'] if quality else 1000} us.",
            f"Runs passing timing checks: {len(all_valid_runs)}/{len(quality)}.",
            f"Valid target_train slot features by lane and label (0/1): {lane_feature_diagnostics}.",
            f"Per-run counter mapping rows written: {len(per_run_counter_mapping)}.",
            "BER and throughput are not reported because fixed-position thresholds could not be fitted.",
            "Per-counter within-run effect CSVs are written independently of the fixed-position decoder.",
            "",
            "Invalid runs:",
            *[f"- {item['run_id']}: begin drift={item['max_abs_slot_begin_drift_us']:.3f} us, lateness={item['max_slot_lateness_us']:.3f} us"
              for item in invalid],
        ]
        report.extend(within_run_scan_report(within_run_scan))
        target_maps = [row for row in per_run_counter_mapping
                       if row["group"] in ("target_train", "target_test")]
        if target_maps:
            shifts: dict[int, int] = {}
            for row in target_maps:
                shift = int(row["B_minus_A_mod32"])
                shifts[shift] = shifts.get(shift, 0) + 1
            report.extend([
                "",
                "## Per-run address response positions",
                "",
                f"Per-run mapping rows were computed for {len(target_maps)} target runs even though the fixed-position decoder threshold could not be fitted.",
                f"A and B peak positions were distinct in {sum(bool(row['A_B_distinct_positions']) for row in target_maps)}/{len(target_maps)} runs.",
                f"Median A/B peak rates: {median([float(row['A_peak_delta_per_s']) for row in target_maps]) / 1e6:.3f}/{median([float(row['B_peak_delta_per_s']) for row in target_maps]) / 1e6:.3f} M/s.",
                f"B-position minus A-position modulo 32 counts: {dict(sorted(shifts.items()))}.",
                f"With both addresses active, the largest response was at one of the two peak positions in {sum(bool(row['both_peak_on_A_or_B']) for row in target_maps)}/{len(target_maps)} target runs.",
                "These are label-informed within-run summaries and remain exploratory; see counter_run_mapping.csv and the per-counter effect CSVs.",
            ])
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

    lines.extend(["", "## Per-counter fixed-address response", "",
                  "For each returned counter position and complete run, this analysis compares within-run median rates for 00 (idle), 10 (address A only; offset 0), 01 (address B only; offset 256 B), and 11 (both addresses). Contrasts are A-only=10-00, B-only=01-00, both=11-00, and interaction=11-10-01+00. A positive delta means this counter position increased under that access condition.",
                  "Rows are paired within complete runs; run is the independent unit. Positions are treated as TCC indices for the current working hypothesis. The all-position screen is exploratory; the target_train ranking is then checked on the same positions in target_test and sham."])
    effect_lookup = {
        (row["group"], int(row["counter_position"]), row["contrast"]): row
        for row in counter_position_effects
    }
    allocation_bases = {row["allocation_base"] for row in counter_position_run_effects
                        if row["allocation_base"]}
    lines.append(
        f"Victim allocation base was fixed across slots within each run and varied across {len(allocation_bases)} distinct base addresses across complete runs; A/B offsets remained 0/256 B.")
    lines.extend(within_run_scan_report(within_run_scan))
    target_maps = [row for row in per_run_counter_mapping
                   if row["group"] in ("target_train", "target_test")]
    if target_maps:
        shifts: dict[int, int] = {}
        for row in target_maps:
            shift = int(row["B_minus_A_mod32"])
            shifts[shift] = shifts.get(shift, 0) + 1
        shift_text = ", ".join(f"{shift}:{count}" for shift, count in sorted(shifts.items()))
        lines.append(
            "- Per-run dominant positions (chosen within each run, therefore descriptive rather than a held-out decoder): "
            f"A/B landed on distinct positions in {sum(bool(row['A_B_distinct_positions']) for row in target_maps)}/{len(target_maps)} target runs; "
            f"median A peak={median([float(row['A_peak_delta_per_s']) for row in target_maps]) / 1e6:.3f} M/s, "
            f"median A runner-up={median([float(row['A_second_delta_per_s']) for row in target_maps]) / 1e6:.3f} M/s; "
            f"median B peak={median([float(row['B_peak_delta_per_s']) for row in target_maps]) / 1e6:.3f} M/s, "
            f"median B runner-up={median([float(row['B_second_delta_per_s']) for row in target_maps]) / 1e6:.3f} M/s.")
        lines.append(
            f"  - B-position minus A-position modulo 32 counts: {shift_text}; when both addresses were active, the largest response landed on one of the two mapped positions in {sum(bool(row['both_peak_on_A_or_B']) for row in target_maps)}/{len(target_maps)} target runs.")
        lines.append(
            "  - This per-run view is needed because pooling a fixed counter position across allocations can hide a strong response when the GPU allocation base changes.")
    for contrast, description in (("A_only_10_minus_00", "A only (10-00)"),
                                  ("B_only_01_minus_00", "B only (01-00)")):
        train_rows = [row for row in counter_position_effects
                      if row["group"] == "target_train" and
                      row["contrast"] == contrast]
        selected = sorted(train_rows,
                          key=lambda row: float(row["median_delta_per_s"]),
                          reverse=True)[:5]
        lines.append(f"- Top training positions for {description}; evaluation remains at those same positions:")
        for train_row in selected:
            position = int(train_row["counter_position"])
            pieces = [f"position {position}: train={float(train_row['median_delta_per_s']) / 1e6:.3f} M/s"]
            for group in ("target_test", "sham"):
                other = effect_lookup.get((group, position, contrast))
                if other is None:
                    pieces.append(f"{group}=no valid runs")
                else:
                    ci_text = (f"[{float(other['ci95_low']) / 1e6:.3f}, "
                               f"{float(other['ci95_high']) / 1e6:.3f}] M/s")
                    pieces.append(
                        f"{group}={float(other['median_delta_per_s']) / 1e6:.3f} M/s "
                        f"CI95={ci_text}, positive={other['positive_runs']}/{other['n_runs']}")
            lines.append("  - " + "; ".join(pieces))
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
