#!/usr/bin/env python3
"""Evaluate held-out per-counter aggregate active/idle symbols for short slot campaigns."""

from __future__ import annotations

import argparse
import csv
import json
import math
from pathlib import Path
import statistics


def percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, math.ceil(fraction * len(ordered)) - 1)]


def read_run(run_dir: Path, counter: str) -> tuple[dict, list[dict], list[float], list[float]]:
    metadata = json.loads((run_dir / "complete.json").read_text(encoding="utf-8"))
    with (run_dir / "schedule.csv").open(newline="", encoding="utf-8") as stream:
        schedule = [(row["label"], float(row["seconds"]))
                    for row in csv.DictReader(stream)]

    samples: dict[int, dict] = {}
    intervals_ms = []
    calls_ms = []
    with (run_dir / "samples.csv").open(newline="", encoding="utf-8") as stream:
        for row in csv.DictReader(stream):
            if row["counter"] != counter:
                continue
            sample_id = int(row["sample"])
            item = samples.setdefault(sample_id, {
                "epoch_ns": int(row["epoch_ns"]), "value": 0.0, "records": 0,
            })
            item["epoch_ns"] = max(item["epoch_ns"], int(row["epoch_ns"]))
            item["value"] += float(row["value"])
            item["records"] += 1
            if "sample_start_interval_ns" in row and sample_id > 0:
                intervals_ms.append(float(row["sample_start_interval_ns"]) / 1e6)
            if "sample_call_ns" in row:
                calls_ms.append(float(row["sample_call_ns"]) / 1e6)

    ordered = sorted(samples.items())
    deltas: list[tuple[int, float, float]] = []
    previous: float | None = None
    for sample_id, item in ordered:
        value = float(item["value"])
        delta = 0.0 if previous is None else max(0.0, value - previous)
        deltas.append((sample_id, item["epoch_ns"] / 1e9, delta))
        previous = value

    start_epoch = float(metadata["start_epoch"])
    slot_start = start_epoch
    windows = []
    for slot_id, (label, duration) in enumerate(schedule):
        lower = slot_start + 0.15 * duration
        upper = slot_start + 0.85 * duration
        values = [delta for _, timestamp, delta in deltas
                  if lower <= timestamp <= upper]
        windows.append({
            "run_id": run_dir.name,
            "condition": metadata["condition"],
            "slot": slot_id,
            "label": label,
            "feature": statistics.median(values) if values else None,
            "samples_in_window": len(values),
        })
        slot_start += duration

    metadata["run_id"] = run_dir.name
    metadata["records_per_sample"] = sorted({item["records"] for item in samples.values()})
    return metadata, windows, intervals_ms, calls_ms


def write_csv(path: Path, rows: list[dict]) -> None:
    if not rows:
        return
    fields = list(dict.fromkeys(key for row in rows for key in row))
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields, extrasaction="ignore",
                                lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Report actual sample cadence and leave-one-run-out symbol BER")
    parser.add_argument("campaign", type=Path)
    args = parser.parse_args()
    campaign = args.campaign.resolve()
    plan_path = campaign / "plan.json"
    if not plan_path.is_file():
        parser.error(f"missing campaign plan: {plan_path}")
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    counters = plan.get("counters", ["TCC_BUSY"])
    if isinstance(counters, str):
        counters = [name.strip() for name in counters.split(",") if name.strip()]
    if len(counters) != 1:
        parser.error("temporal analyzer requires exactly one requested counter")
    counter = counters[0]

    run_metadata = []
    windows = []
    all_intervals = []
    all_calls = []
    for run_dir in sorted(path for path in campaign.iterdir() if path.is_dir()):
        if not (run_dir / "complete.json").is_file():
            continue
        metadata, run_windows, intervals, calls = read_run(run_dir, counter)
        run_metadata.append(metadata)
        windows.extend(run_windows)
        all_intervals.extend(intervals)
        all_calls.extend(calls)

    read_runs = [meta for meta in run_metadata
                 if meta["condition"] in ("read_t", "read_s")]
    if len(read_runs) < 2:
        parser.error("need at least two completed read_t/read_s runs for held-out analysis")

    run_results = []
    for held_out in read_runs:
        train_windows = [row for row in windows
                         if row["run_id"] != held_out["run_id"]
                         and row["condition"] in ("read_t", "read_s")
                         and row["feature"] is not None]
        train_active = [float(row["feature"]) for row in train_windows
                        if row["label"] == "active"]
        train_idle = [float(row["feature"]) for row in train_windows
                      if row["label"] == "idle"]
        if not train_active or not train_idle:
            continue
        threshold = (statistics.median(train_active) + statistics.median(train_idle)) / 2
        test_windows = [row for row in windows
                        if row["run_id"] == held_out["run_id"]]
        observed = [row for row in test_windows if row["feature"] is not None]
        observed_errors = sum((float(row["feature"]) > threshold) !=
                              (row["label"] == "active") for row in observed)
        missing_symbols = len(test_windows) - len(observed)
        # A receiver that gets no usable sample for a symbol has an erasure;
        # count it as an error for effective channel BER.
        errors = observed_errors + missing_symbols
        run_results.append({
            "run_id": held_out["run_id"],
            "condition": held_out["condition"],
            "slot_ms": plan["slot_ms"],
            "threshold": threshold,
            "test_symbols": len(test_windows),
            "observed_symbols": len(observed),
            "missing_symbols": missing_symbols,
            "errors": errors,
            "observed_errors": observed_errors,
            "conditional_BER": observed_errors / len(observed) if observed else None,
            "BER": errors / len(test_windows) if test_windows else None,
            "accuracy": 1 - errors / len(test_windows) if test_windows else None,
            "records_per_sample": ";".join(map(str, held_out["records_per_sample"])),
        })

    read_test_symbols = sum(int(row["test_symbols"]) for row in run_results)
    read_errors = sum(int(row["errors"]) for row in run_results)
    read_ber = read_errors / read_test_symbols if read_test_symbols else None
    all_read_windows = [row for row in windows
                        if row["condition"] in ("read_t", "read_s")
                        and row["feature"] is not None]
    active_values = [float(row["feature"]) for row in all_read_windows
                     if row["label"] == "active"]
    idle_values = [float(row["feature"]) for row in all_read_windows
                   if row["label"] == "idle"]
    final_threshold = ((statistics.median(active_values) + statistics.median(idle_values)) / 2
                       if active_values and idle_values else None)

    sham_windows = [row for row in windows
                    if row["condition"] == "sham" and row["feature"] is not None]
    sham_false_active = (sum(float(row["feature"]) > final_threshold for row in sham_windows)
                         if final_threshold is not None else 0)
    sham_false_active_rate = (sham_false_active / len(sham_windows)
                              if sham_windows else None)
    for row in run_metadata:
        if row["condition"] != "sham":
            continue
        test_windows = [item for item in sham_windows if item["run_id"] == row["run_id"]]
        false_active = (sum(float(item["feature"]) > final_threshold for item in test_windows)
                        if final_threshold is not None else 0)
        run_results.append({
            "run_id": row["run_id"], "condition": "sham",
            "slot_ms": plan["slot_ms"], "threshold": final_threshold,
            "test_symbols": len([item for item in windows
                                 if item["run_id"] == row["run_id"]]),
            "observed_symbols": len(test_windows),
            "missing_symbols": len([item for item in windows
                                    if item["run_id"] == row["run_id"]]) - len(test_windows),
            "errors": false_active, "BER": None, "accuracy": None,
            "sham_false_active": false_active,
            "sham_false_active_rate": false_active / len(test_windows)
            if test_windows else None,
            "records_per_sample": ";".join(map(str, row["records_per_sample"])),
        })

    write_csv(campaign / "temporal_run_summary.csv", run_results)
    write_csv(campaign / "temporal_slot_features.csv", windows)
    timing = {
        "runs": len(run_metadata),
        "requested_period_ms": plan.get("counter_period_ms"),
        "requested_period_us": plan.get("counter_period_us"),
        "sample_start_interval_median_ms": statistics.median(all_intervals)
        if all_intervals else None,
        "sample_start_interval_p95_ms": percentile(all_intervals, 0.95),
        "sample_start_interval_max_ms": max(all_intervals) if all_intervals else None,
        "sample_call_median_ms": statistics.median(all_calls) if all_calls else None,
        "sample_call_p95_ms": percentile(all_calls, 0.95),
        "sample_call_max_ms": max(all_calls) if all_calls else None,
    }
    result = {
        "slot_ms": plan["slot_ms"],
        "counter": counter,
        "read_runs_tested": len(read_runs),
        "independent_unit": "complete run; windows are nested observations",
        "read_loro_errors": read_errors,
        "read_loro_symbols": read_test_symbols,
        "read_loro_BER": read_ber,
        "sham_false_active": sham_false_active,
        "sham_windows": len(sham_windows),
        "sham_false_active_rate": sham_false_active_rate,
        "timing": timing,
    }
    (campaign / "temporal_summary.json").write_text(
        json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    lines = [
        f"{counter} temporal-resolution analysis; slot={plan['slot_ms']} ms; requested sample period={plan.get('counter_period_us')} us.",
        "Feature: median of positive differences between adjacent aggregate samples in the middle 70% of each slot.",
        "Threshold evaluation: leave one complete read_t/read_s run out; train on the other read runs. Independent unit is the complete run; slots are nested observations.",
        f"Read LORO: {read_errors}/{read_test_symbols} errors; BER={read_ber}.",
        f"Sham false-active predictions: {sham_false_active}/{len(sham_windows)}; rate={sham_false_active_rate}.",
        f"Actual sample start interval ms: median={timing['sample_start_interval_median_ms']}, p95={timing['sample_start_interval_p95_ms']}, max={timing['sample_start_interval_max_ms']}.",
        f"Counter API call ms: median={timing['sample_call_median_ms']}, p95={timing['sample_call_p95_ms']}, max={timing['sample_call_max_ms']}.",
        "Interpret the symbol result as exploratory if thresholds were fit and evaluated within the same campaign; confirm with a frozen threshold on a new campaign.",
    ]
    (campaign / "temporal_analysis.txt").write_text("\n".join(lines) + "\n",
                                                    encoding="utf-8")
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
