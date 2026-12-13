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


def main() -> int:
    parser = argparse.ArgumentParser(description="Analyze tcc_counter_visibility campaign results")
    parser.add_argument("campaign_dir", type=Path)
    args = parser.parse_args()
    out_dir = args.campaign_dir.resolve()
    if not out_dir.is_dir():
        parser.error(f"campaign directory does not exist: {out_dir}")
    run_rows = analyze_run_rows(out_dir)
    summary = summarize(run_rows)
    errors = [] if run_rows else [
        "No counter samples could be analyzed; inspect monitor logs and samples.csv."
    ]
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
    lines = [
        "# TCC device-counter cross-process access-pattern experiment",
        "",
        "Each row-level score is computed from a complete run; slots and samples are nested measurements.",
        "`read_t` reuses each address four times before advancing.",
        "`read_s` scans the working set before reusing addresses.",
        "`sham` uses matching randomized labels without victim kernels.",
        "The 1 MiB condition is a negative control because both patterns traverse the same addresses in the same effective order.",
        "Higher counter values predict active for `auc_high`; positive_delta is included in case the SDK returns cumulative samples.",
        "",
    ]
    for row in summary:
        lines.append(
            f"- {row['condition']} / {row['working_set_mib']} MiB / {row['counter']} / {row['feature']}: "
            f"n_runs={row['independent_runs']} median_run_AUC_high="
            f"{row['median_run_auc_high']:.3f} per_run={row['run_auc_high']}"
        )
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
