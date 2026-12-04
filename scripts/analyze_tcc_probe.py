#!/usr/bin/env python3
"""Analyze run-level timing differences for the exploratory TCC offset matrix."""
import bisect
import csv
import json
from pathlib import Path
import random
import statistics


def auc_high(active, idle):
    if not active or not idle:
        return float("nan")
    ordered = sorted(idle)
    wins = 0.0
    for value in active:
        left = bisect.bisect_left(ordered, value)
        right = bisect.bisect_right(ordered, value)
        wins += left + 0.5 * (right - left)
    return wins / (len(active) * len(idle))


def percentile(values, q):
    ordered = sorted(values)
    if not ordered:
        return float("nan")
    position = (len(ordered) - 1) * q
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)


def run_cells(root, item):
    complete_path = root / item["id"] / "complete.json"
    if not complete_path.exists():
        return {}
    complete = json.loads(complete_path.read_text(encoding="utf-8"))
    csv_path = root / item["id"] / complete["attempt"] / "probe.csv"
    cells = {}
    with csv_path.open(newline="", encoding="utf-8") as source:
        for row in csv.DictReader(source):
            offset = int(row["probe_offset_index"])
            label = int(row["label"])
            cells.setdefault(offset, {0: [], 1: []})[label].append(float(row["elapsed_us"]))
    results = {}
    for offset, values in cells.items():
        active, idle = values[1], values[0]
        if len(active) < 10 or len(idle) < 10:
            continue
        results[offset] = {
            "active_n": len(active), "idle_n": len(idle),
            "active_median_us": statistics.median(active),
            "idle_median_us": statistics.median(idle),
            "delta_us": statistics.median(active) - statistics.median(idle),
            "auc_high": auc_high(active, idle),
        }
    return results


def bootstrap_ci(values, seed, samples=5000):
    if not values:
        return float("nan"), float("nan")
    rng = random.Random(seed)
    estimates = [statistics.median(rng.choices(values, k=len(values))) for _ in range(samples)]
    return percentile(estimates, 0.025), percentile(estimates, 0.975)


def analyze(root):
    root = Path(root)
    plan = json.loads((root / "plan.json").read_text(encoding="utf-8"))
    groups = {}
    completed = 0
    for item in plan["trials"]:
        cell_results = run_cells(root, item)
        if not cell_results:
            continue
        completed += 1
        if item["condition"] == "sham":
            key = ("sham", -1)
        else:
            key = ("victim_read", int(item["victim_offset_index"]))
        for probe_offset, result in cell_results.items():
            groups.setdefault((key[0], key[1], probe_offset), []).append(result)

    rows = []
    for (condition, victim_offset, probe_offset), runs in sorted(groups.items()):
        deltas = [run["delta_us"] for run in runs]
        low, high = bootstrap_ci(deltas, 1600 + (victim_offset + 1) * 37 + probe_offset)
        rows.append({
            "condition": condition,
            "victim_offset_index": victim_offset,
            "victim_offset_bytes": None if victim_offset < 0 else victim_offset * 256,
            "probe_offset_index": probe_offset,
            "probe_offset_bytes": probe_offset * 256,
            "independent_runs": len(runs),
            "median_delta_us": statistics.median(deltas),
            "bootstrap_ci95_low_us": low,
            "bootstrap_ci95_high_us": high,
            "positive_run_fraction": sum(delta > 0 for delta in deltas) / len(deltas),
            "median_auc_high": statistics.median(run["auc_high"] for run in runs),
            "median_active_samples_per_run": statistics.median(run["active_n"] for run in runs),
            "median_idle_samples_per_run": statistics.median(run["idle_n"] for run in runs),
        })

    map_path = root / "mapping.csv"
    columns = list(rows[0]) if rows else [
        "condition", "victim_offset_index", "victim_offset_bytes", "probe_offset_index",
        "probe_offset_bytes", "independent_runs", "median_delta_us", "bootstrap_ci95_low_us",
        "bootstrap_ci95_high_us", "positive_run_fraction", "median_auc_high",
        "median_active_samples_per_run", "median_idle_samples_per_run"]
    with map_path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=columns, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)

    active_rows = [row for row in rows if row["condition"] == "victim_read"]
    top = sorted(active_rows, key=lambda row: row["median_delta_us"], reverse=True)[:12]
    sham = [row for row in rows if row["condition"] == "sham"]
    lines = [
        "MI210 CDNA2 TCC/L2 candidate-offset contention screen",
        f"Completed runs with usable probe samples: {completed}/{len(plan['trials'])}",
        f"Offset pairs with enough samples: {len(active_rows)} active, {len(sham)} sham",
        "Independent unit: a complete run; windows and individual probes are not independent replicates.",
        "Exploratory only: the 32 offsets are candidates based on 256B spacing, not confirmed TCC channel IDs.",
        "The maximum-ranked pair is selected from 1024 comparisons and is not confirmatory evidence.",
        "A separate, preselected follow-up is required to validate any apparent channel match.",
        "",
        "Top active-minus-idle pairs (ranked for screening only):",
    ]
    for row in top:
        lines.append(
            f"  victim={row['victim_offset_index']:02d} probe={row['probe_offset_index']:02d} "
            f"n={row['independent_runs']} delta={row['median_delta_us']:+.3f}us "
            f"CI95=[{row['bootstrap_ci95_low_us']:+.3f},{row['bootstrap_ci95_high_us']:+.3f}] "
            f"positive={row['positive_run_fraction']:.3f} AUC_high={row['median_auc_high']:.3f}")
    if sham:
        sham_deltas = [row["median_delta_us"] for row in sham]
        lines += [
            "",
            f"Sham pseudo-label median across offsets: {statistics.median(sham_deltas):+.3f}us; "
            f"positive offset fraction={sum(x > 0 for x in sham_deltas) / len(sham_deltas):.3f}.",
        ]
    lines += [
        "",
        "Interpretation guardrails:",
        "- A positive timing difference does not by itself identify TCC as the cause; GPU scheduling and other shared resources remain alternatives.",
        "- The timing probe uses its own GPU allocation and does not read victim data.",
        "- Use per-channel ROCm counters, when available, to validate the proposed mapping; do not treat counters as attacker capabilities.",
    ]
    text = "\n".join(lines) + "\n"
    (root / "analysis.txt").write_text(text, encoding="utf-8")
    summary = {
        "completed_usable_runs": completed,
        "planned_runs": len(plan["trials"]),
        "active_mapping_rows": len(active_rows),
        "sham_mapping_rows": len(sham),
        "top_pairs": top,
        "note": "Exploratory screen; independent unit is a complete run.",
    }
    (root / "analysis.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return text


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("campaign_dir", type=Path)
    args = parser.parse_args()
    print(analyze(args.campaign_dir), end="")
