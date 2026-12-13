#!/usr/bin/env python3
"""Summarize counter visibility pilot using complete runs as independent units."""

from __future__ import annotations

import argparse
import csv
import json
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


def read_schedule(path: Path) -> list[tuple[str, float]]:
    with path.open(newline="", encoding="utf-8") as stream:
        return [(row["label"], float(row["seconds"]))
                for row in csv.DictReader(stream)]


def read_signals(path: Path) -> dict[str, dict[int, tuple[int, float]]]:
    # One profile sample contains one record per counter instance; aggregate
    # those values to a device-wide total for each named counter.
    sums: dict[tuple[str, int], tuple[int, float]] = {}
    with path.open(newline="", encoding="utf-8") as stream:
        for row in csv.DictReader(stream):
            name = row["counter"]
            sample = int(row["sample"])
            epoch = int(row["epoch_ns"])
            value = float(row["value"])
            key = (name, sample)
            old_epoch, old_value = sums.get(key, (epoch, 0.0))
            sums[key] = (max(old_epoch, epoch), old_value + value)
    result: dict[str, dict[int, tuple[int, float]]] = {}
    for (name, sample), value in sums.items():
        result.setdefault(name, {})[sample] = value
    return result


def slot_feature_values(start_epoch: float, slots: list[tuple[str, float]],
                        samples: dict[int, tuple[int, float]],
                        transform: str) -> tuple[list[float], list[float]]:
    ordered = sorted(samples.items())
    if transform == "positive_delta":
        transformed: dict[int, tuple[int, float]] = {}
        previous: float | None = None
        for sample_id, (timestamp, value) in ordered:
            delta = 0.0 if previous is None else max(0.0, value - previous)
            transformed[sample_id] = (timestamp, delta)
            previous = value
        samples = transformed

    active: list[float] = []
    idle: list[float] = []
    slot_start = start_epoch
    for label, duration in slots:
        lower = int((slot_start + 0.15 * duration) * 1e9)
        upper = int((slot_start + 0.85 * duration) * 1e9)
        values = [value for _, (timestamp, value) in samples.items()
                  if lower <= timestamp <= upper]
        if values:
            target = active if label == "active" else idle
            target.append(statistics.median(values))
        slot_start += duration
    return active, idle


def analyze_run_rows(out_dir: Path) -> list[dict]:
    run_rows = []
    for run_dir in sorted(path for path in out_dir.iterdir()
                          if path.is_dir()):
        complete_path = run_dir / "complete.json"
        samples_path = run_dir / "samples.csv"
        if not complete_path.is_file() or not samples_path.is_file():
            continue
        metadata = json.loads(complete_path.read_text(encoding="utf-8"))
        start_epoch = float(metadata["start_epoch"])
        slots = read_schedule(run_dir / "schedule.csv")
        signals = read_signals(samples_path)
        for counter_name, samples in sorted(signals.items()):
            for transform in ("raw", "positive_delta"):
                active, idle = slot_feature_values(start_epoch, slots, samples, transform)
                score = auc_high(active, idle)
                if score is None:
                    continue
                run_rows.append({
                    "run_id": run_dir.name,
                    "condition": metadata["condition"],
                    "working_set_mib": metadata.get("working_set_mib", ""),
                    "counter": counter_name,
                    "feature": transform,
                    "active_slots_with_samples": len(active),
                    "idle_slots_with_samples": len(idle),
                    "active_median": median(active),
                    "idle_median": median(idle),
                    "auc_high": score,
                })
    return run_rows


def summarize(run_rows: list[dict]) -> list[dict]:
    summary = []
    keys = sorted({(r["condition"], r["working_set_mib"], r["counter"], r["feature"])
                   for r in run_rows})
    for condition, working_set_mib, counter_name, feature in keys:
        rows = [r for r in run_rows if
                (r["condition"], r["working_set_mib"], r["counter"], r["feature"])
                == (condition, working_set_mib, counter_name, feature)]
        aucs = [float(r["auc_high"]) for r in rows]
        summary.append({
            "condition": condition, "working_set_mib": working_set_mib,
            "counter": counter_name, "feature": feature,
            "independent_runs": len(rows), "median_run_auc_high": median(aucs),
            "run_auc_high": [round(x, 6) for x in aucs],
        })
    return summary


def summarize_patterns(run_rows: list[dict]) -> list[dict]:
    """Compare active-slot features across independent victim processes."""
    values: dict[str, dict[str, list[float]]] = {}
    for row in run_rows:
        if row["counter"] != "TCC_BUSY" or row["feature"] != "positive_delta":
            continue
        condition = row["condition"]
        if condition not in ("read_t", "read_s", "sham"):
            continue
        size = str(row["working_set_mib"])
        values.setdefault(size, {}).setdefault(condition, []).append(
            float(row["active_median"]))
    output = []
    for size, groups in sorted(values.items(), key=lambda item: int(item[0])):
        t = groups.get("read_t", [])
        s = groups.get("read_s", [])
        sham = groups.get("sham", [])
        if len(t) < 2 or len(s) < 2:
            continue
        auc_s_high = auc_high(s, t)
        correct = 0
        tests = 0
        # Leave one entire process out at a time. Fit only if training ranges
        # are separable, then classify the held-out process.
        for held in range(len(t)):
            train_t = t[:held] + t[held + 1:]
            train_s = s
            if max(train_t) < min(train_s):
                threshold = (max(train_t) + min(train_s)) / 2
                correct += t[held] < threshold
                tests += 1
        for held in range(len(s)):
            train_t = t
            train_s = s[:held] + s[held + 1:]
            if max(train_t) < min(train_s):
                threshold = (max(train_t) + min(train_s)) / 2
                correct += s[held] > threshold
                tests += 1
        output.append({
            "working_set_mib": int(size), "independent_runs_per_pattern": min(len(t), len(s)),
            "TCC_BUSY_positive_delta_auc_S_high": auc_s_high,
            "read_t_active_median": median(t), "read_s_active_median": median(s),
            "read_t_range_min": min(t), "read_t_range_max": max(t),
            "read_s_range_min": min(s), "read_s_range_max": max(s),
            "leave_one_run_out_correct": correct,
            "leave_one_run_out_total": tests,
            "leave_one_run_out_tested": tests == len(t) + len(s),
            "sham_median": median(sham),
            "sham_run_auc_median": median([
                float(r["auc_high"]) for r in run_rows
                if r["condition"] == "sham" and str(r["working_set_mib"]) == size
                and r["counter"] == "TCC_BUSY" and r["feature"] == "positive_delta"]),
        })
    return output


def main() -> int:
    parser = argparse.ArgumentParser(description="Analyze tcc_counter_visibility campaign results")
    parser.add_argument("campaign_dir", type=Path)
    parser.add_argument("--train-summary", type=Path,
                        help="optional prior campaign counter_visibility_run_summary.csv for frozen-threshold evaluation")
    args = parser.parse_args()
    out_dir = args.campaign_dir.resolve()
    if not out_dir.is_dir():
        parser.error(f"campaign directory does not exist: {out_dir}")
    run_rows = analyze_run_rows(out_dir)
    summary = summarize(run_rows)
    pattern_rows = summarize_patterns(run_rows)
    frozen_rows = []
    if args.train_summary:
        train = list(csv.DictReader(args.train_summary.open(newline="", encoding="utf-8")))
        train_by_size: dict[str, dict[str, list[float]]] = {}
        for row in train:
            if row.get("counter") == "TCC_BUSY" and row.get("feature") == "positive_delta":
                if row.get("condition") in ("read_t", "read_s"):
                    train_by_size.setdefault(str(row["working_set_mib"]), {}).setdefault(
                        row["condition"], []).append(float(row["active_median"]))
        test_by_size: dict[str, dict[str, list[float]]] = {}
        for row in run_rows:
            if row["counter"] == "TCC_BUSY" and row["feature"] == "positive_delta":
                if row["condition"] in ("read_t", "read_s"):
                    test_by_size.setdefault(str(row["working_set_mib"]), {}).setdefault(
                        row["condition"], []).append(float(row["active_median"]))
        for size in sorted(set(train_by_size) & set(test_by_size), key=int):
            tr_t = train_by_size[size].get("read_t", [])
            tr_s = train_by_size[size].get("read_s", [])
            if not tr_t or not tr_s or max(tr_t) >= min(tr_s):
                frozen_rows.append(dict(working_set_mib=size, threshold=None,
                                        training_separable=False, correct=0, total=0))
                continue
            threshold = (max(tr_t) + min(tr_s)) / 2
            te_t = test_by_size[size].get("read_t", [])
            te_s = test_by_size[size].get("read_s", [])
            frozen_rows.append(dict(working_set_mib=size, threshold=threshold,
                                    training_separable=True,
                                    correct=sum(x < threshold for x in te_t) +
                                            sum(x > threshold for x in te_s),
                                    total=len(te_t) + len(te_s)))
    errors = [] if run_rows else [
        "No counter samples could be analyzed; inspect monitor logs and samples.csv."
    ]
    monitor_logs = list(out_dir.glob("*/monitor.log"))
    perfmon_warnings = sum(
        "capability SYS_PERFMON" in path.read_text(encoding="utf-8", errors="replace")
        for path in monitor_logs)
    environment_path = out_dir / "environment.json"
    environment = json.loads(environment_path.read_text(encoding="utf-8")) if environment_path.is_file() else {}
    with (out_dir / "counter_visibility_run_summary.csv").open(
            "w", newline="", encoding="utf-8") as stream:
        fields = ("run_id", "condition", "working_set_mib", "counter", "feature",
                  "active_slots_with_samples", "idle_slots_with_samples",
                  "active_median", "idle_median", "auc_high")
        writer = csv.DictWriter(stream, fieldnames=fields, extrasaction="ignore",
                                lineterminator="\n")
        writer.writeheader()
        for row in run_rows:
            writer.writerow(row)
    summary_path = out_dir / "counter_visibility_summary.json"
    summary_path.write_text(json.dumps({"summary": summary, "errors": errors},
                                       indent=2, sort_keys=True) + "\n",
                            encoding="utf-8")
    with (out_dir / "pattern_run_summary.csv").open("w", newline="", encoding="utf-8") as stream:
        fields = ("working_set_mib", "independent_runs_per_pattern",
                  "TCC_BUSY_positive_delta_auc_S_high", "read_t_active_median",
                  "read_s_active_median", "read_t_range_min", "read_t_range_max",
                  "read_s_range_min", "read_s_range_max",
                  "leave_one_run_out_correct", "leave_one_run_out_total",
                  "leave_one_run_out_tested",
                  "sham_median", "sham_run_auc_median")
        writer = csv.DictWriter(stream, fieldnames=fields, lineterminator="\n")
        writer.writeheader()
        writer.writerows(pattern_rows)
    if args.train_summary:
        with (out_dir / "frozen_threshold_summary.csv").open(
                "w", newline="", encoding="utf-8") as stream:
            fields = ("working_set_mib", "threshold", "training_separable", "correct", "total")
            writer = csv.DictWriter(stream, fieldnames=fields, lineterminator="\n")
            writer.writeheader()
            writer.writerows(frozen_rows)
    lines = [
        "# TCC device-counter cross-process access-pattern experiment",
        "",
        "Each row-level score is computed from a complete run; slots and samples are nested measurements.",
        "`read_t` reuses each address four times before advancing.",
        "`read_s` scans the working set before reusing addresses.",
        "`sham` uses matching randomized labels without victim kernels.",
        "The 1 MiB condition is a negative control because both patterns traverse the same addresses in the same effective order.",
        "Higher counter values predict active for `auc_high`; positive_delta is included in case the SDK returns cumulative samples.",
        "Pattern AUC and leave-one-run-out thresholds use each complete process run as the unit.",
        f"Sampler logs with SYS_PERFMON lock warning: {perfmon_warnings}/{len(monitor_logs)}.",
        f"Sampler effective capabilities: {environment.get('CapEff', 'unavailable')}.",
        "Counter values were collected without exclusive GPU profiling lock when the warning was present; interpret the result under this degraded device-wide collection mode.",
        "",
    ]
    for row in summary:
        lines.append(
            f"- {row['condition']} / {row['working_set_mib']} MiB / {row['counter']} / {row['feature']}: "
            f"n_runs={row['independent_runs']} median_run_AUC_high="
            f"{row['median_run_auc_high']:.3f} per_run={row['run_auc_high']}"
        )
    lines.extend(["", "## Cross-run access-pattern comparison", ""])
    for row in pattern_rows:
        lines.append(
            f"- {row['working_set_mib']} MiB TCC_BUSY positive-delta active median: "
            f"T={row['read_t_active_median']:.6g}, S={row['read_s_active_median']:.6g}; "
            f"AUC(S higher)={row['TCC_BUSY_positive_delta_auc_S_high']:.3f}; "
            f"leave-one-run-out={row['leave_one_run_out_correct']}/"
            f"{row['leave_one_run_out_total']}; sham median={row['sham_median']:.6g}."
        )
    if args.train_summary:
        lines.extend(["", f"## Frozen threshold from {args.train_summary}", ""])
        for row in frozen_rows:
            lines.append(f"- {row['working_set_mib']} MiB: threshold={row['threshold']}, "
                         f"training_separable={row['training_separable']}, "
                         f"held_out={row['correct']}/{row['total']}.")
    if errors:
        lines.extend(["", "## Analysis notes", "", *[f"- {e}" for e in errors]])
    (out_dir / "analysis.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    archive_path = out_dir.with_suffix(".tar.gz")
    with tarfile.open(archive_path, "w:gz") as archive:
        archive.add(out_dir, arcname=out_dir.name)
    print(out_dir / "analysis.txt")
    print(archive_path)
    return 0 if summary else 1


if __name__ == "__main__":
    raise SystemExit(main())
