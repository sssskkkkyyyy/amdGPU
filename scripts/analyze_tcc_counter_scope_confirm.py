#!/usr/bin/env python3
"""Analyze mixed-vs-sham confirmation of cross-process TCC counter visibility."""

from __future__ import annotations

import argparse
import csv
import json
import statistics
from pathlib import Path

from analyze_tcc_counter_scope_screen import read_schedule, read_signals, slot_features, auc_high


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset_dir", type=Path)
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args()
    root = args.dataset_dir.resolve()
    out_dir = (args.out or (root / "counter_scope_confirm_analysis")).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    plan = json.loads((root / "plan.json").read_text(encoding="utf-8"))
    counters = list(plan["counters"])
    modes = list(plan["modes"])
    run_rows: list[dict] = []
    complete_modes: set[tuple[str, str]] = set()
    for counter in counters:
        for mode in modes:
            counter_dir = root / "runs" / counter / mode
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
                complete_modes.add((counter, mode))
                run_rows.append({
                    "counter": counter, "mode": mode, "run_id": run_dir.name,
                    "auc": score,
                    "active_median_delta": statistics.median(active),
                    "idle_median_delta": statistics.median(idle),
                    "dispatch_verified": metadata.get("dispatch_verified", False),
                    "active_slots": len(active), "idle_slots": len(idle),
                    "samples": len(signals),
                })
    if not run_rows:
        raise SystemExit("no completed confirmation runs found")
    with (out_dir / "counter_scope_confirm_runs.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(run_rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(run_rows)

    summary = []
    for counter in counters:
        mixed = [r for r in run_rows if r["counter"] == counter and r["mode"] == "mixed"]
        sham = [r for r in run_rows if r["counter"] == counter and r["mode"] == "sham"]
        if not mixed:
            summary.append({
                "counter": counter, "mixed_runs": 0, "sham_runs": len(sham),
                "mixed_auc_min": None, "mixed_auc_median": None,
                "mixed_active_median": None, "mixed_idle_median": None,
                "sham_auc_median": None, "sham_auc_max": None,
                "dispatch_verified": False, "status": "mixed_collection_failed",
            })
            continue
        mixed_aucs = [r["auc"] for r in mixed]
        mixed_active = [r["active_median_delta"] for r in mixed]
        mixed_idle = [r["idle_median_delta"] for r in mixed]
        active_med = statistics.median(mixed_active)
        idle_med = statistics.median(mixed_idle)
        sham_aucs = [r["auc"] for r in sham]
        sham_med = statistics.median(sham_aucs) if sham_aucs else None
        sham_max = max(sham_aucs) if sham_aucs else None
        dispatch_ok = all(r["dispatch_verified"] for r in mixed)
        if not dispatch_ok:
            status = "dispatch_verification_failed"
        elif active_med == 0.0 and idle_med == 0.0:
            status = "all_zero"
        elif min(mixed_aucs) >= 0.875 and active_med > idle_med:
            if sham_aucs and max(sham_aucs) < 0.875:
                status = "confirmed_mixed_response"
            elif sham:
                status = "mixed_response_but_sham_also_separates"
            else:
                status = "mixed_response_no_sham"
        elif statistics.median(mixed_aucs) >= 0.75 and active_med > idle_med:
            status = "weak_or_mixed"
        else:
            status = "not_confirmed"
        summary.append({
            "counter": counter, "mixed_runs": len(mixed), "sham_runs": len(sham),
            "mixed_auc_min": min(mixed_aucs),
            "mixed_auc_median": statistics.median(mixed_aucs),
            "mixed_active_median": active_med, "mixed_idle_median": idle_med,
            "sham_auc_median": sham_med, "sham_auc_max": sham_max,
            "dispatch_verified": dispatch_ok, "status": status,
        })
    fields = ["counter", "mixed_runs", "sham_runs", "mixed_auc_min", "mixed_auc_median",
              "mixed_active_median", "mixed_idle_median", "sham_auc_median", "sham_auc_max",
              "dispatch_verified", "status"]
    with (out_dir / "counter_scope_confirm_summary.csv").open("w", newline="", encoding="utf-8") as stream:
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
        "Cross-process TCC counter confirmation: mixed victim vs matched sham, more independent runs.",
        f"runs={len(run_rows)}; counters={len(summary)}",
        "status counts=" + json.dumps(status_counts, sort_keys=True),
        "",
        "counter, mixed_runs, sham_runs, mixed_auc_min, mixed_auc_median, "
        "mixed_active_median, mixed_idle_median, sham_auc_median, sham_auc_max, "
        "dispatch_verified, status",
    ]
    for row in summary:
        lines.append(
            f"{row['counter']}, {row['mixed_runs']}, {row['sham_runs']}, "
            f"{row['mixed_auc_min']}, {row['mixed_auc_median']}, {row['mixed_active_median']}, "
            f"{row['mixed_idle_median']}, {row['sham_auc_median']}, {row['sham_auc_max']}, "
            f"{row['dispatch_verified']}, {row['status']}")
    (out_dir / "report.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
