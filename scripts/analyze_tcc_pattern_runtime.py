#!/usr/bin/env python3
"""Compare TCC pattern inference before and after workload-time normalization."""

from __future__ import annotations

import argparse
import csv
import json
import random
import statistics
from pathlib import Path


def med(values: list[float]) -> float | None:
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


def write_csv(path: Path, rows: list[dict], fields: tuple[str, ...]) -> None:
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("campaign_dir", type=Path)
    args = parser.parse_args()
    root = args.campaign_dir.resolve()
    slot_path = root / "slot_features.csv"
    plan_path = root / "plan.json"
    if not slot_path.is_file() or not plan_path.is_file():
        parser.error("run the primary analyzer first; slot_features.csv and plan.json are required")

    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    slot_seconds = float(plan["slot_ms"]) / 1000.0
    slots = read_csv(slot_path)
    victim_by_run: dict[str, dict[int, dict[str, str]]] = {}
    for run_dir in (p for p in root.iterdir() if p.is_dir()):
        victim_path = run_dir / "victim.csv"
        if victim_path.is_file():
            victim_by_run[run_dir.name] = {
                int(row["slot"]): row for row in read_csv(victim_path)
            }

    enriched: list[dict] = []
    for row in slots:
        victim = victim_by_run.get(row["run_id"], {}).get(int(row["slot"]), {})
        try:
            dispatches = int(victim.get("kernel_dispatches", "0"))
            host_us = float(victim.get("host_work_elapsed_us", "0"))
            event_count = int(victim.get("gpu_event_sample_count", "0"))
            event_us = float(victim.get("gpu_event_elapsed_us", "0"))
            slot_begin_ns = int(victim.get("begin_epoch_ns", "0"))
        except (TypeError, ValueError):
            dispatches, host_us, event_count, event_us, slot_begin_ns = 0, 0.0, 0, 0.0, 0

        try:
            raw_rate = float(row["feature_tcc_busy_delta_per_s"])
            observed_span = float(row["observed_span_seconds"])
        except (TypeError, ValueError):
            raw_rate, observed_span = 0.0, 0.0
        delta_sum = raw_rate * observed_span
        lower_ns = slot_begin_ns + int(0.15 * slot_seconds * 1e9)
        upper_ns = slot_begin_ns + int(0.85 * slot_seconds * 1e9)

        host_end_ns = slot_begin_ns + int(host_us * 1000.0)
        host_overlap_s = max(0, min(host_end_ns, upper_ns) -
                             max(slot_begin_ns, lower_ns)) / 1e9
        mean_kernel_us = event_us / event_count if event_count else 0.0
        estimated_gpu_us = mean_kernel_us * dispatches
        gpu_end_ns = slot_begin_ns + int(estimated_gpu_us * 1000.0)
        gpu_overlap_s = max(0, min(gpu_end_ns, upper_ns) -
                            max(slot_begin_ns, lower_ns)) / 1e9
        normalized_host = (delta_sum / host_overlap_s
                           if host_overlap_s > 0 and dispatches and event_count else None)
        normalized_gpu = (delta_sum / gpu_overlap_s
                          if gpu_overlap_s > 0 and dispatches and event_count else None)
        enriched.append({
            **row,
            "host_work_elapsed_us": host_us,
            "gpu_event_sample_count": event_count,
            "gpu_event_mean_us": mean_kernel_us if event_count else "",
            "estimated_gpu_active_us": estimated_gpu_us if event_count else "",
            "estimated_host_overlap_us": host_overlap_s * 1e6,
            "estimated_gpu_overlap_us": gpu_overlap_s * 1e6,
            "tcc_per_host_active_s": normalized_host if normalized_host is not None else "",
            "tcc_per_gpu_active_s": normalized_gpu if normalized_gpu is not None else "",
        })

    train_runs: dict[str, dict[str, list[float]]] = {}
    for row in enriched:
        if row["group"] != "target_train":
            continue
        value = row["tcc_per_gpu_active_s"]
        if value == "":
            continue
        run = train_runs.setdefault(row["run_id"], {"bit0": [], "bit1": []})
        run[row["label"]].append(float(value))
    run_centers = {label: [statistics.median(values[label])
                           for values in train_runs.values() if values[label]]
                   for label in ("bit0", "bit1")}
    center0, center1 = med(run_centers["bit0"]), med(run_centers["bit1"])
    threshold = None
    bit1_high = None
    if (center0 is not None and center1 is not None and center0 != center1 and
            min(len(run_centers["bit0"]), len(run_centers["bit1"])) >= 2):
        threshold = (center0 + center1) / 2.0
        bit1_high = center1 > center0
    for row in enriched:
        value = row["tcc_per_gpu_active_s"]
        if value == "" or threshold is None:
            row["prediction_gpu_normalized"] = ""
            row["correct_gpu_normalized"] = ""
            continue
        predicted = "bit1" if ((float(value) > threshold) == bit1_high) else "bit0"
        row["prediction_gpu_normalized"] = predicted
        row["correct_gpu_normalized"] = "1" if predicted == row["label"] else "0"

    output_fields = (
        "run_id", "group", "condition", "working_set_mib", "slot", "label",
        "feature_tcc_busy_delta_per_s", "counter_intervals",
        "observed_span_seconds", "coverage_ok", "prediction", "correct",
        "host_work_elapsed_us",
        "gpu_event_sample_count", "gpu_event_mean_us", "estimated_gpu_active_us",
        "estimated_host_overlap_us", "estimated_gpu_overlap_us",
        "tcc_per_host_active_s", "tcc_per_gpu_active_s",
        "prediction_gpu_normalized", "correct_gpu_normalized",
    )
    write_csv(root / "runtime_normalized_slots.csv", enriched, output_fields)

    summaries: list[dict] = []
    by_run: dict[str, list[dict]] = {}
    for row in enriched:
        by_run.setdefault(row["run_id"], []).append(row)
    for run_id, rows in sorted(by_run.items()):
        norm = [row for row in rows if row["tcc_per_gpu_active_s"] != ""]
        n0 = [float(row["tcc_per_gpu_active_s"]) for row in norm if row["label"] == "bit0"]
        n1 = [float(row["tcc_per_gpu_active_s"]) for row in norm if row["label"] == "bit1"]
        ba_parts = []
        for label in ("bit0", "bit1"):
            labeled = [row for row in norm if row["label"] == label]
            if labeled and all(row["correct_gpu_normalized"] != "" for row in labeled):
                ba_parts.append(sum(row["correct_gpu_normalized"] == "1"
                                    for row in labeled) / len(labeled))
        frozen_ba = med(ba_parts) if len(ba_parts) == 2 else None
        host0 = [float(row["host_work_elapsed_us"]) for row in rows
                 if row["label"] == "bit0" and float(row["host_work_elapsed_us"]) > 0]
        host1 = [float(row["host_work_elapsed_us"]) for row in rows
                 if row["label"] == "bit1" and float(row["host_work_elapsed_us"]) > 0]
        gpu0 = [float(row["gpu_event_mean_us"]) for row in rows
                if row["label"] == "bit0" and row["gpu_event_mean_us"] != ""]
        gpu1 = [float(row["gpu_event_mean_us"]) for row in rows
                if row["label"] == "bit1" and row["gpu_event_mean_us"] != ""]
        summaries.append({
            "run_id": run_id,
            "group": rows[0]["group"],
            "normalized_slots": len(norm),
            "normalized_auc_bit1_higher": auc_high(n1, n0),
            "normalized_frozen_threshold_ba": frozen_ba,
            "median_host_work_us_bit0": med(host0),
            "median_host_work_us_bit1": med(host1),
            "median_gpu_event_us_bit0": med(gpu0),
            "median_gpu_event_us_bit1": med(gpu1),
        })
    summary_fields = tuple(summaries[0].keys()) if summaries else ()
    write_csv(root / "runtime_normalized_summary.csv", summaries, summary_fields)
    threshold_info = {
        "feature": "central-window positive TCC_BUSY increments per estimated GPU-active second",
        "training_group": "target_train",
        "training_run_medians": run_centers,
        "threshold": threshold,
        "bit1_is_higher": bit1_high,
        "test_labels_used_to_fit_threshold": False,
        "gpu_active_time_estimator": "mean GPU event duration sampled every N dispatches, multiplied by fixed dispatch count",
        "status": ("fitted" if threshold is not None else
                   "no_separation_or_insufficient_training_event_samples"),
    }
    (root / "frozen_runtime_threshold.json").write_text(
        json.dumps(threshold_info, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    report = [
        "# TCC pattern signal after GPU-time normalization",
        "",
        (f"Frozen normalized threshold: {threshold:.6f}; bit1 is "
         f"{'higher' if bit1_high else 'lower'}." if threshold is not None else
         "No normalized threshold: training medians overlap exactly or have insufficient event samples."),
        "Threshold uses only run-level medians from target_train; the independent unit is a complete run.",
        "GPU active time is estimated from sampled per-kernel HIP event durations times the fixed dispatch count.",
        "This estimate assumes sequential kernels and approximate representativeness of sampled dispatches.",
        "Host-work time is reported as a separate timing check; it includes CPU launch overhead.",
        "",
    ]
    for group in ("target_train", "target_test", "negative_1m", "sham"):
        subset = [row for row in summaries if row["group"] == group]
        aucs = [float(row["normalized_auc_bit1_higher"]) for row in subset
                if row["normalized_auc_bit1_higher"] is not None]
        bas = [float(row["normalized_frozen_threshold_ba"]) for row in subset
               if row["normalized_frozen_threshold_ba"] is not None]
        timed_slots = [row for row in enriched
                       if row["group"] == group and
                       int(row["gpu_event_sample_count"]) > 0]
        normalized_slots = [row for row in enriched
                            if row["group"] == group and
                            row["tcc_per_gpu_active_s"] != ""]
        if not normalized_slots and timed_slots:
            availability = ("; event timings exist, but workload did not overlap the "
                            "central 70% counter window")
        elif not timed_slots:
            availability = "; no GPU event timings (expected for sham)"
        else:
            availability = (f"; normalized slots={len(normalized_slots)}/"
                            f"{len(timed_slots)} event-timed slots")
        report.append(
            f"- {group}: n={len(subset)} runs; median normalized within-run AUC={med(aucs)}; "
            f"median frozen-threshold BA={med(bas)}; normalized runs={len(aucs)}"
            f"{availability}."
        )
        for row in subset:
            report.append(
                f"  - {row['run_id']}: AUC={row['normalized_auc_bit1_higher']} "
                f"BA={row['normalized_frozen_threshold_ba']} "
                f"host_work_us(bit0/bit1)={row['median_host_work_us_bit0']}/"
                f"{row['median_host_work_us_bit1']} "
                f"gpu_kernel_us(bit0/bit1)={row['median_gpu_event_us_bit0']}/"
                f"{row['median_gpu_event_us_bit1']}"
            )
    target_test_effects = []
    for rows in by_run.values():
        if not rows or rows[0]["group"] != "target_test":
            continue
        values0 = [float(row["tcc_per_gpu_active_s"]) for row in rows
                   if row["label"] == "bit0" and row["tcc_per_gpu_active_s"] != ""]
        values1 = [float(row["tcc_per_gpu_active_s"]) for row in rows
                   if row["label"] == "bit1" and row["tcc_per_gpu_active_s"] != ""]
        if values0 and values1:
            median0, median1 = statistics.median(values0), statistics.median(values1)
            target_test_effects.append({
                "bit0": median0,
                "bit1": median1,
                "delta": median1 - median0,
                "relative_pct": (median1 / median0 - 1.0) * 100.0,
            })
    if target_test_effects:
        differences = [row["delta"] for row in target_test_effects]
        low, high = bootstrap_median_ci(differences, 20261219)
        report.extend([
            "",
            "## Held-out per-run normalized effect",
            "",
            f"bit1-minus-bit0 median counter rate per estimated GPU-active second: "
            f"{med(differences):.3f} (run-bootstrap 95% CI [{low:.3f}, {high:.3f}]); "
            f"positive in {sum(value > 0 for value in differences)}/{len(differences)} runs.",
            f"Median relative difference across held-out runs: "
            f"{med([row['relative_pct'] for row in target_test_effects]):.3f}%.",
        ])
    (root / "runtime_normalized_analysis.txt").write_text("\n".join(report) + "\n",
                                                           encoding="utf-8")
    print(root / "runtime_normalized_analysis.txt")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
