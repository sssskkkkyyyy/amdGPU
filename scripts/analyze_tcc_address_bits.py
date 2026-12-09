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


def modal_transition(
    rows: list[dict], bit: int, excluded_run: str | None = None
) -> tuple[dict[int, int], dict[int, tuple[int, float]]]:
    """Learn baseline-dominant -> flipped-dominant ordinal transitions."""
    counts: dict[int, Counter] = defaultdict(Counter)
    for row in rows:
        if int(row["bit"]) != bit or row["run_id"] == excluded_run:
            continue
        counts[int(row["baseline_dominant_ordinal"])][
            int(row["flipped_dominant_ordinal"])
        ] += 1
    mapping: dict[int, int] = {}
    stats: dict[int, tuple[int, float]] = {}
    for source, targets in counts.items():
        # Stable tie breaking makes the output reproducible and conservative.
        target, count = min(
            targets.items(), key=lambda item: (-item[1], item[0])
        )
        mapping[source] = target
        stats[source] = (sum(targets.values()), count / sum(targets.values()))
    return mapping, stats


def compose(left: tuple[int, ...], right: tuple[int, ...]) -> tuple[int, ...]:
    """Return left after right for permutations represented as lookup tuples."""
    return tuple(left[right[index]] for index in range(len(left)))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("experiment_dir", type=Path)
    parser.add_argument(
        "--reference-map", type=Path,
        help="optional frozen CSV map with bit,baseline_ordinal,predicted_flipped_ordinal columns",
    )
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

    # Learn conditional ordinal maps and evaluate them on whole held-out runs.
    ordinal_maps: dict[int, dict[int, int]] = {}
    ordinal_map_rows = []
    for bit in bits:
        mapping, map_stats = modal_transition(comparisons, bit)
        ordinal_maps[bit] = mapping
        for source in range(32):
            if source not in mapping:
                continue
            count, share = map_stats[source]
            ordinal_map_rows.append(
                {
                    "bit": bit,
                    "baseline_ordinal": source,
                    "predicted_flipped_ordinal": mapping[source],
                    "predicted_xor": source ^ mapping[source],
                    "training_pairs": count,
                    "modal_share": share,
                }
            )

    lopo_rows = []
    for bit in bits:
        for held_run in completed_runs:
            mapping, _ = modal_transition(comparisons, bit, excluded_run=held_run)
            held_pairs = [
                row for row in comparisons
                if int(row["bit"]) == bit and row["run_id"] == held_run
            ]
            correct = sum(
                mapping.get(int(row["baseline_dominant_ordinal"]))
                == int(row["flipped_dominant_ordinal"])
                for row in held_pairs
            )
            identity_correct = sum(
                int(row["baseline_dominant_ordinal"])
                == int(row["flipped_dominant_ordinal"])
                for row in held_pairs
            )
            raw_l1, mapped_l1, mapped_cosine = [], [], []
            secondary_correct = secondary_valid = 0
            for row in held_pairs:
                key = (
                    row["run_id"], int(row["buffer_id"]), int(row["repeat"]),
                    int(row["baseline_offset_bytes"]),
                )
                flipped_key = (*key[:3], int(row["flipped_offset_bytes"]))
                baseline_profile = candidate_profiles.get(key)
                flipped_profile = candidate_profiles.get(flipped_key)
                if baseline_profile is None or flipped_profile is None:
                    continue
                raw_l1.append(l1(baseline_profile, flipped_profile))
                if len(mapping) == 32 and len(set(mapping.values())) == 32:
                    mapped_profile = [0.0] * 32
                    for source, target in mapping.items():
                        mapped_profile[target] = baseline_profile[source]
                    mapped_l1.append(l1(mapped_profile, flipped_profile))
                    mapped_cosine.append(cosine(mapped_profile, flipped_profile))

                baseline_order = sorted(
                    (index for index, value in enumerate(baseline_profile) if value > 0),
                    key=baseline_profile.__getitem__, reverse=True,
                )
                flipped_order = sorted(
                    (index for index, value in enumerate(flipped_profile) if value > 0),
                    key=flipped_profile.__getitem__, reverse=True,
                )
                if len(baseline_order) >= 2 and len(flipped_order) >= 2:
                    secondary_valid += 1
                    secondary_correct += (
                        mapping.get(baseline_order[1]) == flipped_order[1]
                    )
            n_pairs = len(held_pairs)
            lopo_rows.append(
                {
                    "run_id": held_run,
                    "bit": bit,
                    "n_pairs": n_pairs,
                    "predicted_correct": correct,
                    "predicted_accuracy": correct / n_pairs if n_pairs else float("nan"),
                    "identity_correct": identity_correct,
                    "identity_accuracy": identity_correct / n_pairs if n_pairs else float("nan"),
                    "median_raw_profile_L1": median(raw_l1),
                    "median_mapped_profile_L1": median(mapped_l1),
                    "median_mapped_profile_cosine": median(mapped_cosine),
                    "secondary_correct": secondary_correct,
                    "secondary_valid": secondary_valid,
                    "secondary_accuracy": (
                        secondary_correct / secondary_valid if secondary_valid else float("nan")
                    ),
                    "training_map_is_permutation": (
                        len(mapping) == 32 and len(set(mapping.values())) == 32
                    ),
                }
            )

    structure_rows = []
    eligible_maps: dict[int, tuple[int, ...]] = {}
    for bit, mapping in ordinal_maps.items():
        is_complete = len(mapping) == 32
        is_bijective = is_complete and len(set(mapping.values())) == 32
        involution_count = (
            sum(mapping.get(mapping[source]) == source for source in range(32))
            if is_bijective else 0
        )
        is_involution = is_bijective and involution_count == 32
        structure_rows.append(
            {
                "bit": bit,
                "mapped_ordinals": len(mapping),
                "unique_targets": len(set(mapping.values())),
                "bijective": is_bijective,
                "involution_states": involution_count,
                "involution": is_involution,
            }
        )
        if is_involution and any(mapping[index] != index for index in range(32)):
            eligible_maps[bit] = tuple(mapping[index] for index in range(32))

    commute_rows = []
    bits_for_group = sorted(eligible_maps)
    for index, left_bit in enumerate(bits_for_group):
        for right_bit in bits_for_group[index + 1:]:
            left, right = eligible_maps[left_bit], eligible_maps[right_bit]
            commute_count = sum(
                compose(left, right)[state] == compose(right, left)[state]
                for state in range(32)
            )
            commute_rows.append(
                {
                    "left_bit": left_bit,
                    "right_bit": right_bit,
                    "commuting_states": commute_count,
                    "commute": commute_count == 32,
                }
            )

    group_size = 0
    orbit_sizes: list[int] = []
    if eligible_maps and all(row["commute"] for row in commute_rows):
        identity = tuple(range(32))
        closure = {identity}
        queue = [identity]
        generators = list(eligible_maps.values())
        while queue:
            current = queue.pop(0)
            for generator in generators:
                candidate = compose(generator, current)
                if candidate not in closure:
                    closure.add(candidate)
                    queue.append(candidate)
        group_size = len(closure)
        unseen = set(range(32))
        while unseen:
            seed = min(unseen)
            orbit = {permutation[seed] for permutation in closure}
            orbit_sizes.append(len(orbit))
            unseen -= orbit

    reference_rows = []
    if args.reference_map:
        ref_path = args.reference_map.resolve()
        if not ref_path.is_file():
            parser.error(f"reference map does not exist: {ref_path}")
        reference_maps: dict[int, dict[int, int]] = defaultdict(dict)
        for row in read_csv(ref_path):
            reference_maps[int(row["bit"])][int(row["baseline_ordinal"])] = int(
                row["predicted_flipped_ordinal"]
            )
        for bit in bits:
            reference = reference_maps.get(bit, {})
            for run_id in completed_runs:
                held_pairs = [
                    row for row in comparisons
                    if int(row["bit"]) == bit and row["run_id"] == run_id
                ]
                scored = [
                    row for row in held_pairs
                    if int(row["baseline_dominant_ordinal"]) in reference
                ]
                correct = sum(
                    reference[int(row["baseline_dominant_ordinal"])]
                    == int(row["flipped_dominant_ordinal"])
                    for row in scored
                )
                unchanged = sum(
                    int(row["baseline_dominant_ordinal"])
                    == int(row["flipped_dominant_ordinal"])
                    for row in scored
                )
                reference_rows.append(
                    {
                        "run_id": run_id,
                        "bit": bit,
                        "n_pairs": len(scored),
                        "reference_map_coverage": len(scored) / len(held_pairs)
                        if held_pairs else float("nan"),
                        "reference_predicted_correct": correct,
                        "reference_prediction_accuracy": correct / len(scored)
                        if scored else float("nan"),
                        "identity_correct": unchanged,
                        "identity_accuracy": unchanged / len(scored)
                        if scored else float("nan"),
                    }
                )

    lines.extend(
        [
            "",
            "Conditional dominant-ordinal mapping (exploratory):",
            "For each bit, the map is the modal flipped dominant ordinal conditioned on the baseline dominant ordinal.",
            "LOPO means leave one complete run out: fit the map on the other runs and score the held-out run.",
        ]
    )
    for bit in bits:
        rows = [row for row in lopo_rows if int(row["bit"]) == bit]
        scores = [float(row["predicted_accuracy"]) for row in rows]
        if rows:
            lines.append(
                f"bit {bit}: LOPO per-run top-ordinal accuracy="
                f"[{min(scores):.3f},{max(scores):.3f}] median={median(scores):.3f}; "
                f"identity baseline median={median([float(row['identity_accuracy']) for row in rows]):.3f}; "
                f"map states={len(ordinal_maps[bit])}/32"
            )
    if group_size:
        lines.append(
            f"Pooled involution maps: bits={','.join(map(str, sorted(eligible_maps)))}; "
            f"pairwise commute={all(row['commute'] for row in commute_rows)}; "
            f"generated transformations={group_size}; orbit_sizes={orbit_sizes}."
        )
        lines.append(
            "This permutation-group pattern is consistent with a hidden relabeling of address-bit effects, "
            "but profiler ordinals are not identified as physical TCC IDs."
        )
    for bit in bits:
        rows = [row for row in lopo_rows if int(row["bit"]) == bit]
        if rows and rows[0]["median_mapped_profile_L1"] == rows[0]["median_mapped_profile_L1"]:
            lines.append(
                f"bit {bit}: LOPO dominant-ordinal permutation gives median full-profile "
                f"L1={median([float(row['median_mapped_profile_L1']) for row in rows]):.3f} "
                f"(raw={median([float(row['median_raw_profile_L1']) for row in rows]):.3f}); "
                f"secondary-ordinal prediction median accuracy="
                f"{median([float(row['secondary_accuracy']) for row in rows]):.3f}."
            )
    if reference_rows:
        lines.extend(
            [
                "",
                "Frozen reference-map validation (map loaded from --reference-map; no refitting):",
            ]
        )
        for bit in bits:
            rows = [row for row in reference_rows if int(row["bit"]) == bit]
            scores = [float(row["reference_prediction_accuracy"]) for row in rows
                      if not math.isnan(float(row["reference_prediction_accuracy"]))]
            if scores:
                lines.append(
                    f"bit {bit}: runs={len(scores)} frozen-map accuracy range="
                    f"[{min(scores):.3f},{max(scores):.3f}] median={median(scores):.3f}; "
                    f"identity median={median([float(row['identity_accuracy']) for row in rows]):.3f}"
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
    write_csv(
        root / "address_bit_ordinal_map.csv",
        ordinal_map_rows,
        ["bit", "baseline_ordinal", "predicted_flipped_ordinal", "predicted_xor",
         "training_pairs", "modal_share"],
    )
    write_csv(
        root / "address_bit_lopo_validation.csv",
        lopo_rows,
        ["run_id", "bit", "n_pairs", "predicted_correct", "predicted_accuracy",
         "identity_correct", "identity_accuracy", "median_raw_profile_L1",
         "median_mapped_profile_L1", "median_mapped_profile_cosine",
         "secondary_correct", "secondary_valid", "secondary_accuracy",
         "training_map_is_permutation"],
    )
    write_csv(
        root / "address_bit_map_structure.csv",
        structure_rows,
        ["bit", "mapped_ordinals", "unique_targets", "bijective",
         "involution_states", "involution"],
    )
    write_csv(
        root / "address_bit_map_commutation.csv",
        commute_rows,
        ["left_bit", "right_bit", "commuting_states", "commute"],
    )
    if reference_rows:
        write_csv(
            root / "address_bit_reference_validation.csv",
            reference_rows,
            ["run_id", "bit", "n_pairs", "reference_map_coverage",
             "reference_predicted_correct", "reference_prediction_accuracy",
             "identity_correct", "identity_accuracy"],
        )
    (root / "address_bit_analysis.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(root / "address_bit_analysis.txt")
    print(root / "address_bit_summary.csv")
    print(root / "address_bit_ordinal_map.csv")
    print(root / "address_bit_lopo_validation.csv")
    if reference_rows:
        print(root / "address_bit_reference_validation.csv")
    return 0 if len(completed_runs) == int(plan["runs"]) else 1


if __name__ == "__main__":
    raise SystemExit(main())
