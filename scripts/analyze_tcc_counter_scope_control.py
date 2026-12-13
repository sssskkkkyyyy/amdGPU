#!/usr/bin/env python3
"""Analyze same-process versus cross-process TCC counter observations."""

from __future__ import annotations

import argparse
import csv
import json
import random
import statistics
import tarfile
import zlib
from pathlib import Path

from analyze_tcc_counter_visibility import auc_high, read_schedule, read_signals, slot_feature_values


def median(values: list[float]) -> float | None:
    return statistics.median(values) if values else None


def bootstrap_ci(values: list[float], seed: int, iterations: int = 10000) -> tuple[float | None, float | None]:
    if not values:
        return None, None
    rng = random.Random(seed)
    estimates = sorted(statistics.median(rng.choices(values, k=len(values)))
                       for _ in range(iterations))
    return estimates[int(0.025 * iterations)], estimates[int(0.975 * iterations)]


def stable_seed(*parts: str) -> int:
    return zlib.crc32("|".join(parts).encode("utf-8"))


def display(value: float | None, digits: int = 6) -> str:
    return "NA" if value is None else f"{value:.{digits}f}"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("campaign_dir", type=Path)
    args = parser.parse_args()
    root = args.campaign_dir.resolve()
    if not root.is_dir():
        parser.error(f"campaign directory does not exist: {root}")

    metrics: list[dict] = []
    for run_dir in sorted(path for path in root.iterdir() if path.is_dir()):
        complete = run_dir / "complete.json"
        samples_path = run_dir / "samples.csv"
        schedule_path = run_dir / "schedule.csv"
        if not (complete.is_file() and samples_path.is_file() and schedule_path.is_file()):
            continue
        metadata = json.loads(complete.read_text(encoding="utf-8"))
        slots = read_schedule(schedule_path)
        signals = read_signals(samples_path)
        workload_path = run_dir / ("local_work.csv" if metadata["scope"] == "local"
                                   else "victim.csv")
        active_dispatches = 0
        active_work_slots = 0
        if workload_path.is_file():
            with workload_path.open(newline="", encoding="utf-8") as stream:
                for work_row in csv.DictReader(stream):
                    if work_row.get("label") == "active":
                        active_work_slots += 1
                        active_dispatches += int(work_row.get("kernel_dispatches", 0))
        for counter, samples in signals.items():
            for feature in ("raw", "positive_delta"):
                active, idle = slot_feature_values(float(metadata["start_epoch"]),
                                                   slots, samples, feature)
                if not active or not idle:
                    continue
                metrics.append({
                    "run_id": run_dir.name,
                    "scope": metadata["scope"],
                    "mode": metadata["mode"],
                    "condition": metadata["condition"],
                    "repetition": int(metadata["repetition"]),
                    "counter": counter,
                    "feature": feature,
                    "active_work_slots": active_work_slots,
                    "active_kernel_dispatches": active_dispatches,
                    "active_slots": len(active),
                    "idle_slots": len(idle),
                    "active_median_delta": statistics.median(active),
                    "idle_median_delta": statistics.median(idle),
                    "active_minus_idle": statistics.median(active) - statistics.median(idle),
                    "within_run_auc_active_high": auc_high(active, idle),
                })

    with (root / "run_metrics.csv").open("w", newline="", encoding="utf-8") as stream:
        fields = ("run_id", "scope", "mode", "condition", "repetition", "counter", "feature",
                  "active_work_slots", "active_kernel_dispatches",
                  "active_slots", "idle_slots", "active_median_delta",
                  "idle_median_delta", "active_minus_idle", "within_run_auc_active_high")
        writer = csv.DictWriter(stream, fieldnames=fields, lineterminator="\n")
        writer.writeheader()
        writer.writerows(metrics)

    counter_features = sorted({(row["counter"], row["feature"]) for row in metrics})
    summary = []
    contrasts = []
    for counter, feature in counter_features:
        subset = [row for row in metrics
                  if row["counter"] == counter and row["feature"] == feature]
        for scope in ("local", "cross"):
            for mode in ("read_t", "sham"):
                rows = [row for row in subset if row["scope"] == scope and row["mode"] == mode]
                effects = [float(row["active_minus_idle"]) for row in rows]
                low, high = bootstrap_ci(effects, stable_seed(counter, scope, mode))
                summary.append({
                    "counter": counter, "feature": feature,
                    "scope": scope, "mode": mode,
                    "independent_runs": len(rows),
                    "median_active_minus_idle": median(effects),
                    "mean_active_minus_idle": statistics.mean(effects) if effects else None,
                    "bootstrap_ci95_low": low, "bootstrap_ci95_high": high,
                    "median_within_run_auc": median([
                        float(row["within_run_auc_active_high"]) for row in rows]),
                    "median_active_kernel_dispatches": median([
                        float(row["active_kernel_dispatches"]) for row in rows]),
                })
            read_rows = {int(row["repetition"]): float(row["active_minus_idle"])
                         for row in subset if row["scope"] == scope and row["mode"] == "read_t"}
            sham_rows = {int(row["repetition"]): float(row["active_minus_idle"])
                         for row in subset if row["scope"] == scope and row["mode"] == "sham"}
            shared = sorted(set(read_rows) & set(sham_rows))
            paired = [read_rows[rep] - sham_rows[rep] for rep in shared]
            low, high = bootstrap_ci(paired, stable_seed(counter, scope, "read_minus_sham"))
            contrasts.append({
                "counter": counter, "feature": feature,
                "contrast": f"{scope}: read_t minus sham",
                "matched_repetitions": len(paired),
                "median_effect_difference": median(paired),
                "bootstrap_ci95_low": low, "bootstrap_ci95_high": high,
                "per_repetition": paired,
            })
        local_read = {int(row["repetition"]): float(row["active_minus_idle"])
                      for row in subset if row["scope"] == "local" and row["mode"] == "read_t"}
        local_sham = {int(row["repetition"]): float(row["active_minus_idle"])
                      for row in subset if row["scope"] == "local" and row["mode"] == "sham"}
        cross_read = {int(row["repetition"]): float(row["active_minus_idle"])
                      for row in subset if row["scope"] == "cross" and row["mode"] == "read_t"}
        cross_sham = {int(row["repetition"]): float(row["active_minus_idle"])
                      for row in subset if row["scope"] == "cross" and row["mode"] == "sham"}
        shared = sorted(set(local_read) & set(local_sham) & set(cross_read) & set(cross_sham))
        did = [(local_read[r] - local_sham[r]) - (cross_read[r] - cross_sham[r])
               for r in shared]
        low, high = bootstrap_ci(did, stable_seed(counter, "difference_in_differences"))
        contrasts.append({
            "counter": counter, "feature": feature,
            "contrast": "(local read_t - local sham) - (cross read_t - cross sham)",
            "matched_repetitions": len(did), "median_effect_difference": median(did),
            "bootstrap_ci95_low": low, "bootstrap_ci95_high": high,
            "per_repetition": did,
        })

    with (root / "scope_summary.csv").open("w", newline="", encoding="utf-8") as stream:
        fields = ("counter", "feature", "scope", "mode", "independent_runs", "median_active_minus_idle",
                  "mean_active_minus_idle", "bootstrap_ci95_low", "bootstrap_ci95_high",
                  "median_within_run_auc", "median_active_kernel_dispatches")
        writer = csv.DictWriter(stream, fieldnames=fields, lineterminator="\n")
        writer.writeheader()
        writer.writerows(summary)
    (root / "scope_contrasts.json").write_text(
        json.dumps(contrasts, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    lines = [
        "# TCC counter process-scope comparison", "",
        "The sampler uses the same ROCprofiler device-counting API in both topologies.",
        "In `local`, the sampler process also runs the read_t HIP workload on a host worker thread.",
        "In `cross`, a separate victim process runs the same read_t kernel and schedule.",
        "Sham runs preserve the randomized active/idle schedule but launch no victim kernels.",
        "The independent unit is a complete run; within-condition intervals resample runs, and topology contrasts resample matched repetition blocks.",
        "Counter records are summed across the device's reported instances; this does not validate physical TCC labels.",
        "Both raw samples and positive differences between consecutive samples are analyzed because the sampling reset/cumulative behavior must not be assumed.", "",
        "## Run-group summaries", "",
    ]
    for row in summary:
        lines.append(
            f"- {row['counter']} / {row['feature']} / {row['scope']} / {row['mode']}: n={row['independent_runs']} "
            f"median(active-idle)={display(row['median_active_minus_idle'])}, "
            f"95% bootstrap CI=[{display(row['bootstrap_ci95_low'])}, {display(row['bootstrap_ci95_high'])}], "
            f"median within-run AUC={display(row['median_within_run_auc'], 3)}, "
            f"median active dispatches/run={display(row['median_active_kernel_dispatches'], 1)}."
        )
    lines.extend(["", "## Matched contrasts", ""])
    for row in contrasts:
        lines.append(
            f"- {row['counter']} / {row['feature']} / {row['contrast']}: n={row['matched_repetitions']} "
            f"median={display(row['median_effect_difference'])}, "
            f"95% bootstrap CI=[{display(row['bootstrap_ci95_low'])}, {display(row['bootstrap_ci95_high'])}]."
        )
    lines.extend(["", "Interpretation: a nonzero difference between local and cross-process effects can reflect process topology, sampler/workload scheduling, or profiler interactions. It does not alone establish a security boundary or a physical cache mapping.", ""])
    (root / "analysis.txt").write_text("\n".join(lines), encoding="utf-8")
    archive_path = root.with_suffix(".tar.gz")
    with tarfile.open(archive_path, "w:gz") as archive:
        archive.add(root, arcname=root.name)
    print(root / "analysis.txt")
    print(archive_path)
    return 0 if metrics else 1


if __name__ == "__main__":
    raise SystemExit(main())
