#!/usr/bin/env python3
"""Summarize cross-process TCC counter screen with active/idle separation."""

from __future__ import annotations

import argparse
import csv
import json
import math
import statistics
from pathlib import Path


def read_schedule(path: Path) -> list[tuple[str, float]]:
    with path.open(newline="", encoding="utf-8") as stream:
        return [(row["label"], float(row["seconds"])) for row in csv.DictReader(stream)]


def read_signals(path: Path, counter: str) -> dict[int, tuple[int, float]]:
    sums: dict[int, tuple[int, float]] = {}
    with path.open(newline="", encoding="utf-8") as stream:
        for row in csv.DictReader(stream):
            if row.get("counter") != counter:
                continue
            sample = int(row["sample"])
            epoch = int(row["epoch_ns"])
            value = float(row["value"])
            old_epoch, old_value = sums.get(sample, (epoch, 0.0))
            sums[sample] = (max(old_epoch, epoch), old_value + value)
    return sums


def auc_high(active: list[float], idle: list[float]) -> float | None:
    if not active or not idle:
        return None
    wins = 0.0
    for a in active:
        for b in idle:
            wins += 1.0 if a > b else (0.5 if a == b else 0.0)
    return wins / (len(active) * len(idle))


def slot_features(start_epoch: float, slots: list[tuple[str, float]],
                  samples: dict[int, tuple[int, float]]) -> tuple[list[float], list[float]]:
    ordered = sorted(samples.items())
    deltas: list[tuple[float, float]] = []
    previous = None
    for _, (timestamp, value) in ordered:
        delta = 0.0 if previous is None else max(0.0, value - previous)
        deltas.append((timestamp / 1e9, delta))
        previous = value
    active: list[float] = []
    idle: list[float] = []
    slot_start = start_epoch
    for label, duration in slots:
        lower = slot_start + 0.15 * duration
        upper = slot_start + 0.85 * duration
        values = [delta for timestamp, delta in deltas if lower <= timestamp <= upper]
        if values:
            (active if label == "active" else idle).append(statistics.median(values))
        slot_start += duration
    return active, idle


def median(values: list[float]) -> float | None:
    return statistics.median(values) if values else None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset_dir", type=Path)
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args()
    root = args.dataset_dir.resolve()
    out_dir = (args.out or (root / "counter_scope_analysis")).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    plan = json.loads((root / "plan.json").read_text(encoding="utf-8"))
    counters = list(plan["counters"])
    run_rows: list[dict] = []
    for counter in counters:
        counter_dir = root / "runs" / counter
        if not counter_dir.is_dir():
            continue
        for run_dir in sorted(counter_dir.iterdir()):
            complete = run_dir / "complete.json"
            samples_path = run_dir / "samples.csv"
            schedule_path = run_dir / "schedule.csv"
            if not (complete.is_file() and samples_path.is_file() and schedule_path.is_file()):
                continue
            metadata = json.loads(complete.read_text(encoding="utf-8"))
            slots = read_schedule(schedule_path)
            signals = read_signals(samples_path, counter)
            active, idle = slot_features(float(metadata["start_epoch"]), slots, signals)
            score = auc_high(active, idle)
            if score is None:
                continue
            active_median = statistics.median(active)
            idle_median = statistics.median(idle)
            run_rows.append({
                "counter": counter, "run_id": run_dir.name, "auc": score,
                "active_median_delta": active_median,
                "idle_median_delta": idle_median,
                "active_slots": len(active), "idle_slots": len(idle),
                "samples": len(signals),
            })
    if not run_rows:
        raise SystemExit("no completed counter runs found")
    with (out_dir / "counter_scope_runs.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(run_rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(run_rows)

    summary = []
    for counter in counters:
        rows = [row for row in run_rows if row["counter"] == counter]
        if not rows:
            summary.append({
                "counter": counter, "completed_runs": 0, "auc_min": None,
                "auc_median": None, "active_median_delta": None,
                "idle_median_delta": None, "status": "collection_failed",
            })
            continue
        aucs = [row["auc"] for row in rows]
        active = [row["active_median_delta"] for row in rows]
        idle = [row["idle_median_delta"] for row in rows]
        active_med = statistics.median(active)
        idle_med = statistics.median(idle)
        if active_med == 0.0 and idle_med == 0.0:
            status = "all_zero"
        elif min(aucs) >= 0.875 and active_med > idle_med:
            status = "separated_all_runs"
        elif statistics.median(aucs) >= 0.75 and active_med > idle_med:
            status = "weak_or_mixed"
        else:
            status = "not_separated"
        summary.append({
            "counter": counter, "completed_runs": len(rows),
            "auc_min": min(aucs), "auc_median": statistics.median(aucs),
            "active_median_delta": active_med, "idle_median_delta": idle_med,
            "status": status,
        })
    fields = ["counter", "completed_runs", "auc_min", "auc_median",
              "active_median_delta", "idle_median_delta", "status"]
    with (out_dir / "counter_scope_summary.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields, lineterminator="\n")
        writer.writeheader()
        writer.writerows(summary)
    status_counts: dict[str, int] = {}
    for row in summary:
        status_counts[row["status"]] = status_counts.get(row["status"], 0) + 1
    (out_dir / "results.json").write_text(
        json.dumps({"runs": len(run_rows), "counters": len(summary),
                    "status_counts": status_counts}, indent=2, sort_keys=True) + "\n",
        encoding="utf-8")
    lines = [
        "Cross-process TCC counter screen: one counter per monitor session; "
        "mixed read/write/copy/atomic active slots vs idle slots.",
        f"completed runs={len(run_rows)}; counters={len(summary)}",
        "status counts=" + json.dumps(status_counts, sort_keys=True),
        "",
        "counter, runs, auc_min, auc_median, active_median_delta, idle_median_delta, status",
    ]
    for row in summary:
        lines.append(
            f"{row['counter']}, {row['completed_runs']}, "
            f"{row['auc_min']}, {row['auc_median']}, "
            f"{row['active_median_delta']}, {row['idle_median_delta']}, {row['status']}")
    (out_dir / "report.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
