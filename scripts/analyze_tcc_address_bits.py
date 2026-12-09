#!/usr/bin/env python3
"""Analyze within-allocation TCC profile changes caused by high address-bit flips."""

from __future__ import annotations

import argparse
import csv
import json
import math
import statistics
from collections import Counter, defaultdict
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

    raw_vectors: dict[tuple[str, int, int, int], dict[str, list[float]]] = defaultdict(
        lambda: {
            "tcc_read_read_minus_control": [0.0] * 32,
            "tcc_req_read_minus_control": [0.0] * 32,
            "tcc_busy_read_minus_control": [0.0] * 32,
        }
    )
    read_req_equal = True
    for row in read_csv(delta_path):
        key = (
            row["run_id"],
            int(row["buffer_id"]),
            int(row["repeat"]),
            int(row["base_offset_bytes"]),
        )
        ordinal = int(row["dimension_instance_ordinal"])
        for counter in raw_vectors[key]:
            raw_vectors[key][counter][ordinal] = float(row[counter])
        read_req_equal = read_req_equal and (
            float(row["tcc_read_read_minus_control"])
            == float(row["tcc_req_read_minus_control"])
        )

    candidate_profiles = {
        key: profile(counters["tcc_read_read_minus_control"])
        for key, counters in raw_vectors.items()
    }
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
                            "dominant_ordinal_xor": baseline_ordinal ^ flipped_ordinal,
                            "dominant_ordinal_delta_mod32": (flipped_ordinal - baseline_ordinal) % 32,
                            "profile_L1": l1(baseline, flipped),
                            "profile_cosine": cosine(baseline, flipped),
                            "profile_disjoint": l1(baseline, flipped) >= 2.0 - 1e-12,
                            "tcc_read_total_flip_minus_baseline": (
                                sum(raw_vectors[(run_id, buffer_id, repeat, flipped_offset)]
                                    ["tcc_read_read_minus_control"])
                                - sum(raw_vectors[(run_id, buffer_id, repeat, baseline_offset)]
                                      ["tcc_read_read_minus_control"])
                            ),
                            "tcc_req_total_flip_minus_baseline": (
                                sum(raw_vectors[(run_id, buffer_id, repeat, flipped_offset)]
                                    ["tcc_req_read_minus_control"])
                                - sum(raw_vectors[(run_id, buffer_id, repeat, baseline_offset)]
                                      ["tcc_req_read_minus_control"])
                            ),
                        }
                        comparisons.append(pair)
                        per_run.append(pair)
            change_rate = (
                sum(bool(row["dominant_ordinal_changed"]) for row in per_run) / len(per_run)
                if per_run else float("nan")
            )
            xor4_rate = (
                sum(int(row["dominant_ordinal_xor"]) == 4 for row in per_run) / len(per_run)
                if per_run else float("nan")
            )
            disjoint_rate = (
                sum(bool(row["profile_disjoint"]) for row in per_run) / len(per_run)
                if per_run else float("nan")
            )
            modal_xor_counts = Counter(int(row["dominant_ordinal_xor"]) for row in per_run)
            modal_xor, modal_xor_count = modal_xor_counts.most_common(1)[0] if per_run else ("", 0)
            read_total_diffs = [float(row["tcc_read_total_flip_minus_baseline"]) for row in per_run]
            run_rows.append(
                {
                    "run_id": run_id,
                    "bit": bit,
                    "valid_pairs": len(per_run),
                    "dominant_ordinal_change_fraction": change_rate,
                    "dominant_ordinal_xor4_fraction": xor4_rate,
                    "modal_ordinal_xor": modal_xor,
                    "modal_ordinal_xor_fraction": modal_xor_count / len(per_run) if per_run else float("nan"),
                    "profile_disjoint_fraction": disjoint_rate,
                    "median_profile_L1": median([row["profile_L1"] for row in per_run]),
                    "median_profile_cosine": median(
                        [row["profile_cosine"] for row in per_run
                         if row["profile_cosine"] is not None]
                    ),
                    "median_tcc_read_total_flip_minus_baseline": median(read_total_diffs),
                    "min_tcc_read_total_flip_minus_baseline": min(read_total_diffs) if read_total_diffs else float("nan"),
                    "max_tcc_read_total_flip_minus_baseline": max(read_total_diffs) if read_total_diffs else float("nan"),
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
        f"TCC_READ and TCC_REQ read-control delta vectors are identical across all rows: {read_req_equal} (therefore they are not independent corroboration in this dataset).",
        "",
        f"Per-bit results (run-level fractions are descriptive; {plan['runs']} independent runs are planned):",
    ]
    for bit in bits:
        rows = [row for row in run_rows if int(row["bit"]) == bit]
        fractions = [float(row["dominant_ordinal_change_fraction"]) for row in rows
                     if not math.isnan(float(row["dominant_ordinal_change_fraction"]))]
        valid = sum(int(row["valid_pairs"]) for row in rows)
        bit_pairs = [row for row in comparisons if int(row["bit"]) == bit]
        changed_count = sum(bool(row["dominant_ordinal_changed"]) for row in bit_pairs)
        xor4_count = sum(int(row["dominant_ordinal_xor"]) == 4 for row in bit_pairs)
        disjoint_count = sum(bool(row["profile_disjoint"]) for row in bit_pairs)
        all_total_diffs = [float(row["tcc_read_total_flip_minus_baseline"]) for row in bit_pairs]
        mean_fraction = statistics.fmean(fractions) if fractions else float("nan")
        xor4_fractions = [float(row["dominant_ordinal_xor4_fraction"]) for row in rows
                          if not math.isnan(float(row["dominant_ordinal_xor4_fraction"]))]
        disjoint_fractions = [float(row["profile_disjoint_fraction"]) for row in rows
                              if not math.isnan(float(row["profile_disjoint_fraction"]))]
        modal_xor_fractions = [float(row["modal_ordinal_xor_fraction"]) for row in rows
                               if not math.isnan(float(row["modal_ordinal_xor_fraction"]))]
        modal_xors_by_run = ",".join(
            f"{row['run_id']}:{row['modal_ordinal_xor']}" for row in rows
            if row["modal_ordinal_xor"] != ""
        )
        read_total_medians = [float(row["median_tcc_read_total_flip_minus_baseline"])
                              for row in rows
                              if not math.isnan(float(row["median_tcc_read_total_flip_minus_baseline"]))]
        summary_rows.append(
            {
                "bit": bit,
                "complete_runs": len(fractions),
                "valid_nested_pairs": valid,
                "nested_pairs_with_ordinal_change": changed_count,
                "nested_pairs_with_xor4": xor4_count,
                "nested_pairs_with_disjoint_profile": disjoint_count,
                "mean_run_change_fraction": mean_fraction,
                "min_run_change_fraction": min(fractions) if fractions else float("nan"),
                "max_run_change_fraction": max(fractions) if fractions else float("nan"),
                "mean_run_xor4_fraction": statistics.fmean(xor4_fractions) if xor4_fractions else float("nan"),
                "mean_run_modal_xor_fraction": statistics.fmean(modal_xor_fractions) if modal_xor_fractions else float("nan"),
                "run_modal_ordinal_xors": modal_xors_by_run,
                "mean_run_profile_disjoint_fraction": statistics.fmean(disjoint_fractions) if disjoint_fractions else float("nan"),
                "median_run_tcc_read_total_flip_minus_baseline": median(read_total_medians),
                "min_tcc_read_total_flip_minus_baseline": min(all_total_diffs) if all_total_diffs else float("nan"),
                "max_tcc_read_total_flip_minus_baseline": max(all_total_diffs) if all_total_diffs else float("nan"),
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
            f"changed={changed_count}/{valid} xor4={xor4_count}/{valid} "
            f"mean_run_xor4={summary_rows[-1]['mean_run_xor4_fraction']:.3f} "
            f"modal_xors={modal_xors_by_run} "
            f"mean_run_modal_xor_share={summary_rows[-1]['mean_run_modal_xor_fraction']:.3f} "
            f"disjoint={disjoint_count}/{valid} "
            f"median_profile_L1={summary_rows[-1]['median_run_profile_L1']:.3f} "
            f"median_profile_cosine={summary_rows[-1]['median_run_profile_cosine']:.3f} "
            f"median_total_read_delta={summary_rows[-1]['median_run_tcc_read_total_flip_minus_baseline']:.1f} "
            f"total_read_delta_range=[{summary_rows[-1]['min_tcc_read_total_flip_minus_baseline']:.0f},"
            f"{summary_rows[-1]['max_tcc_read_total_flip_minus_baseline']:.0f}]"
            if fractions else f"bit {bit}: no valid paired profiles"
        )
    lines.extend(
        [
            "",
            "Interpretation:",
            "- A high within-run ordinal change rate shows that flipping this address bit changes the dominant observed counter ordinal for the tested allocation and probe.",
            "- XOR and modulo-delta summaries are exploratory descriptions of the ordinal transformation; they do not prove a physical channel hash.",
            "- It does not by itself prove a physical TCC route change: profiler ordinal semantics, page placement, cache effects, and counter attribution remain relevant.",
            "- Prioritize bits whose effect repeats across all complete runs and both allocations; confirm those candidates with a fresh, preregistered run before contention experiments.",
        ]
    )
    write_csv(
        root / "address_bit_pairs.csv",
        comparisons,
        ["run_id", "bit", "residue_bytes", "buffer_id", "repeat",
         "baseline_offset_bytes", "flipped_offset_bytes", "baseline_dominant_ordinal",
         "flipped_dominant_ordinal", "dominant_ordinal_changed", "dominant_ordinal_xor",
         "dominant_ordinal_delta_mod32", "profile_L1", "profile_cosine", "profile_disjoint",
         "tcc_read_total_flip_minus_baseline", "tcc_req_total_flip_minus_baseline"],
    )
    write_csv(
        root / "address_bit_run_summary.csv",
        run_rows,
        ["run_id", "bit", "valid_pairs", "dominant_ordinal_change_fraction",
         "dominant_ordinal_xor4_fraction", "modal_ordinal_xor", "modal_ordinal_xor_fraction",
         "profile_disjoint_fraction", "median_profile_L1", "median_profile_cosine",
         "median_tcc_read_total_flip_minus_baseline", "min_tcc_read_total_flip_minus_baseline",
         "max_tcc_read_total_flip_minus_baseline"],
    )
    write_csv(
        root / "address_bit_summary.csv",
        summary_rows,
        ["bit", "complete_runs", "valid_nested_pairs", "nested_pairs_with_ordinal_change",
         "nested_pairs_with_xor4", "nested_pairs_with_disjoint_profile", "mean_run_change_fraction",
         "min_run_change_fraction", "max_run_change_fraction", "mean_run_xor4_fraction",
         "mean_run_modal_xor_fraction", "run_modal_ordinal_xors",
         "mean_run_profile_disjoint_fraction", "median_run_tcc_read_total_flip_minus_baseline",
         "min_tcc_read_total_flip_minus_baseline", "max_tcc_read_total_flip_minus_baseline",
         "median_run_profile_L1", "median_run_profile_cosine"],
    )
    (root / "address_bit_analysis.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(root / "address_bit_analysis.txt")
    print(root / "address_bit_summary.csv")
    return 0 if len(completed_runs) == int(plan["runs"]) else 1


if __name__ == "__main__":
    raise SystemExit(main())
