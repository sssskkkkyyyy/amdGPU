#!/usr/bin/env python3
"""Analyze paired read/control TCC counter data from the calibration sweep."""

from __future__ import annotations

import argparse
import csv
import json
import math
import statistics
from collections import defaultdict
from pathlib import Path


COUNTERS = ("TCC_READ", "TCC_REQ", "TCC_BUSY")


def read_csv(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as stream:
        return list(csv.DictReader(stream))


def write_csv(path: Path, rows: list[dict], fields: list[str]) -> None:
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def vector_metrics(values: list[float]) -> dict[str, float]:
    total = sum(values)
    if total <= 0:
        return {
            "total": total,
            "nonzero_instances": sum(value > 0 for value in values),
            "max_share": 0.0,
            "effective_instances": 0.0,
            "cv": 0.0,
        }
    shares = [value / total for value in values]
    mean = statistics.fmean(values)
    return {
        "total": total,
        "nonzero_instances": sum(value > 0 for value in values),
        "max_share": max(shares),
        "effective_instances": 1.0 / sum(share * share for share in shares),
        "cv": statistics.pstdev(values) / mean if mean else 0.0,
    }


def load_attempt(attempt: Path) -> tuple[list[dict], list[dict], list[str]]:
    complete = json.loads((attempt / "complete.json").read_text(encoding="utf-8"))
    result_path = attempt / complete["result_json"]
    root = json.loads(result_path.read_text(encoding="utf-8"))["rocprofiler-sdk-tool"][0]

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
    target_kernel_ids = {
        kernel_id
        for kernel_id, item in symbols.items()
        if "tcc_cal_probe"
        in (item.get("demangled_kernel_name", "") + item.get("kernel_name", ""))
    }
    callbacks = []
    for callback in root.get("callback_records", {}).get("counter_collection", []):
        dispatch = callback["dispatch_data"]["dispatch_info"]
        if dispatch["kernel_id"] in target_kernel_ids:
            callbacks.append((callback, dispatch))
    callbacks.sort(key=lambda item: item[1]["dispatch_id"])

    plan = read_csv(attempt / "plan.csv")
    allocation_pointer = complete.get("device_input_ptr")
    warnings = []
    if len(callbacks) != len(plan):
        warnings.append(
            f"{attempt.parent.name}/{attempt.name}: found {len(callbacks)} target kernels "
            f"for {len(plan)} planned launches"
        )

    dim_sizes = root.get("strings", {}).get("counters", {}).get("dimension_ids", [])
    instance_sizes = [
        item.get("instance_size", 0)
        for item in dim_sizes
        if item.get("name") == "DIMENSION_INSTANCE"
    ]
    expected_instances = max(instance_sizes, default=0)
    if expected_instances != 32:
        warnings.append(
            f"{attempt.parent.name}/{attempt.name}: DIMENSION_INSTANCE extent "
            f"reported as {expected_instances}, expected 32"
        )

    instance_rows = []
    summary_rows = []
    for index, ((callback, dispatch), plan_row) in enumerate(
        zip(callbacks, plan), start=1
    ):
        condition = plan_row["condition"]
        values: dict[str, list[float]] = defaultdict(list)
        for record in callback.get("records", []):
            name = counter_names.get(
                (dispatch["agent_id"]["handle"], record["counter_id"]["handle"])
            )
            if name in COUNTERS:
                values[name].append(float(record["value"]))
        if any(len(values[name]) != 32 for name in COUNTERS):
            warnings.append(
                f"{attempt.parent.name}/{attempt.name}: launch {index} has counter dimensions "
                f"{ {name: len(values[name]) for name in COUNTERS} }; expected 32 each"
            )
            continue

        metadata = {
            "run_id": attempt.parent.name,
            "launch_seq": int(plan_row["launch_seq"]),
            "dispatch_id": dispatch["dispatch_id"],
            "condition": condition,
            "stride_bytes": int(plan_row["stride_bytes"]),
            "base_offset_bytes": int(plan_row["base_offset_bytes"]),
            "region_slot": int(plan_row["region_slot"]),
            "address_count": int(plan_row["address_count"]),
            "device_input_ptr": allocation_pointer,
        }
        row = dict(metadata)
        for name in COUNTERS:
            stats = vector_metrics(values[name])
            key = name.lower()
            for stat, value in stats.items():
                row[f"{key}_{stat}"] = value
        summary_rows.append(row)
        for ordinal in range(32):
            instance_rows.append(
                {
                    **metadata,
                    "dimension_instance_ordinal": ordinal,
                    **{name.lower(): values[name][ordinal] for name in COUNTERS},
                }
            )

    return instance_rows, summary_rows, warnings


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("experiment_dir", type=Path)
    args = parser.parse_args()
    root = args.experiment_dir.resolve()
    plan_path = root / "plan.json"
    if not plan_path.is_file():
        parser.error(f"missing plan.json in {root}")
    expected = json.loads(plan_path.read_text(encoding="utf-8"))

    instance_rows: list[dict] = []
    summary_rows: list[dict] = []
    warnings = []
    completed_runs = set()
    for marker in sorted(root.glob("run_*/attempt_*/complete.json")):
        attempt = marker.parent
        try:
            instances, summaries, run_warnings = load_attempt(attempt)
        except Exception as exc:
            warnings.append(f"{attempt}: parser error: {exc}")
            continue
        instance_rows.extend(instances)
        summary_rows.extend(summaries)
        warnings.extend(run_warnings)
        if summaries:
            completed_runs.add(attempt.parent.name)

    if len(completed_runs) != expected.get("runs"):
        warnings.append(
            f"completed {len(completed_runs)} of {expected.get('runs')} planned independent runs"
        )

    metadata_fields = [
        "run_id",
        "launch_seq",
        "dispatch_id",
        "condition",
        "stride_bytes",
        "base_offset_bytes",
        "region_slot",
        "address_count",
        "device_input_ptr",
    ]
    instance_fields = metadata_fields + ["dimension_instance_ordinal"] + [
        name.lower() for name in COUNTERS
    ]
    summary_fields = metadata_fields + [
        f"{name.lower()}_{stat}"
        for name in COUNTERS
        for stat in ("total", "nonzero_instances", "max_share", "effective_instances", "cv")
    ]
    write_csv(root / "tcc_instances.csv", instance_rows, instance_fields)
    write_csv(root / "pattern_summary.csv", summary_rows, summary_fields)

    counter_vectors: dict[tuple[str, int, int, str, str], list[float]] = {}
    for row in instance_rows:
        for name in COUNTERS:
            key = (
                row["run_id"],
                row["stride_bytes"],
                row["base_offset_bytes"],
                row["condition"],
                name,
            )
            counter_vectors.setdefault(key, [0.0] * 32)[row["dimension_instance_ordinal"]] = row[
                name.lower()
            ]

    effect_rows = []
    effect_vector_rows = []
    slot_by_pattern = {
        (row["run_id"], row["stride_bytes"], row["base_offset_bytes"]): row["region_slot"]
        for row in summary_rows
    }
    available_patterns = {
        (row["run_id"], row["stride_bytes"], row["base_offset_bytes"])
        for row in summary_rows
    }
    for run_id, stride, offset in sorted(available_patterns):
        if offset != 0 and (run_id, stride, 0) not in available_patterns:
            warnings.append(f"{run_id}: missing offset-zero baseline for stride={stride}")
            continue
        per_counter = {}
        for name in COUNTERS:
            read_key = (run_id, stride, offset, "read", name)
            control_key = (run_id, stride, offset, "control", name)
            zero_read_key = (run_id, stride, 0, "read", name)
            zero_control_key = (run_id, stride, 0, "control", name)
            if any(
                key not in counter_vectors
                for key in (read_key, control_key, zero_read_key, zero_control_key)
            ):
                warnings.append(
                    f"{run_id}: incomplete read/control pair for {name}, "
                    f"stride={stride}, offset={offset}"
                )
                continue
            read_vector = counter_vectors[read_key]
            control_vector = counter_vectors[control_key]
            zero_read = counter_vectors[zero_read_key]
            zero_control = counter_vectors[zero_control_key]
            corrected = [a - b for a, b in zip(read_vector, control_vector)]
            zero_corrected = [a - b for a, b in zip(zero_read, zero_control)]
            offset_effect = [a - b for a, b in zip(corrected, zero_corrected)]
            l1_corrected = sum(abs(value) for value in zero_corrected)
            l1_effect = sum(abs(value) for value in offset_effect)
            corrected_total = sum(zero_corrected)
            per_counter[name] = {
                "read_total": sum(read_vector),
                "control_total": sum(control_vector),
                "read_minus_control_total": sum(corrected),
                "offset_minus_zero_l1": l1_effect,
                "baseline_corrected_l1": l1_corrected,
                "offset_effect_fraction": l1_effect / max(l1_corrected, 1.0),
                "offset_effect_fraction_of_total": l1_effect / max(abs(corrected_total), 1.0),
                "corrected_vector": corrected,
                "offset_effect_vector": offset_effect,
            }

        result = {
            "run_id": run_id,
            "stride_bytes": stride,
            "base_offset_bytes": offset,
            "region_slot": slot_by_pattern.get((run_id, stride, offset), ""),
        }
        for name, stats in per_counter.items():
            key = name.lower()
            for field in (
                "read_total",
                "control_total",
                "read_minus_control_total",
                "offset_minus_zero_l1",
                "baseline_corrected_l1",
                "offset_effect_fraction",
                "offset_effect_fraction_of_total",
            ):
                result[f"{key}_{field}"] = stats[field]
        effect_rows.append(result)
        if all(name in per_counter for name in COUNTERS):
            for ordinal in range(32):
                row = {
                    "run_id": run_id,
                    "stride_bytes": stride,
                    "base_offset_bytes": offset,
                    "region_slot": slot_by_pattern.get((run_id, stride, offset), ""),
                    "dimension_instance_ordinal": ordinal,
                }
                for name in COUNTERS:
                    key = name.lower()
                    row[f"{key}_read_minus_control"] = per_counter[name]["corrected_vector"][ordinal]
                    row[f"{key}_offset_minus_zero"] = per_counter[name]["offset_effect_vector"][ordinal]
                effect_vector_rows.append(row)

    effect_fields = ["run_id", "stride_bytes", "base_offset_bytes", "region_slot"]
    for name in COUNTERS:
        key = name.lower()
        effect_fields.extend(
            f"{key}_{field}"
            for field in (
                "read_total",
                "control_total",
                "read_minus_control_total",
                "offset_minus_zero_l1",
                "baseline_corrected_l1",
                "offset_effect_fraction",
                "offset_effect_fraction_of_total",
            )
        )
    write_csv(root / "offset_effects.csv", effect_rows, effect_fields)
    vector_fields = [
        "run_id",
        "stride_bytes",
        "base_offset_bytes",
        "region_slot",
        "dimension_instance_ordinal",
    ]
    for name in COUNTERS:
        vector_fields.extend([f"{name.lower()}_read_minus_control", f"{name.lower()}_offset_minus_zero"])
    write_csv(root / "offset_effect_vectors.csv", effect_vector_rows, vector_fields)

    lines = [
        "TCC counter calibration and power-of-two base-offset sweep",
        f"completed_runs={len(completed_runs)} planned_runs={expected['runs']}",
        f"profiled_target_kernels={len(summary_rows)} planned_target_kernels="
        f"{expected['runs'] * expected['patterns_per_run']}",
        "Each offset/stride condition launches the same kernel object twice: a runtime flag enables the input load for read and skips it for control. Both launches use the same grid, active-thread count, address calculation, reduction, and output stores.",
        "Each read pattern covers an 8 MiB address span; strides change the number of distinct addresses. Base offsets are 0 and powers of two from 128 B through 64 KiB.",
        f"Each stride/offset pair uses a disjoint {expected['region_slot_bytes'] // (1024 * 1024)} MiB region slot to avoid re-reading the same virtual lines across patterns. Slot assignment is randomized independently for each run to reduce systematic coupling between the low offset and higher address bits.",
        "Offset effects compare (read-control) at that offset with (read-control) at offset 0 within the same stride and run; these use different randomized region slots, so the effect is evidence of repeatable offset sensitivity only if it recurs across runs.",
        "These differences are calibration signals, not exact counts of input-only traffic; counter interactions need not be additive.",
        "The profiler emits repeated DIMENSION_INSTANCE values without per-value IDs in this ROCm JSON. CSV ordinal labels mean serialized position, not confirmed physical TCC number.",
        "Independent unit: complete run. The many launches within one run are paired conditions, not independent repetitions.",
        "This experiment does not demonstrate contention, a covert channel, or an attack.",
        "",
        "The raw read vector includes fixed control-path activity. Read-control is therefore reported alongside raw read concentration; the positive-part delta effective count clips rare negative entries and is descriptive, not a literal channel count.",
        "Per stride: medians use complete runs as the independent unit. Absolute offset-effect L1 is primary; the normalized ratio grows mechanically when address_count shrinks and must not be compared alone.",
    ]
    vector_by_pattern: dict[tuple[int, int], dict[str, list[float]]] = defaultdict(dict)
    delta_vector_by_pattern: dict[tuple[str, int, int], list[float]] = {}
    for row in effect_vector_rows:
        key = (row["stride_bytes"], row["base_offset_bytes"])
        vector = vector_by_pattern[key].setdefault(row["run_id"], [0.0] * 32)
        vector[row["dimension_instance_ordinal"]] = row["tcc_read_offset_minus_zero"]
        delta_key = (row["run_id"], row["stride_bytes"], row["base_offset_bytes"])
        delta_vector = delta_vector_by_pattern.setdefault(delta_key, [0.0] * 32)
        delta_vector[row["dimension_instance_ordinal"]] = row["tcc_read_read_minus_control"]

    for stride in expected["strides_bytes"]:
        per_run = []
        per_run_l1 = []
        per_run_raw_effective = []
        per_run_control_effective = []
        per_run_delta_effective = []
        per_run_negative_fraction = []
        per_run_residual = []
        for run_id in sorted(completed_runs):
            rows = [
                row
                for row in effect_rows
                if row["run_id"] == run_id and row["stride_bytes"] == stride and row["base_offset_bytes"] != 0
            ]
            vals = [
                row["tcc_read_offset_effect_fraction_of_total"]
                for row in rows
                if "tcc_read_offset_effect_fraction_of_total" in row
            ]
            if vals:
                per_run.append(statistics.median(vals))
            l1_vals = [
                row["tcc_read_offset_minus_zero_l1"]
                for row in rows
                if "tcc_read_offset_minus_zero_l1" in row
            ]
            if l1_vals:
                per_run_l1.append(statistics.median(l1_vals))
            raw_rows = [
                row
                for row in summary_rows
                if row["run_id"] == run_id
                and row["stride_bytes"] == stride
                and row["condition"] == "read"
            ]
            if raw_rows:
                per_run_raw_effective.append(
                    statistics.median(row["tcc_read_effective_instances"] for row in raw_rows)
                )
            control_rows = [
                row
                for row in summary_rows
                if row["run_id"] == run_id
                and row["stride_bytes"] == stride
                and row["condition"] == "control"
            ]
            if control_rows:
                per_run_control_effective.append(
                    statistics.median(row["tcc_read_effective_instances"] for row in control_rows)
                )
            delta_vectors = [
                delta_vector_by_pattern[(run_id, stride, offset)]
                for offset in expected["base_offsets_bytes"]
                if (run_id, stride, offset) in delta_vector_by_pattern
            ]
            if delta_vectors:
                positive_effective = []
                negative_count = 0
                value_count = 0
                run_residuals = []
                for values in delta_vectors:
                    positive = [max(value, 0.0) for value in values]
                    positive_total = sum(positive)
                    if positive_total:
                        positive_effective.append(
                            positive_total * positive_total
                            / sum(value * value for value in positive)
                        )
                    negative_count += sum(value < 0 for value in values)
                    value_count += len(values)
                    run_residuals.append(
                        sum(values) - expected["fixed_address_span_bytes"] // stride
                    )
                if positive_effective:
                    per_run_delta_effective.append(statistics.median(positive_effective))
                if value_count:
                    per_run_negative_fraction.append(negative_count / value_count)
                if run_residuals:
                    per_run_residual.append(statistics.median(run_residuals))
        cosine_values = []
        for (candidate_stride, offset), by_run in vector_by_pattern.items():
            if candidate_stride != stride or offset == 0:
                continue
            run_vectors = list(by_run.values())
            for left_index, left in enumerate(run_vectors):
                left_norm = math.sqrt(sum(value * value for value in left))
                for right in run_vectors[left_index + 1 :]:
                    right_norm = math.sqrt(sum(value * value for value in right))
                    if left_norm and right_norm:
                        cosine_values.append(
                            sum(a * b for a, b in zip(left, right))
                            / (left_norm * right_norm)
                        )
        if per_run:
            median_cosine = statistics.median(cosine_values) if cosine_values else float("nan")
            median_l1 = statistics.median(per_run_l1) if per_run_l1 else float("nan")
            median_raw_effective = (
                statistics.median(per_run_raw_effective)
                if per_run_raw_effective
                else float("nan")
            )
            median_control_effective = (
                statistics.median(per_run_control_effective)
                if per_run_control_effective
                else float("nan")
            )
            median_delta_effective = (
                statistics.median(per_run_delta_effective)
                if per_run_delta_effective
                else float("nan")
            )
            median_negative_fraction = (
                statistics.median(per_run_negative_fraction)
                if per_run_negative_fraction
                else float("nan")
            )
            median_residual = statistics.median(per_run_residual) if per_run_residual else float("nan")
            lines.append(
                f"  stride={stride:5d}B count={expected['fixed_address_span_bytes'] // stride}: "
                f"raw_read_eff={median_raw_effective:.2f}/32 "
                f"control_eff={median_control_effective:.2f}/32 "
                f"delta_positive_eff={median_delta_effective:.2f}/32 "
                f"delta_negative={median_negative_fraction:.2%} "
                f"offset_L1={median_l1:.1f} "
                f"offset_L1/baseline_total={statistics.median(per_run):.5f} "
                f"offset_vector_cosine={median_cosine:.3f} "
                f"read-control residual={median_residual:.1f} "
                f"n_runs={len(per_run)}"
            )
    if warnings:
        lines.extend(["", "Warnings:"])
        lines.extend(f"  {warning}" for warning in warnings)
    (root / "analysis.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(root / "analysis.txt")
    print(root / "pattern_summary.csv")
    print(root / "tcc_instances.csv")
    print(root / "offset_effects.csv")
    print(root / "offset_effect_vectors.csv")
    return 1 if warnings else 0


if __name__ == "__main__":
    raise SystemExit(main())
