#!/usr/bin/env python3
"""Analyze held-out, two-coordinate TCC_BUSY symbols at the whole-run level."""

from __future__ import annotations

import argparse
import csv
import json
import random
import statistics
from pathlib import Path


LANE_ORDINALS = {"lane0": 26, "lane1": 17}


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


def read_vectors(path: Path) -> tuple[dict[int, list[tuple[int, int, float]]], int]:
    samples: dict[int, dict[int, tuple[int, float]]] = {}
    with path.open(newline="", encoding="utf-8") as stream:
        for row in csv.DictReader(stream):
            if row["counter"] != "TCC_BUSY":
                continue
            sample = int(row["sample"])
            ordinal = int(row["record_index"])
            value = float(row["value"])
            epoch_ns = int(row["epoch_ns"])
            samples.setdefault(sample, {})[ordinal] = (epoch_ns, value)
    indices = {sample: set(values) for sample, values in samples.items()}
    full = set(range(32))
    partial_samples = sum(index_set != full for index_set in indices.values())
    by_ordinal: dict[int, list[tuple[int, int, float]]] = {
        ordinal: [] for ordinal in range(32)
    }
    for sample in sorted(samples):
        for ordinal, (epoch_ns, value) in samples[sample].items():
            by_ordinal.setdefault(ordinal, []).append((sample, epoch_ns, value))
    return by_ordinal, partial_samples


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
    for run_dir in sorted(path for path in root.iterdir() if path.is_dir()):
        complete_path = run_dir / "complete.json"
        if not complete_path.is_file():
            continue
        metadata = json.loads(complete_path.read_text(encoding="utf-8"))
        if metadata.get("status") != "complete":
            continue
        schedule = read_csv(run_dir / "schedule.csv")
        vectors, partial = read_vectors(run_dir / "samples.csv")
        start_ns = int(float(metadata["start_epoch"]) * 1e9)
        reset_count = 0
        for index, slot in enumerate(schedule):
            duration_ns = int(float(slot["seconds"]) * 1e9)
            begin_ns = start_ns + index * duration_ns
            lower_ns = begin_ns + duration_ns // 5
            upper_ns = begin_ns + 4 * duration_ns // 5
            lane_features = {}
            lane_intervals = {}
            for lane, ordinal in LANE_ORDINALS.items():
                feature, count, span, resets = slot_rate(
                    vectors.get(ordinal, []), lower_ns, upper_ns)
                lane_features[lane] = feature
                lane_intervals[lane] = count
                reset_count += resets
            slots.append({
                "run_id": run_dir.name,
                "group": metadata["group"],
                "slot": index,
                "symbol": slot["symbol"],
                "lane0_label": int(slot["symbol"][0]),
                "lane1_label": int(slot["symbol"][1]),
                "lane0_ordinal": LANE_ORDINALS["lane0"],
                "lane1_ordinal": LANE_ORDINALS["lane1"],
                "lane0_busy_delta_per_s": lane_features["lane0"],
                "lane1_busy_delta_per_s": lane_features["lane1"],
                "lane0_intervals": lane_intervals["lane0"],
                "lane1_intervals": lane_intervals["lane1"],
                "lane0_prediction": "",
                "lane1_prediction": "",
                "symbol_prediction": "",
                "lane0_correct": "",
                "lane1_correct": "",
                "symbol_correct": "",
            })
        quality.append({
            "run_id": run_dir.name,
            "group": metadata["group"],
            "sample_vectors": len({sample for values in vectors.values()
                                    for sample, _, _ in values}),
            "partial_vectors": partial,
            "target_ordinals_present": all(
                bool(vectors.get(LANE_ORDINALS[lane])) for lane in LANE_ORDINALS),
            "counter_negative_resets": reset_count,
            "valid_lane0_slots": sum(row["lane0_busy_delta_per_s"] is not None
                                      for row in slots if row["run_id"] == run_dir.name),
            "valid_lane1_slots": sum(row["lane1_busy_delta_per_s"] is not None
                                      for row in slots if row["run_id"] == run_dir.name),
        })
    return slots, quality


def fit_threshold(rows: list[dict], lane: str) -> dict:
    field = f"{lane}_busy_delta_per_s"
    label_field = f"{lane}_label"
    by_run: dict[str, dict[int, list[float]]] = {}
    for row in rows:
        if row["group"] != "target_train" or row[field] is None:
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
        "ordinal_coordinate": LANE_ORDINALS[lane],
        "train_runs_per_class": {"0": len(run_medians[0]), "1": len(run_medians[1])},
        "run_level_medians": {"0": run_medians[0], "1": run_medians[1]},
        "class_median": {"0": center0, "1": center1},
        "threshold": (center0 + center1) / 2.0,
        "active_is_higher": center1 > center0,
        "fitted_from": "target_train only",
    }


def summarize_runs(rows: list[dict]) -> list[dict]:
    by_run: dict[str, list[dict]] = {}
    for row in rows:
        by_run.setdefault(row["run_id"], []).append(row)
    summary = []
    for run_id, run_rows in sorted(by_run.items()):
        valid0 = [row for row in run_rows if row["lane0_correct"] != ""]
        valid1 = [row for row in run_rows if row["lane1_correct"] != ""]
        valid_both = [row for row in run_rows if row["symbol_correct"] != ""]
        errors0 = sum(row["lane0_correct"] == "0" for row in valid0)
        errors1 = sum(row["lane1_correct"] == "0" for row in valid1)
        errors_symbol = sum(row["symbol_correct"] == "0" for row in valid_both)
        summary.append({
            "run_id": run_id,
            "group": run_rows[0]["group"],
            "valid_lane0_slots": len(valid0),
            "lane0_errors": errors0,
            "lane0_BER": errors0 / len(valid0) if valid0 else None,
            "valid_lane1_slots": len(valid1),
            "lane1_errors": errors1,
            "lane1_BER": errors1 / len(valid1) if valid1 else None,
            "valid_symbol_slots": len(valid_both),
            "symbol_errors": errors_symbol,
            "symbol_error_rate": errors_symbol / len(valid_both) if valid_both else None,
            "exact_two_bit_accuracy": (sum(row["symbol_correct"] == "1" for row in valid_both) /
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
        })
    return out


def lane_effects(rows: list[dict]) -> list[dict]:
    by_run: dict[str, list[dict]] = {}
    for row in rows:
        if row["group"] != "target_test":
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
    try:
        thresholds = {lane: fit_threshold(rows, lane)
                      for lane in ("lane0", "lane1")}
    except ValueError as exc:
        (root / "analysis_failed.json").write_text(
            json.dumps({"error": str(exc)}, indent=2) + "\n", encoding="utf-8")
        print(f"ANALYSIS_FAILED: {exc}")
        return 1

    for row in rows:
        predictions = []
        for lane in ("lane0", "lane1"):
            value = row[f"{lane}_busy_delta_per_s"]
            if value is None:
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

    run_rows = summarize_runs(rows)
    effects = lane_effects(rows)
    sym_features = symbol_features(rows)
    write_csv(root / "lane_slot_features.csv", rows)
    write_csv(root / "run_quality.csv", quality)
    write_csv(root / "run_summary.csv", run_rows)
    write_csv(root / "symbol_feature_summary.csv", sym_features)
    write_csv(root / "within_run_lane_effects.csv", effects)
    (root / "frozen_lane_thresholds.json").write_text(
        json.dumps(thresholds, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    lines = [
        "# Two-lane TCC_BUSY feasibility analysis",
        "",
        "Each lane is decoded from one previously selected sampler record coordinate: lane0=26 (relative offset 0), lane1=17 (relative offset 256 B). These are empirical record ordinals, not verified physical TCC IDs.",
        "The observer is a separate process and receives no schedule path or symbol labels. The victim uses a separate HIP allocation and sends balanced synthetic 00/01/10/11 symbols.",
        "Thresholds are fitted separately per lane using target_train whole-run class medians only; target_test and sham labels are held out from fitting.",
        "Independent unit: complete run. Slots and counter samples are nested observations.",
        "Each slot feature is the positive TCC_BUSY counter delta per second over the central 60% of the slot, requiring at least two complete sample intervals.",
        "",
        "## Frozen thresholds",
        "",
    ]
    for lane in ("lane0", "lane1"):
        info = thresholds[lane]
        lines.append(
            f"- {lane} ordinal {info['ordinal_coordinate']}: threshold={info['threshold']:.6f}, active_is_higher={info['active_is_higher']}, training run medians={info['class_median']}.")
    lines.extend(["", "## Held-out performance", ""])
    for group in ("target_train", "target_test", "sham"):
        subset = [row for row in run_rows if row["group"] == group]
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
            f"- {group}: runs={len(subset)}, median lane0 BER={median(lane0_bers)} CI95={ci0}, median lane1 BER={median(lane1_bers)} CI95={ci1}, median two-bit symbol error={median(symbol_errors)} CI95={cis}, median exact-symbol accuracy={median(exact)}.")
        for row in subset:
            lines.append(
                f"  - {row['run_id']}: valid lane slots={row['valid_lane0_slots']}/{row['valid_lane1_slots']}, BER={row['lane0_BER']}/{row['lane1_BER']}, symbol error={row['symbol_error_rate']}, exact accuracy={row['exact_two_bit_accuracy']}")

    test_runs = [row for row in run_rows if row["group"] == "target_test"]
    correct_bits = sum(
        (int(row["valid_lane0_slots"]) - int(row["lane0_errors"])) +
        (int(row["valid_lane1_slots"]) - int(row["lane1_errors"]))
        for row in test_runs)
    valid_bits = sum(int(row["valid_lane0_slots"]) + int(row["valid_lane1_slots"])
                     for row in test_runs)
    slot_ms = float(json.loads((root / "plan.json").read_text(encoding="utf-8"))["slot_ms"])
    scheduled_test_seconds = sum(int(row["valid_symbol_slots"]) for row in test_runs) * slot_ms / 1000.0
    gross_rate = 2.0 / (slot_ms / 1000.0)
    correct_rate = correct_bits / scheduled_test_seconds if scheduled_test_seconds > 0 else 0.0
    lines.extend([
        "",
        "## Rate interpretation",
        "",
        f"Nominal raw rate at the tested symbol duration is {gross_rate:.1f} bits/s (two uncoded bits per slot). Held-out test lane bit accuracy corresponds to {correct_rate:.1f} correctly decoded bits/s across valid slots, before framing, synchronization, or error correction; this is a controlled aligned-window estimate, not a production covert-channel throughput claim.",
        f"Valid decoded bits={correct_bits}/{valid_bits}; target_test complete runs={len(test_runs)}.",
        "",
        "## Limits and reading the pilot",
        "",
        "A result supports two separately decodable synthetic lanes only if both target_test BERs are clearly below the sham BERs and the two-bit symbol error is low across independent runs. A strong aggregate signal alone is insufficient.",
        "Sham should be near chance: lane BER about 0.5 and exact two-bit accuracy about 0.25. Strong sham decoding indicates schedule leakage, temporal drift, or analysis error.",
        "The experiment tests coordinates 26 and 17 from the prior profiler address map. It neither validates all 32 physical TCCs nor proves ordinal-to-TCC identity.",
        "The victim and observer share a Unix account, slot boundaries are harness-aligned, and the traffic is synthetic. No real secret is recovered.",
        "",
    ])
    (root / "analysis.txt").write_text("\n".join(lines), encoding="utf-8")
    print(root / "analysis.txt")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
