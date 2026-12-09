#!/usr/bin/env python3
"""Analyze within-allocation TCC profile changes caused by high address-bit flips."""

from __future__ import annotations

import argparse
import csv
import json
import math
import statistics
from collections import defaultdict
from pathlib import Path


def read_csv(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as stream:
        return list(csv.DictReader(stream))


def write_csv(path: Path, rows: list[dict], fields: list[str]) -> None:
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def profile(values: list[float]) -> list[float] | None:
    positive = [max(value, 0.0) for value in values]
    total = sum(positive)
    if total <= 0:
        return None
    return [value / total for value in positive]


def cosine(left: list[float], right: list[float]) -> float | None:
    left_norm = math.sqrt(sum(value * value for value in left))
    right_norm = math.sqrt(sum(value * value for value in right))
    if left_norm == 0 or right_norm == 0:
        return None
    return sum(a * b for a, b in zip(left, right)) / (left_norm * right_norm)


def l1(left: list[float], right: list[float]) -> float:
    return sum(abs(a - b) for a, b in zip(left, right))


def median(values: list[float]) -> float:
    return statistics.median(values) if values else float("nan")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("experiment_dir", type=Path)
    args = parser.parse_args()
    root = args.experiment_dir.resolve()
    plan_path = root / "plan.json"
    delta_path = root / "tcc_feasibility_deltas.csv"
    if not plan_path.is_file() or not delta_path.is_file():
        parser.error(f"expected plan.json and tcc_feasibility_deltas.csv in {root}")
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    residues = [int(value) for value in plan["residues_bytes"]]
    bits = [int(value) for value in plan["flipped_address_bits"]]

    raw_vectors: dict[tuple[str, int, int, int], list[float]] = defaultdict(lambda: [0.0] * 32)
    for row in read_csv(delta_path):
        key = (
            row["run_id"],
            int(row["buffer_id"]),
            int(row["repeat"]),
            int(row["base_offset_bytes"]),
        )
        raw_vectors[key][int(row["dimension_instance_ordinal"])] = float(
            row["tcc_read_read_minus_control"]
        )

    candidate_profiles = {key: profile(vector) for key, vector in raw_vectors.items()}
    completed_runs = sorted({
        marker.parent.parent.name
        for marker in root.glob("run_*/attempt_*/complete.json")
    })
    comparisons = []
    run_rows = []
    for run_id in completed_runs:
        for bit in bits:
            per_run = []
            for buffer_id in range(int(plan["allocations_per_run"])):
                for residue in residues:
                    baseline_offset = residue
                    flipped_offset = residue + (1 << bit)
                    for repeat in range(1, int(plan["repeats_per_pattern_allocation"]) + 1):
                        baseline = candidate_profiles.get(
                            (run_id, buffer_id, repeat, baseline_offset)
                        )
                        flipped = candidate_profiles.get(
                            (run_id, buffer_id, repeat, flipped_offset)
                        )
                        if baseline is None or flipped is None:
                            continue
                        baseline_ordinal = max(range(32), key=baseline.__getitem__)
                        flipped_ordinal = max(range(32), key=flipped.__getitem__)
                        pair = {
                            "run_id": run_id,
                            "bit": bit,
                            "residue_bytes": residue,
                            "buffer_id": buffer_id,
                            "repeat": repeat,
                            "baseline_offset_bytes": baseline_offset,
                            "flipped_offset_bytes": flipped_offset,
                            "baseline_dominant_ordinal": baseline_ordinal,
                            "flipped_dominant_ordinal": flipped_ordinal,
                            "dominant_ordinal_changed": baseline_ordinal != flipped_ordinal,
                            "profile_L1": l1(baseline, flipped),
                            "profile_cosine": cosine(baseline, flipped),
                        }
                        comparisons.append(pair)
                        per_run.append(pair)
            change_rate = (
                sum(bool(row["dominant_ordinal_changed"]) for row in per_run) / len(per_run)
                if per_run else float("nan")
            )
            run_rows.append(
                {
                    "run_id": run_id,
                    "bit": bit,
                    "valid_pairs": len(per_run),
                    "dominant_ordinal_change_fraction": change_rate,
                    "median_profile_L1": median([row["profile_L1"] for row in per_run]),
                    "median_profile_cosine": median(
                        [row["profile_cosine"] for row in per_run
                         if row["profile_cosine"] is not None]
                    ),
                }
            )

    summary_rows = []
    lines = [
        "MI210 TCC high-address-bit scan",
        f"completed_runs={len(completed_runs)} planned_runs={plan['runs']}",
        f"baseline_residues={len(residues)} flipped_bits={','.join(map(str, bits))}",
        "Each candidate is a single 32-bit address broadcast to 65,536 lanes; profile vectors are positive-part normalized TCC_READ(read-control).",
        "Independent statistical unit: complete run. Allocations, residues, and repeats are nested measurements, not independent runs.",
        "Ordinal values are profiler instance ordinals; this analysis measures relative changes and does not identify a physical TCC number or recover the hash function.",
        "",
        "Per-bit results (run-level fractions are descriptive; only four independent runs are planned):",
    ]
    for bit in bits:
        rows = [row for row in run_rows if int(row["bit"]) == bit]
        fractions = [float(row["dominant_ordinal_change_fraction"]) for row in rows
                     if not math.isnan(float(row["dominant_ordinal_change_fraction"]))]
        valid = sum(int(row["valid_pairs"]) for row in rows)
        mean_fraction = statistics.fmean(fractions) if fractions else float("nan")
        summary_rows.append(
            {
                "bit": bit,
                "complete_runs": len(fractions),
                "valid_nested_pairs": valid,
                "mean_run_change_fraction": mean_fraction,
                "min_run_change_fraction": min(fractions) if fractions else float("nan"),
                "max_run_change_fraction": max(fractions) if fractions else float("nan"),
                "median_run_profile_L1": median(
                    [float(row["median_profile_L1"]) for row in rows
                     if not math.isnan(float(row["median_profile_L1"]))]
                ),
                "median_run_profile_cosine": median(
                    [float(row["median_profile_cosine"]) for row in rows
                     if not math.isnan(float(row["median_profile_cosine"]))]
                ),
            }
        )
        lines.append(
            f"bit {bit}: runs={len(fractions)} nested_pairs={valid} "
            f"mean_run_ordinal_change={mean_fraction:.3f} "
            f"run_range=[{min(fractions):.3f},{max(fractions):.3f}] "
            f"median_profile_L1={summary_rows[-1]['median_run_profile_L1']:.3f} "
            f"median_profile_cosine={summary_rows[-1]['median_run_profile_cosine']:.3f}"
            if fractions else f"bit {bit}: no valid paired profiles"
        )
    lines.extend(
        [
            "",
            "Interpretation:",
            "- A high within-run ordinal change rate shows that flipping this address bit changes the dominant observed counter ordinal for the tested allocation and probe.",
            "- It does not by itself prove a physical TCC route change: profiler ordinal semantics, page placement, cache effects, and counter attribution remain relevant.",
            "- Prioritize bits whose effect repeats across all complete runs and both allocations; confirm those candidates with a fresh, preregistered run before contention experiments.",
        ]
    )
    write_csv(
        root / "address_bit_pairs.csv",
        comparisons,
        ["run_id", "bit", "residue_bytes", "buffer_id", "repeat",
         "baseline_offset_bytes", "flipped_offset_bytes", "baseline_dominant_ordinal",
         "flipped_dominant_ordinal", "dominant_ordinal_changed", "profile_L1",
         "profile_cosine"],
    )
    write_csv(
        root / "address_bit_run_summary.csv",
        run_rows,
        ["run_id", "bit", "valid_pairs", "dominant_ordinal_change_fraction",
         "median_profile_L1", "median_profile_cosine"],
    )
    write_csv(
        root / "address_bit_summary.csv",
        summary_rows,
        ["bit", "complete_runs", "valid_nested_pairs", "mean_run_change_fraction",
         "min_run_change_fraction", "max_run_change_fraction", "median_run_profile_L1",
         "median_run_profile_cosine"],
    )
    (root / "address_bit_analysis.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(root / "address_bit_analysis.txt")
    print(root / "address_bit_summary.csv")
    return 0 if len(completed_runs) == int(plan["runs"]) else 1


if __name__ == "__main__":
    raise SystemExit(main())
