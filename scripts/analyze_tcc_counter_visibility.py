#!/usr/bin/env python3
"""Summarize counter visibility pilot using complete runs as independent units."""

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


def bootstrap_median_difference(positive: list[float], negative: list[float],
                                repetitions: int = 20000,
                                seed: int = 20261214) -> tuple[float, float]:
    """Percentile CI for median(positive)-median(negative), resampling runs."""
    rng = random.Random(seed)
    differences = []
    for _ in range(repetitions):
        sample_negative = [rng.choice(negative) for _ in negative]
        sample_positive = [rng.choice(positive) for _ in positive]
        differences.append(statistics.median(sample_positive) -
                           statistics.median(sample_negative))
    differences.sort()
    lower = differences[int(0.025 * repetitions)]
    upper = differences[min(repetitions - 1,
                            int(0.975 * repetitions) - 1)]
    return lower, upper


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


def read_active_dispatches(path: Path) -> list[int]:
    if not path.is_file():
        return []
    with path.open(newline="", encoding="utf-8") as stream:
        return [int(row["kernel_dispatches"])
                for row in csv.DictReader(stream) if row["label"] == "active"]


def read_active_work(path: Path) -> list[tuple[int, float | None, int, float]]:
    """Return active-slot dispatch counts, host time, and sampled HIP event time."""
    if not path.is_file():
        return []
    with path.open(newline="", encoding="utf-8") as stream:
        rows = csv.DictReader(stream)
        if "host_work_elapsed_us" not in (rows.fieldnames or []):
            return []
        return [(int(row["kernel_dispatches"]),
                 float(row["host_work_elapsed_us"]),
                 int(row.get("gpu_event_sample_count") or 0),
                 float(row.get("gpu_event_elapsed_us") or 0.0))
                for row in rows if row["label"] == "active"]


def slot_event_totals(start_epoch: float, slots: list[tuple[str, float]],
                      samples: dict[int, tuple[int, float]]) -> tuple[float, float]:
    """Attribute monotonic counter increments to active or idle slots."""
    ordered = sorted(samples.items())
    active_delta = 0.0
    idle_delta = 0.0
    previous_value: float | None = None
    slot_index = 0
    slot_start = start_epoch
    for _, (timestamp, value) in ordered:
        if previous_value is not None:
            delta = max(0.0, value - previous_value)
            sample_epoch = timestamp / 1e9
            while (slot_index < len(slots) and
                   sample_epoch >= slot_start + slots[slot_index][1]):
                slot_start += slots[slot_index][1]
                slot_index += 1
            if (delta and slot_index < len(slots) and
                    sample_epoch >= start_epoch):
                if slots[slot_index][0] == "active":
                    active_delta += delta
                else:
                    idle_delta += delta
        previous_value = value
    return active_delta, idle_delta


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
        active_dispatches = read_active_dispatches(run_dir / "victim.csv")
        active_work = read_active_work(run_dir / "victim.csv")
        active_dispatch_count = sum(active_dispatches)
        active_dispatch_median = median([float(x) for x in active_dispatches])
        active_host_work_us = sum(elapsed for count, elapsed, _, _ in active_work
                                  if count > 0 and elapsed is not None)
        active_host_work_us_per_dispatch = (
            active_host_work_us / active_dispatch_count
            if active_dispatch_count and active_work else None)
        active_gpu_event_samples = sum(count for _, _, count, _ in active_work)
        active_gpu_event_elapsed_us = sum(elapsed for _, _, _, elapsed in active_work)
        active_gpu_kernel_event_sample_mean_us = (
            active_gpu_event_elapsed_us / active_gpu_event_samples
            if active_gpu_event_samples else None)
        estimated_gpu_work_us = (
            active_gpu_kernel_event_sample_mean_us * active_dispatch_count
            if active_gpu_kernel_event_sample_mean_us is not None else None)
        active_seconds = sum(duration for label, duration in slots if label == "active")
        idle_seconds = sum(duration for label, duration in slots if label == "idle")
        for counter_name, samples in sorted(signals.items()):
            active_delta, idle_delta = slot_event_totals(start_epoch, slots, samples)
            corrected_delta_per_dispatch = (
                (active_delta - idle_delta * active_seconds / idle_seconds) /
                active_dispatch_count
                if active_dispatch_count and idle_seconds else None)
            corrected_delta_per_host_work_us = (
                (active_delta - idle_delta * active_seconds / idle_seconds) /
                active_host_work_us
                if active_host_work_us > 0 and idle_seconds else None)
            corrected_delta_per_gpu_work_us = (
                (active_delta - idle_delta * active_seconds / idle_seconds) /
                estimated_gpu_work_us
                if estimated_gpu_work_us and idle_seconds else None)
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
                    "active_dispatch_count": active_dispatch_count,
                    "active_dispatch_per_slot_median": active_dispatch_median,
                    "active_host_work_elapsed_us": active_host_work_us or None,
                    "active_host_work_us_per_dispatch": active_host_work_us_per_dispatch,
                    "active_gpu_event_samples": active_gpu_event_samples,
                    "active_gpu_event_elapsed_us": active_gpu_event_elapsed_us or None,
                    "active_gpu_kernel_event_sample_mean_us": active_gpu_kernel_event_sample_mean_us,
                    "active_counter_delta": active_delta,
                    "idle_counter_delta": idle_delta,
                    "active_minus_idle_delta_per_dispatch": corrected_delta_per_dispatch,
                    "active_minus_idle_delta_per_host_work_us": corrected_delta_per_host_work_us,
                    "active_minus_idle_delta_per_gpu_work_us": corrected_delta_per_gpu_work_us,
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
    """Compare read_t and read_s using whole runs as independent units."""
    values: dict[tuple[str, str, str], dict[str, list[dict]]] = {}
    for row in run_rows:
        condition = row["condition"]
        if condition not in ("read_t", "read_s", "sham"):
            continue
        key = (str(row["working_set_mib"]), row["counter"], row["feature"])
        values.setdefault(key, {}).setdefault(condition, []).append(row)

    def loo_threshold(t: list[float], s: list[float]) -> tuple[int, int, int]:
        correct = 0
        classified = 0
        total = len(t) + len(s)

        def classify(train_t: list[float], train_s: list[float], value: float,
                     expected: str) -> bool | None:
            median_t, median_s = median(train_t), median(train_s)
            if median_t == median_s:
                return None
            t_is_higher = median_t > median_s
            if t_is_higher and min(train_t) > max(train_s):
                threshold = (min(train_t) + max(train_s)) / 2
            elif not t_is_higher and max(train_t) < min(train_s):
                threshold = (max(train_t) + min(train_s)) / 2
            else:
                threshold = (median_t + median_s) / 2
            predicted_t = (value > threshold) == t_is_higher
            return predicted_t == (expected == "read_t")

        for held in range(len(t)):
            train_t = t[:held] + t[held + 1:]
            result = classify(train_t, s, t[held], "read_t")
            if result is not None:
                correct += result
                classified += 1
        for held in range(len(s)):
            train_t = t
            train_s = s[:held] + s[held + 1:]
            result = classify(train_t, train_s, s[held], "read_s")
            if result is not None:
                correct += result
                classified += 1
        return correct, classified, total

    output = []
    for (size, counter, feature), groups in sorted(
            values.items(), key=lambda item: (int(item[0][0]), item[0][1], item[0][2])):
        t_rows = groups.get("read_t", [])
        s_rows = groups.get("read_s", [])
        sham_rows = groups.get("sham", [])
        if len(t_rows) < 2 or len(s_rows) < 2:
            continue
        run_score_options = {
            "within_run_active_idle_auc": lambda row: float(row["auc_high"]),
            "active_minus_idle_median": lambda row: (
                float(row["active_median"]) - float(row["idle_median"])),
            "active_minus_idle_delta_per_dispatch": lambda row: row.get(
                "active_minus_idle_delta_per_dispatch"),
            "active_minus_idle_delta_per_host_work_us": lambda row: row.get(
                "active_minus_idle_delta_per_host_work_us"),
            "host_work_us_per_dispatch": lambda row: row.get(
                "active_host_work_us_per_dispatch"),
            "active_minus_idle_delta_per_estimated_gpu_work_us": lambda row: row.get(
                "active_minus_idle_delta_per_gpu_work_us"),
            "gpu_kernel_event_sample_mean_us": lambda row: row.get(
                "active_gpu_kernel_event_sample_mean_us"),
        }
        for score_name, score_fn in run_score_options.items():
            if score_name in ("active_minus_idle_delta_per_dispatch",
                              "active_minus_idle_delta_per_host_work_us",
                              "active_minus_idle_delta_per_estimated_gpu_work_us") and feature != "raw":
                continue
            t = [value for row in t_rows if (value := score_fn(row)) is not None]
            s = [value for row in s_rows if (value := score_fn(row)) is not None]
            sham = [value for row in sham_rows if (value := score_fn(row)) is not None]
            if len(t) < 2 or len(s) < 2:
                continue
            auc_s_high = auc_high(s, t)
            correct, classified, total = loo_threshold(t, s)
            ci_low, ci_high = bootstrap_median_difference(s, t)
            output.append({
                "working_set_mib": int(size), "counter": counter, "feature": feature,
                "run_score": score_name,
                "independent_runs_per_pattern": min(len(t), len(s)),
                "auc_read_s_higher": auc_s_high,
                "read_t_score_median": median(t), "read_s_score_median": median(s),
                "median_difference_read_s_minus_read_t": median(s) - median(t),
                "bootstrap95_difference_low": ci_low,
                "bootstrap95_difference_high": ci_high,
                "read_t_range_min": min(t), "read_t_range_max": max(t),
                "read_s_range_min": min(s), "read_s_range_max": max(s),
                "read_t_active_dispatches_per_run_median": median([
                    float(row["active_dispatch_count"]) for row in t_rows]),
                "read_s_active_dispatches_per_run_median": median([
                    float(row["active_dispatch_count"]) for row in s_rows]),
                "read_t_host_work_us_per_dispatch_median": median([
                    float(row["active_host_work_us_per_dispatch"])
                    for row in t_rows
                    if row.get("active_host_work_us_per_dispatch") is not None]),
                "read_s_host_work_us_per_dispatch_median": median([
                    float(row["active_host_work_us_per_dispatch"])
                    for row in s_rows
                    if row.get("active_host_work_us_per_dispatch") is not None]),
                "read_t_gpu_kernel_event_sample_mean_us_median": median([
                    float(row["active_gpu_kernel_event_sample_mean_us"])
                    for row in t_rows
                    if row.get("active_gpu_kernel_event_sample_mean_us") is not None]),
                "read_s_gpu_kernel_event_sample_mean_us_median": median([
                    float(row["active_gpu_kernel_event_sample_mean_us"])
                    for row in s_rows
                    if row.get("active_gpu_kernel_event_sample_mean_us") is not None]),
                "leave_one_run_out_correct": correct,
                "leave_one_run_out_classified": classified,
                "leave_one_run_out_total": total,
                "leave_one_run_out_accuracy_classified": (
                    correct / classified if classified else None),
                "sham_score_median": median(sham),
                "sham_active_idle_auc_median": median([
                    float(r["auc_high"]) for r in sham_rows]),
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
                  "active_median", "idle_median", "auc_high",
                  "active_dispatch_count", "active_dispatch_per_slot_median",
                  "active_host_work_elapsed_us", "active_host_work_us_per_dispatch",
                  "active_gpu_event_samples", "active_gpu_event_elapsed_us",
                  "active_gpu_kernel_event_sample_mean_us",
                  "active_counter_delta", "idle_counter_delta",
                  "active_minus_idle_delta_per_dispatch",
                  "active_minus_idle_delta_per_host_work_us",
                  "active_minus_idle_delta_per_gpu_work_us")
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
        fields = ("working_set_mib", "counter", "feature", "run_score",
                  "independent_runs_per_pattern", "auc_read_s_higher",
                  "read_t_score_median", "read_s_score_median",
                  "median_difference_read_s_minus_read_t",
                  "bootstrap95_difference_low", "bootstrap95_difference_high",
                  "read_t_range_min", "read_t_range_max",
                  "read_s_range_min", "read_s_range_max",
                  "read_t_active_dispatches_per_run_median",
                  "read_s_active_dispatches_per_run_median",
                  "read_t_host_work_us_per_dispatch_median",
                  "read_s_host_work_us_per_dispatch_median",
                  "read_t_gpu_kernel_event_sample_mean_us_median",
                  "read_s_gpu_kernel_event_sample_mean_us_median",
                  "leave_one_run_out_correct", "leave_one_run_out_classified",
                  "leave_one_run_out_total", "leave_one_run_out_accuracy_classified",
                  "sham_score_median", "sham_active_idle_auc_median")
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
        "Access-pattern summaries compare read_t and read_s using complete runs as units. Scores include within-run active-versus-idle AUC, active-minus-idle median, background-corrected counter increments per victim kernel dispatch, and increments normalized by host-loop or sampled HIP-event GPU-kernel time. Host elapsed time includes launch and synchronization overhead; HIP event timing is sampled and estimates kernel duration, not whole-workload device busy time. Leave-one-run-out learns direction and threshold from training runs only. Bootstrap confidence intervals resample whole runs, not slots or samples.",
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
        loo_accuracy = row["leave_one_run_out_accuracy_classified"]
        loo_text = (f"{row['leave_one_run_out_correct']}/"
                    f"{row['leave_one_run_out_classified']} correct; "
                    f"{row['leave_one_run_out_classified']}/"
                    f"{row['leave_one_run_out_total']} classifiable"
                    if loo_accuracy is not None else
                    f"not classifiable ({row['leave_one_run_out_classified']}/"
                    f"{row['leave_one_run_out_total']} runs had a trainable threshold)")
        host_t = row["read_t_host_work_us_per_dispatch_median"]
        host_s = row["read_s_host_work_us_per_dispatch_median"]
        gpu_t = row["read_t_gpu_kernel_event_sample_mean_us_median"]
        gpu_s = row["read_s_gpu_kernel_event_sample_mean_us_median"]
        lines.append(
            f"- {row['working_set_mib']} MiB / {row['counter']} / {row['feature']} "
            f"{row['run_score']}: T median={row['read_t_score_median']:.6g}, "
            f"S median={row['read_s_score_median']:.6g}; "
            f"median(S-T)={row['median_difference_read_s_minus_read_t']:.6g}, "
            f"bootstrap95=[{row['bootstrap95_difference_low']:.6g},"
            f"{row['bootstrap95_difference_high']:.6g}]; AUC(S higher)="
            f"{row['auc_read_s_higher']:.3f}; leave-one-run-out={loo_text}; "
            f"dispatches/run T={row['read_t_active_dispatches_per_run_median']:.0f}, "
            f"S={row['read_s_active_dispatches_per_run_median']:.0f}; "
            f"host_us/dispatch T={host_t if host_t is not None else 'n/a'}, "
            f"S={host_s if host_s is not None else 'n/a'}; "
            f"sampled_HIP_event_mean_us/kernel T={gpu_t if gpu_t is not None else 'n/a'}, "
            f"S={gpu_s if gpu_s is not None else 'n/a'}; "
            f"sham median={row['sham_score_median'] if row['sham_score_median'] is not None else 'n/a'}."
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
