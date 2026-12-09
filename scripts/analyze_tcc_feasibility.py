#!/usr/bin/env python3
"""Analyze repeated, request-matched MI210 TCC feasibility measurements."""

from __future__ import annotations

import argparse
import csv
import json
import math
import statistics
from collections import Counter, defaultdict
from pathlib import Path


COUNTERS = ("TCC_READ", "TCC_REQ", "TCC_BUSY")


def read_csv(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as stream:
        return list(csv.DictReader(stream))


def write_csv(path: Path, rows: list[dict], fields: list[str]) -> None:
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def unit_profile(vector: list[float]) -> list[float] | None:
    positive = [max(value, 0.0) for value in vector]
    total = sum(positive)
    if total <= 0:
        return None
    return [value / total for value in positive]


def cosine(left: list[float], right: list[float]) -> float | None:
    left_norm = math.sqrt(sum(value * value for value in left))
    right_norm = math.sqrt(sum(value * value for value in right))
    if not left_norm or not right_norm:
        return None
    return sum(a * b for a, b in zip(left, right)) / (left_norm * right_norm)


def l1(left: list[float], right: list[float]) -> float:
    return sum(abs(a - b) for a, b in zip(left, right))


def median_or_nan(values: list[float]) -> float:
    return statistics.median(values) if values else float("nan")


def load_attempt(attempt: Path) -> tuple[list[dict], list[dict], list[str], dict]:
    complete = json.loads((attempt / "complete.json").read_text(encoding="utf-8"))
    result_path = attempt / complete["result_json"]
    document = json.loads(result_path.read_text(encoding="utf-8"))
    root = document["rocprofiler-sdk-tool"][0]
    agents = {item["id"]["handle"]: item for item in root.get("agents", [])}
    gpu_handles = {
        handle
        for handle, item in agents.items()
        if "MI210" in item.get("product_name", "")
        or item.get("name", "").startswith("gfx90a")
    }
    counter_names = {
        (item["agent_id"]["handle"], item["id"]["handle"]): item["name"]
        for item in root.get("counters", [])
        if item.get("agent_id", {}).get("handle") in gpu_handles
    }
    symbols = {item["kernel_id"]: item for item in root.get("kernel_symbols", [])}
    target_ids = {
        kernel_id
        for kernel_id, item in symbols.items()
        if "tcc_feas_probe"
        in (item.get("demangled_kernel_name", "") + item.get("kernel_name", ""))
    }
    callbacks = []
    for callback in root.get("callback_records", {}).get("counter_collection", []):
        dispatch = callback["dispatch_data"]["dispatch_info"]
        if dispatch["kernel_id"] in target_ids:
            callbacks.append((callback, dispatch))
    callbacks.sort(key=lambda item: item[1]["dispatch_id"])
    plan = read_csv(attempt / "plan.csv")
    warnings = []
    if len(callbacks) != len(plan):
        warnings.append(
            f"{attempt.parent.name}/{attempt.name}: found {len(callbacks)} target kernels "
            f"for {len(plan)} planned dispatches"
        )

    instance_rows = []
    pair_vectors = {}
    for index, ((callback, dispatch), plan_row) in enumerate(zip(callbacks, plan), start=1):
        values: dict[str, list[float]] = defaultdict(list)
        for record in callback.get("records", []):
            name = counter_names.get(
                (dispatch["agent_id"]["handle"], record["counter_id"]["handle"])
            )
            if name in COUNTERS:
                values[name].append(float(record["value"]))
        if any(len(values[name]) != 32 for name in COUNTERS):
            warnings.append(
                f"{attempt.parent.name}/{attempt.name}: dispatch {index} counter lengths "
                f"{ {name: len(values[name]) for name in COUNTERS} }; expected 32"
            )
            continue
        metadata = {
            "run_id": attempt.parent.name,
            "launch_seq": int(plan_row["launch_seq"]),
            "pair_id": int(plan_row["pair_id"]),
            "buffer_id": int(plan_row["buffer_id"]),
            "condition": plan_row["condition"],
            "stride_bytes": int(plan_row["stride_bytes"]),
            "base_offset_bytes": int(plan_row["base_offset_bytes"]),
            "address_count": int(plan_row["address_count"]),
            "repeat": int(plan_row["repeat"]),
            "dimension_instance_ordinal": None,
        }
        for ordinal in range(32):
            instance_rows.append(
                {
                    **metadata,
                    "dimension_instance_ordinal": ordinal,
                    **{name.lower(): values[name][ordinal] for name in COUNTERS},
                }
            )
        key = (
            attempt.parent.name,
            int(plan_row["buffer_id"]),
            int(plan_row["stride_bytes"]),
            int(plan_row["base_offset_bytes"]),
            int(plan_row["repeat"]),
            int(plan_row["pair_id"]),
        )
        pair_vectors.setdefault(key, {})[plan_row["condition"]] = values

    delta_rows = []
    delta_vectors = {}
    for key, conditions in pair_vectors.items():
        if "read" not in conditions or "control" not in conditions:
            warnings.append(f"{attempt.parent.name}: incomplete read/control pair {key[-1]}")
            continue
        run_id, buffer_id, stride, offset, repeat, pair_id = key
        per_counter = {}
        for name in COUNTERS:
            vector = [
                read_value - control_value
                for read_value, control_value in zip(
                    conditions["read"][name], conditions["control"][name]
                )
            ]
            per_counter[name] = vector
            for ordinal, value in enumerate(vector):
                delta_rows.append(
                    {
                        "run_id": run_id,
                        "pair_id": pair_id,
                        "buffer_id": buffer_id,
                        "stride_bytes": stride,
                        "base_offset_bytes": offset,
                        "repeat": repeat,
                        "dimension_instance_ordinal": ordinal,
                        f"{name.lower()}_read_minus_control": value,
                    }
                )
        delta_vectors[(run_id, buffer_id, stride, offset, repeat)] = per_counter
    return instance_rows, delta_rows, warnings, delta_vectors


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("experiment_dir", type=Path)
    args = parser.parse_args()
    root = args.experiment_dir.resolve()
    plan_path = root / "plan.json"
    if not plan_path.is_file():
        parser.error(f"missing plan.json in {root}")
    expected = json.loads(plan_path.read_text(encoding="utf-8"))

    instance_rows = []
    delta_rows = []
    warnings = []
    delta_vectors = {}
    completed_runs = set()
    for marker in sorted(root.glob("run_*/attempt_*/complete.json")):
        attempt = marker.parent
        try:
            instances, deltas, attempt_warnings, vectors = load_attempt(attempt)
        except Exception as exc:
            warnings.append(f"{attempt}: parser error: {exc}")
            continue
        instance_rows.extend(instances)
        delta_rows.extend(deltas)
        delta_vectors.update(vectors)
        warnings.extend(attempt_warnings)
        if vectors:
            completed_runs.add(attempt.parent.name)
    if len(completed_runs) != expected.get("runs"):
        warnings.append(
            f"completed {len(completed_runs)} of {expected.get('runs')} planned independent runs"
        )

    instance_fields = [
        "run_id", "launch_seq", "pair_id", "buffer_id", "condition", "stride_bytes",
        "base_offset_bytes", "address_count", "repeat", "dimension_instance_ordinal",
        "tcc_read", "tcc_req", "tcc_busy",
    ]
    write_csv(root / "tcc_feasibility_instances.csv", instance_rows, instance_fields)
    delta_fields = [
        "run_id", "pair_id", "buffer_id", "stride_bytes", "base_offset_bytes", "repeat",
        "dimension_instance_ordinal", "tcc_read_read_minus_control",
        "tcc_req_read_minus_control", "tcc_busy_read_minus_control",
    ]
    # Merge per-counter rows that share one vector element into one CSV record.
    delta_by_key = {}
    for row in delta_rows:
        key = tuple(row[field] for field in delta_fields[:7])
        merged = delta_by_key.setdefault(key, {field: row[field] for field in delta_fields[:7]})
        merged.update({field: value for field, value in row.items() if field.endswith("_read_minus_control")})
    write_csv(root / "tcc_feasibility_deltas.csv", list(delta_by_key.values()), delta_fields)

    groups: dict[tuple[str, int, int, int], dict[int, dict[str, list[float]]]] = defaultdict(dict)
    for (run_id, buffer_id, stride, offset, repeat), counters in delta_vectors.items():
        groups[(run_id, buffer_id, stride, offset)][repeat] = counters["TCC_READ"]

    repeat_rows = []
    profiles = {}
    within_noise_by_run_buffer = defaultdict(list)
    for group_key, by_repeat in sorted(groups.items()):
        run_id, buffer_id, stride, offset = group_key
        vectors = list(by_repeat.values())
        distributions = [unit_profile(vector) for vector in vectors]
        usable = [profile for profile in distributions if profile is not None]
        repeat_l1 = [l1(a, b) for i, a in enumerate(usable) for b in usable[i + 1 :]]
        repeat_cos = [
            score for i, a in enumerate(usable)
            for b in usable[i + 1 :]
            if (score := cosine(a, b)) is not None
        ]
        dominant_ordinals = [
            max(range(32), key=lambda ordinal: max(vector[ordinal], 0.0))
            for vector in vectors
            if any(value > 0 for value in vector)
        ]
        dominant_counts = Counter(dominant_ordinals)
        dominant_ordinal = dominant_counts.most_common(1)[0][0] if dominant_counts else ""
        dominant_pair_count = len(dominant_ordinals) * (len(dominant_ordinals) - 1) // 2
        dominant_pairwise_agreement = (
            sum(
                left == right
                for index, left in enumerate(dominant_ordinals)
                for right in dominant_ordinals[index + 1 :]
            ) / dominant_pair_count
            if dominant_pair_count else float("nan")
        )
        mean_vector = [statistics.fmean(v[ordinal] for v in vectors) for ordinal in range(32)]
        mean_profile = unit_profile(mean_vector)
        if mean_profile is not None:
            profiles[group_key] = mean_profile
        positive = [max(value, 0.0) for value in mean_vector]
        total = sum(positive)
        effective = total * total / sum(value * value for value in positive) if total else 0.0
        max_share = max(positive) / total if total else 0.0
        negative_fraction = sum(value < 0 for vector in vectors for value in vector) / (32 * len(vectors))
        expected_delta = expected.get(
            "expected_read_delta_total", expected["address_count_per_pattern"]
        )
        total_residual = (
            median_or_nan([sum(vector) - expected_delta for vector in vectors])
            if expected_delta is not None
            else float("nan")
        )
        repeat_l1_median = median_or_nan(repeat_l1)
        repeat_cos_median = median_or_nan(repeat_cos)
        if not math.isnan(repeat_l1_median):
            within_noise_by_run_buffer[(run_id, buffer_id)].append(repeat_l1_median)
        repeat_rows.append(
            {
                "run_id": run_id,
                "buffer_id": buffer_id,
                "stride_bytes": stride,
                "base_offset_bytes": offset,
                "repeats_observed": len(vectors),
                "median_repeat_cosine": repeat_cos_median,
                "median_repeat_profile_L1": repeat_l1_median,
                "dominant_ordinal": dominant_ordinal,
                "dominant_ordinal_pairwise_repeat_agreement": dominant_pairwise_agreement,
                "positive_delta_effective_instances": effective,
                "positive_delta_max_share": max_share,
                "negative_delta_fraction": negative_fraction,
                "median_read_delta_total_residual": total_residual,
            }
        )
    write_csv(
        root / "repeatability_summary.csv",
        repeat_rows,
        [
            "run_id", "buffer_id", "stride_bytes", "base_offset_bytes", "repeats_observed",
            "median_repeat_cosine", "median_repeat_profile_L1", "dominant_ordinal",
            "dominant_ordinal_pairwise_repeat_agreement",
            "positive_delta_effective_instances", "positive_delta_max_share",
            "negative_delta_fraction", "median_read_delta_total_residual",
        ],
    )

    separation_rows = []
    separation_by_run_buffer = defaultdict(list)
    for run_id in sorted(completed_runs):
        for buffer_id in range(expected["allocations_per_run"]):
            candidates = [
                (key, profile) for key, profile in profiles.items()
                if key[0] == run_id and key[1] == buffer_id
            ]
            distances = [l1(a, b) for index, (_, a) in enumerate(candidates)
                         for _, b in candidates[index + 1 :]]
            noise = median_or_nan(within_noise_by_run_buffer[(run_id, buffer_id)])
            signal = median_or_nan(distances)
            ratio = signal / noise if noise > 0 else float("nan")
            separation_rows.append(
                {
                    "run_id": run_id,
                    "buffer_id": buffer_id,
                    "address_patterns": len(candidates),
                    "median_between_pattern_profile_L1": signal,
                    "median_within_pattern_repeat_L1": noise,
                    "between_to_within_L1_ratio": ratio,
                }
            )
            if not math.isnan(signal):
                separation_by_run_buffer[(run_id, buffer_id)] = [signal, noise, ratio]
    write_csv(
        root / "pattern_separation.csv",
        separation_rows,
        ["run_id", "buffer_id", "address_patterns", "median_between_pattern_profile_L1",
         "median_within_pattern_repeat_L1", "between_to_within_L1_ratio"],
    )

    pattern_pair_rows = []
    for run_id in sorted(completed_runs):
        for buffer_id in range(expected["allocations_per_run"]):
            candidates = sorted(
                (key[2], key[3], profile)
                for key, profile in profiles.items()
                if key[0] == run_id and key[1] == buffer_id
            )
            for index, (left_stride, left_offset, left) in enumerate(candidates):
                for right_stride, right_offset, right in candidates[index + 1 :]:
                    pattern_pair_rows.append(
                        {
                            "run_id": run_id,
                            "buffer_id": buffer_id,
                            "left_stride_bytes": left_stride,
                            "left_offset_bytes": left_offset,
                            "right_stride_bytes": right_stride,
                            "right_offset_bytes": right_offset,
                            "profile_cosine": cosine(left, right),
                            "profile_L1": l1(left, right),
                        }
                    )
    write_csv(
        root / "pattern_pair_distances.csv",
        pattern_pair_rows,
        ["run_id", "buffer_id", "left_stride_bytes", "left_offset_bytes",
         "right_stride_bytes", "right_offset_bytes", "profile_cosine", "profile_L1"],
    )

    coverage_rows = []
    for run_id in sorted(completed_runs):
        for buffer_id in range(expected["allocations_per_run"]):
            candidates = [
                (key, profile) for key, profile in profiles.items()
                if key[0] == run_id and key[1] == buffer_id
            ]
            dominant_ordinals = [
                max(range(32), key=profile.__getitem__) for _, profile in candidates
            ]
            coverage_rows.append(
                {
                    "run_id": run_id,
                    "buffer_id": buffer_id,
                    "profiles_with_positive_delta": len(candidates),
                    "unique_dominant_ordinals": len(set(dominant_ordinals)),
                    "dominant_ordinal_coverage": len(set(dominant_ordinals)) / 32,
                    "one_to_one_if_full_32_patterns": (
                        len(candidates) == 32 and len(set(dominant_ordinals)) == 32
                    ),
                }
            )
    write_csv(
        root / "ordinal_coverage.csv",
        coverage_rows,
        ["run_id", "buffer_id", "profiles_with_positive_delta", "unique_dominant_ordinals",
         "dominant_ordinal_coverage", "one_to_one_if_full_32_patterns"],
    )

    allocation_rows = []
    run_profile_rows = []
    for run_id in sorted(completed_runs):
        for stride in expected["strides_bytes"]:
            for offset in expected["base_offsets_bytes"]:
                left = profiles.get((run_id, 0, stride, offset))
                right = profiles.get((run_id, 1, stride, offset))
                if left is None or right is None:
                    continue
                left_top = max(range(32), key=left.__getitem__)
                right_top = max(range(32), key=right.__getitem__)
                allocation_rows.append(
                    {
                        "run_id": run_id,
                        "stride_bytes": stride,
                        "base_offset_bytes": offset,
                        "allocation_profile_cosine": cosine(left, right),
                        "allocation_profile_L1": l1(left, right),
                        "left_dominant_ordinal": left_top,
                        "right_dominant_ordinal": right_top,
                        "dominant_ordinal_match": left_top == right_top,
                    }
                )
    for buffer_id in range(expected["allocations_per_run"]):
        for stride in expected["strides_bytes"]:
            for offset in expected["base_offsets_bytes"]:
                run_profiles = [
                    (run_id, profiles[(run_id, buffer_id, stride, offset)])
                    for run_id in sorted(completed_runs)
                    if (run_id, buffer_id, stride, offset) in profiles
                ]
                for index, (left_run, left) in enumerate(run_profiles):
                    for right_run, right in run_profiles[index + 1 :]:
                        sorted_left = sorted(left)
                        sorted_right = sorted(right)
                        left_top = max(range(32), key=left.__getitem__)
                        right_top = max(range(32), key=right.__getitem__)
                        run_profile_rows.append(
                            {
                                "buffer_id": buffer_id,
                                "stride_bytes": stride,
                                "base_offset_bytes": offset,
                                "left_run": left_run,
                                "right_run": right_run,
                                "ordinal_cosine": cosine(left, right),
                                "profile_L1": l1(left, right),
                                "sorted_profile_L1": l1(sorted_left, sorted_right),
                                "left_dominant_ordinal": left_top,
                                "right_dominant_ordinal": right_top,
                                "dominant_ordinal_match": left_top == right_top,
                            }
                        )
    write_csv(
        root / "allocation_comparison.csv",
        allocation_rows,
        ["run_id", "stride_bytes", "base_offset_bytes", "allocation_profile_cosine",
         "allocation_profile_L1", "left_dominant_ordinal", "right_dominant_ordinal",
         "dominant_ordinal_match"],
    )
    write_csv(
        root / "cross_run_comparison.csv",
        run_profile_rows,
        ["buffer_id", "stride_bytes", "base_offset_bytes", "left_run", "right_run",
         "ordinal_cosine", "profile_L1", "sorted_profile_L1", "left_dominant_ordinal",
         "right_dominant_ordinal", "dominant_ordinal_match"],
    )

    median_repeat_cos = median_or_nan(
        [row["median_repeat_cosine"] for row in repeat_rows
         if not math.isnan(row["median_repeat_cosine"])]
    )
    median_repeat_l1 = median_or_nan(
        [row["median_repeat_profile_L1"] for row in repeat_rows
         if not math.isnan(row["median_repeat_profile_L1"])]
    )
    median_pattern_l1 = median_or_nan(
        [row["median_between_pattern_profile_L1"] for row in separation_rows
         if not math.isnan(row["median_between_pattern_profile_L1"])]
    )
    median_ratio = median_or_nan(
        [row["between_to_within_L1_ratio"] for row in separation_rows
         if not math.isnan(row["between_to_within_L1_ratio"])]
    )
    median_alloc_l1 = median_or_nan([row["allocation_profile_L1"] for row in allocation_rows])
    median_cross_ordinal = median_or_nan(
        [row["ordinal_cosine"] for row in run_profile_rows
         if row["ordinal_cosine"] is not None]
    )
    median_cross_sorted_l1 = median_or_nan(
        [row["sorted_profile_L1"] for row in run_profile_rows]
    )
    dominant_repeat_agreements = [
        row["dominant_ordinal_pairwise_repeat_agreement"] for row in repeat_rows
        if not math.isnan(row["dominant_ordinal_pairwise_repeat_agreement"])
    ]
    dominant_repeat_agreement = (
        statistics.fmean(dominant_repeat_agreements)
        if dominant_repeat_agreements else float("nan")
    )
    full_ordinal_maps = sum(
        row["one_to_one_if_full_32_patterns"] for row in coverage_rows
    )
    all_ordinals_observed = sum(
        row["unique_dominant_ordinals"] == 32 for row in coverage_rows
    )
    allocation_dominant_match_fraction = (
        statistics.fmean(float(row["dominant_ordinal_match"]) for row in allocation_rows)
        if allocation_rows else float("nan")
    )
    cross_run_dominant_match_fraction = (
        statistics.fmean(float(row["dominant_ordinal_match"]) for row in run_profile_rows)
        if run_profile_rows else float("nan")
    )
    expected_profile_count = (
        expected["runs"]
        * expected["allocations_per_run"]
        * len(expected["strides_bytes"])
        * len(expected["base_offsets_bytes"])
    )
    lines = [
        "MI210 TCC routing feasibility scout",
        f"completed_runs={len(completed_runs)} planned_runs={expected['runs']}",
        f"matched_read_control_pairs={len(delta_vectors)} planned_per_run="
        f"{expected['paired_conditions_per_run']}",
        f"target_dispatches={2 * len(delta_vectors)} planned_total="
        f"{expected['profiled_dispatches_per_run'] * expected['runs']}",
        f"positive_TCC_READ_profiles={len(profiles)}/{expected_profile_count}",
        expected.get(
            "analysis_description",
            "Every condition reads 4,096 addresses. Each run uses two separate 34 MiB allocations; exact patterns repeat three times per allocation. Read/control pairs use the same kernel object and are randomized in order.",
        ),
        "Independent statistical unit: complete run. Repeats within a run estimate measurement stability; they are not independent runs.",
        "Counter instance labels remain serialized ordinals. Same-profile repeat agreement tests whether those ordinals are stable enough for relative comparisons; it does not name a physical TCC index.",
        "Primary counter: TCC_READ(read) - TCC_READ(control). Positive-part normalized vectors are descriptive. They are not exact per-channel request ledgers.",
        "",
        f"median within-pattern repeat cosine={median_repeat_cos:.3f}",
        f"median within-pattern repeat profile L1={median_repeat_l1:.4f} (0 is identical; 2 is maximally different)",
        f"median between-pattern profile L1={median_pattern_l1:.4f}",
        f"median between/within profile L1 ratio={median_ratio:.2f}",
        f"median same-run allocation-to-allocation profile L1={median_alloc_l1:.4f}",
        f"median cross-run ordinal cosine={median_cross_ordinal:.3f}",
        f"median cross-run sorted-profile L1={median_cross_sorted_l1:.4f}",
        f"pairwise dominant-ordinal repeat agreement fraction={dominant_repeat_agreement:.3f}",
        f"allocations with all 32 dominant ordinals observed={all_ordinals_observed}/{len(coverage_rows)}",
        f"exact 32-pattern one-to-one ordinal maps={full_ordinal_maps}/{len(coverage_rows)}",
        f"allocation dominant-ordinal match fraction={allocation_dominant_match_fraction:.3f}",
        f"cross-run dominant-ordinal match fraction={cross_run_dominant_match_fraction:.3f}",
        "",
        "Interpretation guide:",
        "- Repeated vectors must be stable within one allocation before ordinal-level mapping is interpretable.",
        "- Between-pattern differences should exceed within-pattern repeat noise and recur across independent runs before claiming address-selective routing.",
        "- Similar sorted profiles but weak ordinal cosine suggest instance-order instability; different profiles across the two allocations suggest allocation-dependent placement or routing.",
        "- A successful scout only supports feasibility of the mapping stage. It does not demonstrate cross-process contention or a covert channel.",
    ]
    if warnings:
        lines.extend(["", "Warnings:"])
        lines.extend(f"  {warning}" for warning in warnings)
    (root / "analysis.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(root / "analysis.txt")
    print(root / "repeatability_summary.csv")
    print(root / "pattern_separation.csv")
    print(root / "pattern_pair_distances.csv")
    print(root / "ordinal_coverage.csv")
    print(root / "allocation_comparison.csv")
    print(root / "cross_run_comparison.csv")
    return 1 if warnings else 0


if __name__ == "__main__":
    raise SystemExit(main())
