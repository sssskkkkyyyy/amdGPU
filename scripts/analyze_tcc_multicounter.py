#!/usr/bin/env python3
"""Evaluate each requested TCC counter with training-only thresholds."""

from __future__ import annotations

import argparse
import csv
import json
import random
import statistics
from pathlib import Path


def median(values: list[float]) -> float | None:
    return statistics.median(values) if values else None


def auc_high(positive: list[float], negative: list[float]) -> float | None:
    if not positive or not negative:
        return None
    wins = sum(1.0 if p > n else 0.5 if p == n else 0.0
               for p in positive for n in negative)
    return wins / (len(positive) * len(negative))


def bootstrap_median_ci(values: list[float], seed: int,
                        iterations: int = 20000) -> tuple[float | None, float | None]:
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


def counter_increments(path: Path, counter: str) -> tuple[list[tuple[int, float]], int]:
    # Each sample may serialize several instance records. Sum those records
    # within a counter/sample before differencing adjacent samples.
    by_sample: dict[int, tuple[int, float]] = {}
    duplicates = 0
    with path.open(newline="", encoding="utf-8") as stream:
        for row in csv.DictReader(stream):
            if row.get("counter") != counter:
                continue
            sample = int(row["sample"])
            epoch = int(row["epoch_ns"])
            value = float(row["value"])
            if sample in by_sample:
                duplicates += 1
                old_epoch, old_value = by_sample[sample]
                by_sample[sample] = (max(old_epoch, epoch), old_value + value)
            else:
                by_sample[sample] = (epoch, value)
    series = sorted(by_sample.values())
    increments: list[tuple[int, float]] = []
    resets = 0
    for (_, previous), (epoch, value) in zip(series, series[1:]):
        if value < previous:
            resets += 1
            delta = 0.0
        else:
            delta = value - previous
        increments.append((epoch, delta))
    return increments, resets


def classify(rows: list[dict], counter: str) -> tuple[float, bool] | None:
    run_class_medians: dict[str, list[float]] = {"bit0": [], "bit1": []}
    by_run: dict[str, dict[str, list[float]]] = {}
    for row in rows:
        if row["group"] != "target_train" or row["counter"] != counter:
            continue
        value = row["feature"]
        if value is None:
            continue
        run = by_run.setdefault(row["run_id"], {"bit0": [], "bit1": []})
        run[row["label"]].append(float(value))
    for values in by_run.values():
        for label in ("bit0", "bit1"):
            if values[label]:
                run_class_medians[label].append(statistics.median(values[label]))
    if min(len(run_class_medians["bit0"]), len(run_class_medians["bit1"])) < 2:
        return None
    center0 = statistics.median(run_class_medians["bit0"])
    center1 = statistics.median(run_class_medians["bit1"])
    if center0 == center1:
        return None
    return (center0 + center1) / 2.0, center1 > center0


def run_summary(rows: list[dict], run_id: str, counter: str) -> dict:
    selected = [row for row in rows if row["run_id"] == run_id and row["counter"] == counter]
    bit0 = [float(row["feature"]) for row in selected
            if row["label"] == "bit0" and row["feature"] is not None]
    bit1 = [float(row["feature"]) for row in selected
            if row["label"] == "bit1" and row["feature"] is not None]
    correct = [row for row in selected if row.get("correct") is not None]
    recalls = []
    for label in ("bit0", "bit1"):
        labeled = [row for row in correct if row["label"] == label]
        if labeled:
            recalls.append(sum(row["correct"] for row in labeled) / len(labeled))
    raw_auc = auc_high(bit1, bit0)
    direction = next((row["bit1_is_higher"] for row in selected
                      if row["bit1_is_higher"] is not None), None)
    oriented_auc = (raw_auc if direction else 1.0 - raw_auc) if raw_auc is not None and direction is not None else None
    accuracy = (sum(row["correct"] for row in correct) / len(correct)
                if correct else None)
    return {
        "run_id": run_id,
        "group": selected[0]["group"] if selected else "",
        "counter": counter,
        "valid_slots": len(bit0) + len(bit1),
        "median_bit0_feature": median(bit0),
        "median_bit1_feature": median(bit1),
        "auc_bit1_higher": raw_auc,
        "auc_training_direction": oriented_auc,
        "accuracy_frozen_threshold": accuracy,
        "balanced_accuracy_frozen_threshold": median(recalls) if len(recalls) == 2 else None,
        "ber_frozen_threshold": 1.0 - accuracy if accuracy is not None else None,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("campaign_dir", type=Path)
    parser.add_argument("--minimum-samples-per-slot", type=int, default=20)
    args = parser.parse_args()
    root = args.campaign_dir.resolve()
    plan_path = root / "plan.json"
    if not plan_path.is_file():
        parser.error(f"campaign plan is missing: {plan_path}")
    if args.minimum_samples_per_slot < 2:
        parser.error("--minimum-samples-per-slot must be >= 2")
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    counters = plan.get("counters", ["TCC_BUSY"])
    if isinstance(counters, str):
        counters = [item.strip() for item in counters.split(",") if item.strip()]
    slot_seconds = float(plan["slot_ms"]) / 1000.0
    rows: list[dict] = []
    quality: list[dict] = []
    for run_dir in sorted(path for path in root.iterdir() if path.is_dir()):
        complete_path = run_dir / "complete.json"
        samples_path = run_dir / "samples.csv"
        if not complete_path.is_file() or not samples_path.is_file():
            continue
        metadata = json.loads(complete_path.read_text(encoding="utf-8"))
        if metadata.get("status") != "complete":
            continue
        schedule = read_csv(run_dir / "schedule.csv")
        start_ns = int(float(metadata["start_epoch"]) * 1e9)
        for counter in counters:
            increments, resets = counter_increments(samples_path, counter)
            valid_count = 0
            for slot, item in enumerate(schedule):
                seconds = float(item["seconds"])
                begin_ns = start_ns + int(slot * seconds * 1e9)
                lower_ns = begin_ns + int(0.15 * seconds * 1e9)
                upper_ns = begin_ns + int(0.85 * seconds * 1e9)
                selected = [(epoch, delta) for epoch, delta in increments
                            if lower_ns <= epoch <= upper_ns]
                span = ((max((x[0] for x in selected), default=0) -
                         min((x[0] for x in selected), default=0)) / 1e9)
                valid = len(selected) >= args.minimum_samples_per_slot and span > 0
                feature = sum(delta for _, delta in selected) / span if valid else None
                valid_count += int(valid)
                rows.append({
                    "run_id": run_dir.name,
                    "group": metadata["group"],
                    "counter": counter,
                    "slot": slot,
                    "label": item["label"],
                    "feature": feature,
                    "sample_intervals": len(selected),
                    "observed_span_seconds": span,
                    "coverage_ok": valid,
                    "threshold": None,
                    "bit1_is_higher": None,
                    "prediction": None,
                    "correct": None,
                })
            quality.append({"run_id": run_dir.name, "counter": counter,
                            "counter_resets": resets,
                            "valid_slots": valid_count,
                            "total_slots": len(schedule)})

    thresholds: dict[str, dict] = {}
    for counter in counters:
        fitted = classify(rows, counter)
        if fitted is None:
            thresholds[counter] = {"status": "not_fitted", "threshold": None}
            continue
        threshold, bit1_high = fitted
        thresholds[counter] = {
            "status": "fitted", "threshold": threshold,
            "bit1_is_higher": bit1_high,
            "training_group": "target_train",
            "test_labels_used_to_fit_threshold": False,
        }
        for row in rows:
            if row["counter"] != counter or row["feature"] is None:
                continue
            row["threshold"] = threshold
            row["bit1_is_higher"] = bit1_high
            predicts_one = (float(row["feature"]) > threshold if bit1_high
                            else float(row["feature"]) < threshold)
            row["prediction"] = "bit1" if predicts_one else "bit0"
            row["correct"] = row["prediction"] == row["label"]

    slot_fields = ("run_id", "group", "counter", "slot", "label", "feature",
                   "sample_intervals", "observed_span_seconds", "coverage_ok",
                   "threshold", "bit1_is_higher", "prediction", "correct")
    with (root / "multicounter_slot_features.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=slot_fields, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    with (root / "multicounter_quality.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=("run_id", "counter", "counter_resets",
                                                     "valid_slots", "total_slots"),
                                lineterminator="\n")
        writer.writeheader()
        writer.writerows(quality)
    (root / "multicounter_thresholds.json").write_text(
        json.dumps(thresholds, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    run_ids = sorted({row["run_id"] for row in rows})
    summaries = [run_summary(rows, run_id, counter)
                 for counter in counters for run_id in run_ids
                 if any(row["run_id"] == run_id and row["counter"] == counter for row in rows)]
    summary_fields = tuple(summaries[0].keys()) if summaries else ()
    with (root / "multicounter_run_summary.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=summary_fields, lineterminator="\n")
        writer.writeheader()
        writer.writerows(summaries)

    report = [
        "# TCC multi-counter blind pattern comparison",
        "",
        "Each counter is evaluated separately. Thresholds use target_train run-level class medians only.",
        "The complete run is the independent unit; slots are nested observations.",
        "The monitor receives no labels. The classifier does not combine counters in this first comparison.",
        "",
    ]
    for counter_index, counter in enumerate(counters):
        fitted = thresholds[counter]
        report.append(f"## {counter}")
        report.append("")
        if fitted["status"] != "fitted":
            report.append("Threshold could not be fitted from training runs.")
            report.append("")
            continue
        report.append(f"Training-only frozen threshold: {fitted['threshold']:.6f}; "
                      f"bit1 is {'higher' if fitted['bit1_is_higher'] else 'lower'}.")
        for group_index, group in enumerate(("target_train", "target_test", "negative_1m", "sham")):
            subset = [row for row in summaries if row["counter"] == counter and row["group"] == group]
            aucs = [float(row["auc_training_direction"]) for row in subset
                    if row["auc_training_direction"] is not None]
            bas = [float(row["balanced_accuracy_frozen_threshold"]) for row in subset
                   if row["balanced_accuracy_frozen_threshold"] is not None]
            auc_ci = bootstrap_median_ci(aucs, 20261220 + counter_index * 11 + group_index)
            ba_ci = bootstrap_median_ci(bas, 20261221 + counter_index * 11 + group_index)
            report.append(
                f"- {group}: runs={len(subset)}, valid-AUC-runs={len(aucs)}, "
                f"median direction-aligned AUC={median(aucs)} CI95={auc_ci}; "
                f"median frozen-threshold BA={median(bas)} CI95={ba_ci}."
            )
            for row in subset:
                report.append(
                    f"  - {row['run_id']}: valid={row['valid_slots']}, "
                    f"AUC={row['auc_training_direction']}, "
                    f"BA={row['balanced_accuracy_frozen_threshold']}, "
                    f"BER={row['ber_frozen_threshold']}"
                )
        report.append("")
    (root / "multicounter_analysis.txt").write_text("\n".join(report), encoding="utf-8")
    print(root / "multicounter_analysis.txt")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
