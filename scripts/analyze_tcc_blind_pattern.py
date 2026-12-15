#!/usr/bin/env python3
"""Analyze blinded per-slot TCC_BUSY pattern inference using whole-run holdout."""

from __future__ import annotations

import argparse
import csv
import json
import random
import statistics
import tarfile
from pathlib import Path


def median(values: list[float]) -> float | None:
    return statistics.median(values) if values else None


def auc_high(positive: list[float], negative: list[float]) -> float | None:
    if not positive or not negative:
        return None
    wins = 0.0
    for p in positive:
        for n in negative:
            wins += 1.0 if p > n else (0.5 if p == n else 0.0)
    return wins / (len(positive) * len(negative))


def bootstrap_median_ci(values: list[float], seed: int,
                        iterations: int = 20000) -> tuple[float | None, float | None]:
    if not values:
        return None, None
    rng = random.Random(seed)
    estimates = sorted(statistics.median(rng.choices(values, k=len(values)))
                       for _ in range(iterations))
    return estimates[int(0.025 * iterations)], estimates[min(iterations - 1,
                                                             int(0.975 * iterations))]


def read_schedule(path: Path) -> list[tuple[str, float]]:
    with path.open(newline="", encoding="utf-8") as stream:
        return [(row["label"], float(row["seconds"]))
                for row in csv.DictReader(stream)]


def read_busy_samples(path: Path) -> tuple[list[tuple[int, float]], int]:
    """Return ordered (epoch_ns, aggregate value) samples and duplicate count."""
    records: dict[int, tuple[int, float]] = {}
    duplicate_rows = 0
    with path.open(newline="", encoding="utf-8") as stream:
        for row in csv.DictReader(stream):
            if row["counter"] != "TCC_BUSY":
                continue
            sample = int(row["sample"])
            epoch_ns = int(row["epoch_ns"])
            old = records.get(sample)
            if old is None:
                records[sample] = (epoch_ns, float(row["value"]))
            else:
                duplicate_rows += 1
                records[sample] = (max(old[0], epoch_ns), old[1] + float(row["value"]))
    return sorted(records.values()), duplicate_rows


def slot_features(run_dir: Path, metadata: dict, minimum_samples: int) -> tuple[list[dict], int, int]:
    schedule = read_schedule(run_dir / "schedule.csv")
    samples, duplicate_rows = read_busy_samples(run_dir / "samples.csv")
    increments: list[tuple[int, float]] = []
    reset_count = 0
    for index in range(1, len(samples)):
        previous_epoch, previous_value = samples[index - 1]
        epoch_ns, value = samples[index]
        if value < previous_value:
            reset_count += 1
            delta = 0.0
        else:
            delta = value - previous_value
        increments.append((epoch_ns, delta))

    start_epoch_ns = int(float(metadata["start_epoch"]) * 1e9)
    rows: list[dict] = []
    slot_seconds = schedule[0][1] if schedule else 0.0
    for slot_index, (label, seconds) in enumerate(schedule):
        begin_ns = start_epoch_ns + int(slot_index * seconds * 1e9)
        lower_ns = begin_ns + int(0.15 * seconds * 1e9)
        upper_ns = begin_ns + int(0.85 * seconds * 1e9)
        selected = [(epoch_ns, delta) for epoch_ns, delta in increments
                    if lower_ns <= epoch_ns <= upper_ns]
        observed_span_seconds = (max((epoch for epoch, _ in selected), default=0) -
                                 min((epoch for epoch, _ in selected), default=0)) / 1e9
        coverage_ok = len(selected) >= minimum_samples and observed_span_seconds > 0
        feature = (sum(delta for _, delta in selected) / observed_span_seconds
                   if coverage_ok else None)
        rows.append({
            "run_id": run_dir.name,
            "group": metadata["group"],
            "condition": metadata["mode"],
            "working_set_mib": metadata["working_set_mib"],
            "slot": slot_index,
            "label": label,
            "feature_tcc_busy_delta_per_s": feature,
            "counter_intervals": len(selected),
            "observed_span_seconds": observed_span_seconds,
            "coverage_ok": coverage_ok,
            "prediction": "",
            "correct": "",
        })
    return rows, reset_count, duplicate_rows


def balanced_accuracy(rows: list[dict]) -> float | None:
    recalls = []
    for label in ("bit0", "bit1"):
        labeled = [row for row in rows if row["label"] == label and row.get("prediction")]
        if not labeled:
            return None
        recalls.append(sum(row["prediction"] == label for row in labeled) / len(labeled))
    return sum(recalls) / len(recalls)


def run_metrics(rows: list[dict]) -> dict:
    valid = [row for row in rows if row["feature_tcc_busy_delta_per_s"] is not None]
    bit0 = [float(row["feature_tcc_busy_delta_per_s"])
            for row in valid if row["label"] == "bit0"]
    bit1 = [float(row["feature_tcc_busy_delta_per_s"])
            for row in valid if row["label"] == "bit1"]
    accuracy = (sum(row["correct"] == "1" for row in valid) / len(valid)
                if valid and all(row.get("correct") != "" for row in valid) else None)
    return {
        "run_id": rows[0]["run_id"],
        "group": rows[0]["group"],
        "working_set_mib": rows[0]["working_set_mib"],
        "slots": len(rows),
        "valid_slots": len(valid),
        "missing_slots": len(rows) - len(valid),
        "bit0_slots": len(bit0),
        "bit1_slots": len(bit1),
        "median_bit0_feature": median(bit0),
        "median_bit1_feature": median(bit1),
        "auc_bit1_higher": auc_high(bit1, bit0),
        "accuracy_frozen_threshold": accuracy,
        "balanced_accuracy_frozen_threshold": balanced_accuracy(valid),
        "ber_frozen_threshold": 1.0 - accuracy if accuracy is not None else None,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("campaign_dir", type=Path)
    parser.add_argument("--minimum-samples-per-slot", type=int, default=20)
    args = parser.parse_args()
    root = args.campaign_dir.resolve()
    if not root.is_dir():
        parser.error(f"campaign directory does not exist: {root}")
    if args.minimum_samples_per_slot < 2:
        parser.error("--minimum-samples-per-slot must be >= 2")

    all_slots: list[dict] = []
    quality: list[dict] = []
    for run_dir in sorted(path for path in root.iterdir() if path.is_dir()):
        complete_path = run_dir / "complete.json"
        if not complete_path.is_file():
            continue
        metadata = json.loads(complete_path.read_text(encoding="utf-8"))
        if metadata.get("status") != "complete":
            continue
        rows, resets, duplicates = slot_features(run_dir, metadata,
                                                 args.minimum_samples_per_slot)
        all_slots.extend(rows)
        quality.append({
            "run_id": run_dir.name,
            "group": metadata["group"],
            "counter_resets": resets,
            "duplicate_counter_rows": duplicates,
            "valid_slots": sum(row["coverage_ok"] for row in rows),
            "total_slots": len(rows),
        })

    grouped: dict[str, list[dict]] = {}
    for row in all_slots:
        grouped.setdefault(row["run_id"], []).append(row)

    target_train = [rows for rows in grouped.values()
                    if rows and rows[0]["group"] == "target_train"]
    train_medians: dict[str, list[float]] = {"bit0": [], "bit1": []}
    for rows in target_train:
        for label in ("bit0", "bit1"):
            values = [float(row["feature_tcc_busy_delta_per_s"])
                      for row in rows
                      if row["label"] == label and
                      row["feature_tcc_busy_delta_per_s"] is not None]
            if values:
                train_medians[label].append(statistics.median(values))
    if len(train_medians["bit0"]) < 2 or len(train_medians["bit1"]) < 2:
        print("ERROR: fewer than two usable training runs per class; cannot freeze threshold")
        return 1

    center0 = statistics.median(train_medians["bit0"])
    center1 = statistics.median(train_medians["bit1"])
    if center0 == center1:
        print("ERROR: training run-level medians are identical; threshold direction is undefined")
        return 1
    bit1_high = center1 > center0
    threshold = (center0 + center1) / 2.0
    threshold_metadata = {
        "sensor": "TCC_BUSY",
        "feature": "central 70% of slot: sum of positive counter increments divided by observed interval span",
        "training_group": "target_train",
        "training_runs_per_label": {
            "bit0": len(train_medians["bit0"]), "bit1": len(train_medians["bit1"]),
        },
        "run_level_class_medians": {
            "bit0": train_medians["bit0"], "bit1": train_medians["bit1"],
        },
        "median_of_run_medians": {"bit0": center0, "bit1": center1},
        "bit1_is_higher": bit1_high,
        "threshold": threshold,
        "test_labels_used_to_fit_threshold": False,
    }
    (root / "frozen_threshold.json").write_text(
        json.dumps(threshold_metadata, indent=2, sort_keys=True) + "\n",
        encoding="utf-8")

    for row in all_slots:
        feature = row["feature_tcc_busy_delta_per_s"]
        if feature is None:
            continue
        predicts_bit1 = float(feature) > threshold if bit1_high else float(feature) < threshold
        row["prediction"] = "bit1" if predicts_bit1 else "bit0"
        row["correct"] = "1" if row["prediction"] == row["label"] else "0"

    with (root / "slot_features.csv").open("w", newline="", encoding="utf-8") as stream:
        fields = ("run_id", "group", "condition", "working_set_mib", "slot", "label",
                  "feature_tcc_busy_delta_per_s", "counter_intervals",
                  "observed_span_seconds", "coverage_ok", "prediction", "correct")
        writer = csv.DictWriter(stream, fieldnames=fields, lineterminator="\n")
        writer.writeheader()
        writer.writerows(all_slots)
    with (root / "run_quality.csv").open("w", newline="", encoding="utf-8") as stream:
        fields = ("run_id", "group", "counter_resets", "duplicate_counter_rows",
                  "valid_slots", "total_slots")
        writer = csv.DictWriter(stream, fieldnames=fields, lineterminator="\n")
        writer.writeheader()
        writer.writerows(quality)

    summaries = [run_metrics(rows) for rows in grouped.values()]
    with (root / "run_summary.csv").open("w", newline="", encoding="utf-8") as stream:
        fields = ("run_id", "group", "working_set_mib", "slots", "valid_slots",
                  "missing_slots", "bit0_slots", "bit1_slots", "median_bit0_feature",
                  "median_bit1_feature", "auc_bit1_higher", "accuracy_frozen_threshold",
                  "balanced_accuracy_frozen_threshold", "ber_frozen_threshold")
        writer = csv.DictWriter(stream, fieldnames=fields, lineterminator="\n")
        writer.writeheader()
        writer.writerows(summaries)

    report_lines = [
        "# Blinded TCC access-pattern inference",
        "",
        f"Frozen threshold: {threshold:.6f} TCC_BUSY delta units/s; bit1 is {'higher' if bit1_high else 'lower'}.",
        "Threshold direction and value use only target_train run-level class medians.",
        "The independent unit is the complete run. Slots are repeated observations, not independent replicates.",
        "The sampler receives no schedule path or labels and launches no GPU kernels.",
        "The victim's fixed labels select read_t (bit0) or read_s (bit1); both execute the same fixed number of dispatches.",
        "The negative control uses the existing 1 MiB common access path; sham labels are randomized but launch no victim kernels.",
        "All features are from the central 70% of a slot to reduce boundary attribution errors.",
        "",
        "## Run-level results",
        "",
    ]
    for group in ("target_train", "target_test", "negative_1m", "sham"):
        subset = [row for row in summaries if row["group"] == group]
        aucs = [float(row["auc_bit1_higher"]) for row in subset
                if row["auc_bit1_higher"] is not None]
        accs = [float(row["balanced_accuracy_frozen_threshold"]) for row in subset
                if row["balanced_accuracy_frozen_threshold"] is not None]
        auc_low, auc_high_ci = bootstrap_median_ci(aucs, 20261215 + len(group))
        acc_low, acc_high_ci = bootstrap_median_ci(accs, 20261216 + len(group))
        report_lines.append(
            f"- {group}: n={len(subset)} runs; median within-run AUC={median(aucs)} "
            f"(run-bootstrap 95% CI [{auc_low}, {auc_high_ci}]); "
            f"median frozen-threshold balanced accuracy={median(accs)} "
            f"(run-bootstrap 95% CI [{acc_low}, {acc_high_ci}])."
        )
        for row in subset:
            report_lines.append(
                f"  - {row['run_id']}: valid={row['valid_slots']}/{row['slots']} "
                f"AUC={row['auc_bit1_higher']} BA={row['balanced_accuracy_frozen_threshold']} "
                f"BER={row['ber_frozen_threshold']}"
            )
    report_lines.extend([
        "",
        "## Interpretation limits",
        "",
        "A positive target_test result supports cross-process inference of these two synthetic access patterns under the tested MI210 setup.",
        "It does not demonstrate recovery of a real application's secret or cross-UID listening.",
        "The experiment uses a harness-provided start time and fixed slot boundaries; it does not establish unsynchronized attack performance.",
        "The 1 MiB and sham controls should remain near chance; failure of either control suggests label, timing, or analysis leakage.",
        "Profiler permission/lock warnings must be reported with the results; TCC record ordinals are not treated as physical channel IDs.",
        "",
    ])
    (root / "analysis.txt").write_text("\n".join(report_lines), encoding="utf-8")
    archive_path = root.with_suffix(".tar.gz")
    with tarfile.open(archive_path, "w:gz") as stream:
        stream.add(root, arcname=root.name)
    print(root / "analysis.txt")
    print(archive_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
