#!/usr/bin/env python3
"""Decode a TCC_BUSY campaign whose calibration uses simultaneous 32-slot codes."""

from __future__ import annotations

import argparse
import json
import statistics
from pathlib import Path

import analyze_tcc_busy_preamble_multi_lane as multi
import analyze_tcc_busy_two_lane as common
from tcc_busy_preamble_codes import CODE_LENGTH, codes_for_lanes


def hungarian_min(cost: list[list[float]]) -> list[int]:
    """Minimum-cost assignment for a square matrix; returns column per row."""
    n = len(cost)
    if n == 0:
        return []
    if any(len(row) != n for row in cost):
        raise ValueError("assignment matrix must be square")
    infinity = float("inf")
    u = [0.0] * (n + 1)
    v = [0.0] * (n + 1)
    p = [0] * (n + 1)
    way = [0] * (n + 1)
    for i in range(1, n + 1):
        p[0] = i
        j0 = 0
        minv = [infinity] * (n + 1)
        used = [False] * (n + 1)
        while True:
            used[j0] = True
            i0 = p[j0]
            delta = infinity
            j1 = 0
            for j in range(1, n + 1):
                if used[j]:
                    continue
                cur = cost[i0 - 1][j - 1] - u[i0] - v[j]
                if cur < minv[j]:
                    minv[j] = cur
                    way[j] = j0
                if minv[j] < delta:
                    delta = minv[j]
                    j1 = j
            for j in range(n + 1):
                if used[j]:
                    u[p[j]] += delta
                    v[j] -= delta
                else:
                    minv[j] -= delta
            j0 = j1
            if p[j0] == 0:
                break
        while True:
            j1 = way[j0]
            p[j0] = p[j1]
            j0 = j1
            if j0 == 0:
                break
    assignment = [-1] * n
    for j in range(1, n + 1):
        if p[j] != 0:
            assignment[p[j] - 1] = j - 1
    return assignment


def hungarian_max(scores: list[list[float]]) -> list[int]:
    n = len(scores)
    maximum = max((max(row) for row in scores), default=0.0)
    return hungarian_min([[maximum - value for value in row] for row in scores])


def collect_matrix(root: Path, plan: dict, lanes: int) -> tuple[list[dict], list[dict]]:
    """Read each run once and keep only the 32-position feature matrix."""
    runs: list[dict] = []
    quality: list[dict] = []
    timing_tolerance_us = float(
        plan.get("max_slot_jitter_us", plan.get("max_slot_lateness_us", 5000.0)))
    for run_dir in sorted(path for path in root.iterdir() if path.is_dir()):
        complete_path = run_dir / "complete.json"
        if not complete_path.is_file():
            continue
        metadata = json.loads(complete_path.read_text(encoding="utf-8"))
        if metadata.get("status") != "complete":
            continue
        schedule = common.read_csv(run_dir / "schedule.csv")
        vectors, aggregate_records, partial = common.read_vectors(
            run_dir / "samples.csv")
        allocation_base = common.read_allocation_base(run_dir / "victim.log")
        vector_timestamps = {
            position: [record[1] for record in records]
            for position, records in vectors.items()
        }
        monitor_log = run_dir / "monitor.log"
        profiler_permission_warning = (
            monitor_log.is_file() and
            common.PROFILER_PERMISSION_WARNING in monitor_log.read_text(
                encoding="utf-8", errors="replace"))
        start_ns = int(float(metadata["start_epoch"]) * 1e9)
        victim_rows = common.read_csv(run_dir / "victim.csv")
        if len(victim_rows) != len(schedule):
            raise ValueError(
                f"{run_dir.name}: victim logged {len(victim_rows)}/{len(schedule)} slots")
        begin_drifts_us = []
        lateness_us = []
        for index, victim_row in enumerate(victim_rows):
            duration_ns = int(float(schedule[index]["seconds"]) * 1e9)
            expected_begin_ns = start_ns + index * duration_ns
            begin_drifts_us.append(
                (int(victim_row["begin_epoch_ns"]) - expected_begin_ns) / 1000.0)
            lateness_us.append(float(victim_row["slot_lateness_us"]))
        max_abs_begin_drift_us = max(
            (abs(value) for value in begin_drifts_us), default=float("inf"))
        max_slot_lateness_us = max(lateness_us, default=float("inf"))
        # Begin drift is recorded for diagnosis; only an end-of-slot
        # overrun invalidates timing in the shared-clock protocol.
        timing_valid = max_slot_lateness_us <= timing_tolerance_us
        features = [[None] * len(schedule) for _ in range(32)]
        reset_count = 0
        valid_slots = 0
        for index, slot in enumerate(schedule):
            duration_ns = int(float(slot["seconds"]) * 1e9)
            symbol = slot["symbol"]
            if len(symbol) != lanes:
                raise ValueError(
                    f"{run_dir.name}: symbol {symbol!r} does not have {lanes} lanes")
            begin_ns = start_ns + index * duration_ns
            lower_ns = begin_ns + duration_ns // 5
            upper_ns = begin_ns + 4 * duration_ns // 5
            any_feature = False
            for position in range(32):
                feature, _, _, resets = common.slot_rate(
                    vectors.get(position, []), lower_ns, upper_ns,
                    vector_timestamps.get(position, []))
                features[position][index] = feature
                reset_count += resets
                any_feature = any_feature or feature is not None
            valid_slots += int(any_feature)
        quality.append({
            "run_id": run_dir.name,
            "group": metadata["group"],
            "allocation_base": allocation_base,
            "sample_vectors": len({sample for values in vectors.values()
                                    for sample, _, _ in values}),
            "complete_32_record_samples": len(aggregate_records),
            "partial_vectors": partial,
            "target_vector_slots_present": all(
                bool(vectors.get(position)) for position in range(32)),
            "counter_negative_resets": reset_count,
            "profiler_permission_warning": profiler_permission_warning,
            "max_abs_slot_begin_drift_us": max_abs_begin_drift_us,
            "max_slot_lateness_us": max_slot_lateness_us,
            "timing_tolerance_us": timing_tolerance_us,
            "timing_valid": timing_valid,
            "valid_slots": valid_slots,
        })
        runs.append({
            "run_id": run_dir.name, "group": metadata["group"],
            "allocation_base": allocation_base, "features": features,
            "schedule": schedule, "timing_valid": timing_valid,
        })
    return runs, quality


def decode_runs(runs: list[dict], lanes: int) -> list[dict]:
    codes = codes_for_lanes(lanes)
    output: list[dict] = []
    for run in runs:
        if not run["timing_valid"]:
            continue
        schedule = run["schedule"]
        features = run["features"]
        cal_indices = [index for index, slot in enumerate(schedule)
                       if slot.get("phase") == "preamble"]
        if cal_indices != list(range(CODE_LENGTH)):
            raise ValueError(
                f"{run['run_id']}: coded calibration must be slots 0..{CODE_LENGTH - 1}")
        scores = [[0.0] * 32 for _ in range(lanes)]
        centers_high = [[None] * 32 for _ in range(lanes)]
        centers_low = [[None] * 32 for _ in range(lanes)]
        for position in range(32):
            values = [(index, features[position][index])
                      for index in cal_indices
                      if features[position][index] is not None]
            for lane in range(lanes):
                high = [value for index, value in values if codes[lane][index] == 1]
                low = [value for index, value in values if codes[lane][index] == 0]
                if len(high) >= 2 and len(low) >= 2:
                    center_high = float(statistics.fmean(high))
                    center_low = float(statistics.fmean(low))
                    scores[lane][position] = abs(center_high - center_low)
                    centers_high[lane][position] = center_high
                    centers_low[lane][position] = center_low
        # There are always 32 returned VECTOR_SLOT positions; with fewer than 32
        # active lanes, pad with zero-weight dummy lanes so the Hungarian
        # assignment is square and the real lanes can occupy any subset.
        padded = scores + [[0.0] * 32 for _ in range(32 - lanes)]
        assignment = hungarian_max(padded)[:lanes]
        if len(set(assignment)) != lanes or any(value < 0 for value in assignment):
            raise ValueError(f"{run['run_id']}: coded assignment is not bijective")
        inverse = {position: lane for lane, position in enumerate(assignment)}
        lane_margin = []
        position_margin = []
        for lane in range(lanes):
            assigned = scores[lane][assignment[lane]]
            others = [scores[lane][position] for position in range(32)
                      if position != assignment[lane]]
            lane_margin.append(assigned - max(others, default=0.0))
        for position, lane in inverse.items():
            others = [scores[other][position] for other in range(lanes)
                      if other != lane]
            position_margin.append(scores[lane][position] - max(others, default=0.0))
        minimum_lane_margin = min(lane_margin)
        minimum_position_margin = min(position_margin)
        confident = minimum_lane_margin > 0 and minimum_position_margin > 0
        thresholds = []
        active_is_higher = []
        median_highs = []
        median_lows = []
        median_thresholds = []
        median_active_is_higher = []
        for lane in range(lanes):
            position = assignment[lane]
            high = centers_high[lane][position]
            low = centers_low[lane][position]
            if high is None or low is None:
                raise ValueError(f"{run['run_id']}: missing calibration for lane{lane}")
            thresholds.append((high + low) / 2.0)
            active_is_higher.append(high >= low)
            high_values = [features[position][index] for index in cal_indices
                           if features[position][index] is not None and codes[lane][index] == 1]
            low_values = [features[position][index] for index in cal_indices
                          if features[position][index] is not None and codes[lane][index] == 0]
            median_high = float(statistics.median(high_values))
            median_low = float(statistics.median(low_values))
            median_highs.append(median_high)
            median_lows.append(median_low)
            median_thresholds.append((median_high + median_low) / 2.0)
            median_active_is_higher.append(median_high >= median_low)
        # Diagnostic only: fit separation against the held-out payload labels
        # to see whether the calibration-selected position is at least one of
        # the positions carrying that lane.  These fields are never used by
        # the decoder.
        payload_indices = [index for index, slot in enumerate(schedule)
                           if slot.get("phase") == "payload"]
        payload_oracle_position = []
        payload_oracle_separation = []
        selected_payload_separation = []
        selected_payload_mean1 = []
        selected_payload_mean0 = []
        for lane in range(lanes):
            payload_scores = [0.0] * 32
            selected_means = (None, None)
            for position in range(32):
                label1 = [features[position][index] for index in payload_indices
                          if features[position][index] is not None and
                          int(schedule[index]["symbol"][lane]) == 1]
                label0 = [features[position][index] for index in payload_indices
                          if features[position][index] is not None and
                          int(schedule[index]["symbol"][lane]) == 0]
                if len(label1) >= 2 and len(label0) >= 2:
                    mean1 = float(statistics.fmean(label1))
                    mean0 = float(statistics.fmean(label0))
                    payload_scores[position] = abs(mean1 - mean0)
                    if position == assignment[lane]:
                        selected_means = (mean1, mean0)
            best_position = max(range(32), key=lambda position: payload_scores[position])
            payload_oracle_position.append(best_position)
            payload_oracle_separation.append(payload_scores[best_position])
            selected_payload_separation.append(payload_scores[assignment[lane]])
            selected_payload_mean1.append(selected_means[0])
            selected_payload_mean0.append(selected_means[1])
        lane_errors = [0] * lanes
        median_lane_errors = [0] * lanes
        lane_slots = [0] * lanes
        symbol_errors = median_symbol_errors = symbol_slots = 0
        for index, slot in enumerate(schedule):
            if slot.get("phase") != "payload":
                continue
            predictions = []
            median_predictions = []
            for lane in range(lanes):
                position = assignment[lane]
                feature = features[position][index]
                if feature is None:
                    predictions.append(None)
                    median_predictions.append(None)
                    continue
                prediction = int(feature >= thresholds[lane]) if active_is_higher[lane] else int(feature <= thresholds[lane])
                median_prediction = (int(feature >= median_thresholds[lane])
                                     if median_active_is_higher[lane]
                                     else int(feature <= median_thresholds[lane]))
                predictions.append(prediction)
                median_predictions.append(median_prediction)
                label = int(slot["symbol"][lane])
                lane_errors[lane] += int(prediction != label)
                median_lane_errors[lane] += int(median_prediction != label)
                lane_slots[lane] += 1
            if all(prediction is not None for prediction in predictions):
                label_bits = [int(character) for character in slot["symbol"]]
                symbol_errors += int(predictions != label_bits)
                median_symbol_errors += int(median_predictions != label_bits)
                symbol_slots += 1
        result = {
            "run_id": run["run_id"], "group": run["group"],
            "allocation_base": run["allocation_base"], "lanes": lanes,
            "preamble_design": "coded_hadamard32",
            "calibration_slots": CODE_LENGTH,
            "selected_positions_bijective": bool(confident),
            "mapping_min_lane_margin": minimum_lane_margin,
            "mapping_min_position_margin": minimum_position_margin,
            "mapping_min_margin": min(minimum_lane_margin, minimum_position_margin),
            "payload_symbol_accuracy": (1.0 - symbol_errors / symbol_slots
                                        if symbol_slots else None),
            "payload_symbol_slots": symbol_slots,
            "payload_symbol_errors": symbol_errors,
            "median_threshold_symbol_accuracy": (1.0 - median_symbol_errors / symbol_slots
                                                  if symbol_slots else None),
            "median_threshold_symbol_errors": median_symbol_errors,
        }
        for lane in range(lanes):
            slots = lane_slots[lane]
            ranked = sorted(range(32), key=lambda position: scores[lane][position],
                            reverse=True)
            result[f"lane{lane}_position"] = assignment[lane]
            result[f"lane{lane}_separation_per_s"] = scores[lane][assignment[lane]]
            result[f"lane{lane}_top_candidate_position"] = ranked[0]
            result[f"lane{lane}_top_candidate_separation_per_s"] = scores[lane][ranked[0]]
            result[f"lane{lane}_second_candidate_position"] = ranked[1]
            result[f"lane{lane}_second_candidate_separation_per_s"] = scores[lane][ranked[1]]
            result[f"lane{lane}_payload_BER"] = lane_errors[lane] / slots if slots else None
            result[f"lane{lane}_payload_slots"] = slots
            result[f"lane{lane}_payload_errors"] = lane_errors[lane]
            result[f"lane{lane}_payload_BER_median_threshold"] = (
                median_lane_errors[lane] / slots if slots else None)
            result[f"lane{lane}_payload_errors_median_threshold"] = median_lane_errors[lane]
            result[f"lane{lane}_mean_high"] = centers_high[lane][assignment[lane]]
            result[f"lane{lane}_mean_low"] = centers_low[lane][assignment[lane]]
            result[f"lane{lane}_threshold"] = thresholds[lane]
            result[f"lane{lane}_median_high"] = median_highs[lane]
            result[f"lane{lane}_median_low"] = median_lows[lane]
            result[f"lane{lane}_median_threshold"] = median_thresholds[lane]
            result[f"lane{lane}_payload_oracle_position"] = payload_oracle_position[lane]
            result[f"lane{lane}_payload_oracle_separation_per_s"] = payload_oracle_separation[lane]
            result[f"lane{lane}_selected_payload_separation_per_s"] = selected_payload_separation[lane]
            result[f"lane{lane}_selected_payload_mean_label1"] = selected_payload_mean1[lane]
            result[f"lane{lane}_selected_payload_mean_label0"] = selected_payload_mean0[lane]
        output.append(result)
    return output


def report_lines(results: list[dict], lanes: int) -> list[str]:
    lines = [
        "# TCC_BUSY 32-slot simultaneous coded calibration",
        "",
        f"lanes={lanes}; calibration={CODE_LENGTH} slots; all lanes calibrated concurrently; "
        "the payload is held out from mapping and threshold fitting.",
        "Codes are the nonzero Sylvester-Hadamard rows (plus one balanced weight-16 row for 32 lanes); "
        "each lane has 16 calibration highs and 16 calibration lows per run.",
        "",
    ]
    for group in ("target", "sham"):
        subset = [row for row in results if row["group"] == group]
        if not subset:
            continue
        lane_ber = []
        for lane in range(lanes):
            values = [row[f"lane{lane}_payload_BER"] for row in subset
                      if row[f"lane{lane}_payload_slots"]]
            if values:
                lane_ber.append(statistics.median(values))
        exact = [row["payload_symbol_accuracy"] for row in subset
                 if row["payload_symbol_accuracy"] is not None]
        positions = [row[f"lane{lane}_position"] for row in subset for lane in range(lanes)]
        lines.append(
            f"- {group}: runs={len(subset)}, mapping_confident="
            f"{sum(row['selected_positions_bijective'] for row in subset)}/{len(subset)}, "
            f"minimum mapping margin={min(row['mapping_min_margin'] for row in subset):.6g}; "
            f"median per-lane payload BER range={min(lane_ber, default=float('nan')):.6f}"
            f"..{max(lane_ber, default=float('nan')):.6f}; "
            f"median exact {lanes}-bit accuracy={statistics.median(exact) if exact else float('nan'):.6f} "
            f"(chance={1.0 / (2 ** lanes):.3g}); distinct positions={len(set(positions))}/{32}.")
        for row in subset:
            lines.append(
                f"  {row['run_id']}: exact={row['payload_symbol_accuracy']:.6f}, "
                f"min_margin={row['mapping_min_margin']:.6g}, "
                f"lane_ber=" + ",".join(f"{row[f'lane{lane}_payload_BER']:.5f}"
                                         for lane in range(lanes)))
    return lines


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("campaign_dir", type=Path)
    args = parser.parse_args()
    root = args.campaign_dir.resolve()
    plan = json.loads((root / "plan.json").read_text(encoding="utf-8"))
    lanes = multi.infer_lanes(plan)
    if plan.get("preamble_design") != "coded_hadamard32":
        raise SystemExit(f"not a coded_hadamard32 campaign: {plan.get('preamble_design')!r}")
    runs, quality = collect_matrix(root, plan, lanes)
    results = decode_runs(runs, lanes)
    if results:
        common.write_csv(root / "preamble_payload_decoder.csv", results)
    common.write_csv(root / "run_quality.csv", quality)
    (root / "preamble_payload_analysis.txt").write_text(
        "\n".join(report_lines(results, lanes)) + "\n", encoding="utf-8")
    (root / "preamble_split_analysis.txt").write_text(
        "# Coded calibration split diagnostic\n\n"
        "Not applicable: all lanes are calibrated simultaneously from the 32 full calibration "
        "slots; the long payload is the held-out evaluation.\n", encoding="utf-8")
    print(f"wrote {len(results)} decoded runs under {root}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
