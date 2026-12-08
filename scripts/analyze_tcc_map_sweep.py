#!/usr/bin/env python3
"""Summarize per-instance TCC counters from tcc_map_sweep JSON results."""

from __future__ import annotations

import argparse
import csv
import itertools
import json
import statistics
from collections import defaultdict
from pathlib import Path


def read_csv(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as stream:
        return list(csv.DictReader(stream))


def write_csv(path: Path, rows: list[dict], fields: list[str]) -> None:
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def cv(values: list[float]) -> float:
    mean = statistics.fmean(values)
    if mean == 0:
        return 0.0
    return statistics.pstdev(values) / mean


def summarize_vector(values: list[float]) -> dict[str, float]:
    total = sum(values)
    if total <= 0:
        return {
            "total": total,
            "nonzero_instances": 0,
            "max_share": 0.0,
            "effective_instances": 0.0,
            "cv": 0.0,
        }
    shares = [value / total for value in values]
    return {
        "total": total,
        "nonzero_instances": sum(value > 0 for value in values),
        "max_share": max(shares),
        "effective_instances": 1.0 / sum(share * share for share in shares),
        "cv": cv(values),
    }


def cosine_similarity(left: list[float], right: list[float]) -> float:
    left_norm = sum(value * value for value in left) ** 0.5
    right_norm = sum(value * value for value in right) ** 0.5
    if left_norm == 0 or right_norm == 0:
        return 0.0
    return sum(a * b for a, b in zip(left, right)) / (left_norm * right_norm)


def load_attempt(attempt: Path) -> tuple[list[dict], list[dict], list[str]]:
    complete_path = attempt / "complete.json"
    complete = json.loads(complete_path.read_text(encoding="utf-8"))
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
        if "tcc_map_read_pattern" in (
            item.get("demangled_kernel_name", "") + item.get("kernel_name", "")
        )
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
            f"{attempt.parent.name}/{attempt.name}: found {len(callbacks)} target-kernel "
            f"records for {len(plan)} planned launches"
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

    long_rows = []
    summary_rows = []
    for index, ((callback, dispatch), plan_row) in enumerate(zip(callbacks, plan), start=1):
        values = defaultdict(list)
        for record in callback.get("records", []):
            name = counter_names.get(
                (dispatch["agent_id"]["handle"], record["counter_id"]["handle"])
            )
            if name in ("TCC_REQ", "TCC_BUSY"):
                values[name].append(float(record["value"]))

        if len(values["TCC_REQ"]) != 32 or len(values["TCC_BUSY"]) != 32:
            warnings.append(
                f"{attempt.parent.name}/{attempt.name}: launch {index} has "
                f"TCC_REQ={len(values['TCC_REQ'])}, TCC_BUSY={len(values['TCC_BUSY'])}"
            )
            continue

        req = values["TCC_REQ"]
        busy = values["TCC_BUSY"]
        req_summary = summarize_vector(req)
        busy_summary = summarize_vector(busy)
        run_id = attempt.parent.name
        row = {
            "run_id": run_id,
            "launch_seq": int(plan_row["launch_seq"]),
            "dispatch_id": dispatch["dispatch_id"],
            "stride_bytes": int(plan_row["stride_bytes"]),
            "base_offset_bytes": int(plan_row["base_offset_bytes"]),
            "address_count": int(plan_row["address_count"]),
            "device_input_ptr": allocation_pointer,
            "tcc_req_sum": req_summary["total"],
            "tcc_req_nonzero_instances": req_summary["nonzero_instances"],
            "tcc_req_max_share": req_summary["max_share"],
            "tcc_req_effective_instances": req_summary["effective_instances"],
            "tcc_req_cv": req_summary["cv"],
            "tcc_busy_sum": busy_summary["total"],
            "tcc_busy_nonzero_instances": busy_summary["nonzero_instances"],
            "tcc_busy_max_share": busy_summary["max_share"],
            "tcc_busy_effective_instances": busy_summary["effective_instances"],
            "tcc_busy_cv": busy_summary["cv"],
        }
        summary_rows.append(row)
        for ordinal, (req_value, busy_value) in enumerate(zip(req, busy)):
            long_rows.append(
                {
                    "run_id": run_id,
                    "launch_seq": int(plan_row["launch_seq"]),
                    "dispatch_id": dispatch["dispatch_id"],
                    "stride_bytes": int(plan_row["stride_bytes"]),
                    "base_offset_bytes": int(plan_row["base_offset_bytes"]),
                    "address_count": int(plan_row["address_count"]),
                    "device_input_ptr": allocation_pointer,
                    "dimension_instance_ordinal": ordinal,
                    "tcc_req": req_value,
                    "tcc_busy": busy_value,
                }
            )

    return long_rows, summary_rows, warnings


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("experiment_dir", type=Path)
    args = parser.parse_args()
    root = args.experiment_dir.resolve()
    plan_path = root / "plan.json"
    if not plan_path.is_file():
        parser.error(f"missing plan.json in {root}")
    expected = json.loads(plan_path.read_text(encoding="utf-8"))

    long_rows = []
    summary_rows = []
    warnings = []
    completed_runs = set()
    for marker in sorted(root.glob("run_*/attempt_*/complete.json")):
        attempt = marker.parent
        try:
            long_part, summary_part, run_warnings = load_attempt(attempt)
        except Exception as exc:
            warnings.append(f"{attempt}: parser error: {exc}")
            continue
        long_rows.extend(long_part)
        summary_rows.extend(summary_part)
        warnings.extend(run_warnings)
        if summary_part:
            completed_runs.add(attempt.parent.name)
    if len(completed_runs) != expected.get("runs"):
        warnings.append(
            f"completed {len(completed_runs)} of {expected.get('runs')} planned independent runs"
        )

    write_csv(
        root / "tcc_instances.csv",
        long_rows,
        [
            "run_id",
            "launch_seq",
            "dispatch_id",
            "stride_bytes",
            "base_offset_bytes",
            "address_count",
            "device_input_ptr",
            "dimension_instance_ordinal",
            "tcc_req",
            "tcc_busy",
        ],
    )
    write_csv(
        root / "pattern_summary.csv",
        summary_rows,
        [
            "run_id",
            "launch_seq",
            "dispatch_id",
            "stride_bytes",
            "base_offset_bytes",
            "address_count",
            "device_input_ptr",
            "tcc_req_sum",
            "tcc_req_nonzero_instances",
            "tcc_req_max_share",
            "tcc_req_effective_instances",
            "tcc_req_cv",
            "tcc_busy_sum",
            "tcc_busy_nonzero_instances",
            "tcc_busy_max_share",
            "tcc_busy_effective_instances",
            "tcc_busy_cv",
        ],
    )

    vectors = defaultdict(lambda: defaultdict(dict))
    for row in long_rows:
        key = (row["stride_bytes"], row["base_offset_bytes"])
        vectors[key][row["run_id"]][row["dimension_instance_ordinal"]] = row["tcc_req"]
    reproducibility_rows = []
    for (stride, offset), by_run in sorted(vectors.items()):
        run_vectors = [
            (run_id, [by_run[run_id].get(i, 0.0) for i in range(32)])
            for run_id in sorted(by_run)
        ]
        similarities = [
            cosine_similarity(left, right)
            for (_, left), (_, right) in itertools.combinations(run_vectors, 2)
        ]
        reproducibility_rows.append(
            {
                "stride_bytes": stride,
                "base_offset_bytes": offset,
                "n_runs": len(run_vectors),
                "median_cross_run_cosine": statistics.median(similarities)
                if similarities
                else "",
            }
        )
    write_csv(
        root / "reproducibility.csv",
        reproducibility_rows,
        ["stride_bytes", "base_offset_bytes", "n_runs", "median_cross_run_cosine"],
    )

    lines = [
        "TCC address-pattern sweep",
        f"completed_runs={len(completed_runs)} planned_runs={expected['runs']}",
        f"patterns_per_run={expected['patterns_per_run']}",
        f"profiled_pattern_records={len(summary_rows)}",
        "Each pattern reads the same number of 128B-aligned addresses; only stride and base offset change.",
        "The profiler JSON stores repeated counter values with DIMENSION_INSTANCE extent metadata. The CSV labels their serialized order as an ordinal; verify ordinal stability before calling it a physical TCC number.",
        "effective_instances = 1 / sum(normalized_request_share^2); 32 is the uniform ideal, lower values indicate concentration.",
        "reproducibility.csv compares per-ordinal TCC_REQ vectors for the same pattern across independent processes; interpret cosine similarity together with concentration, since uniform vectors are similar by construction.",
        "This is an address-mapping screen, not a contention or side-channel result.",
        "",
        "By stride (median over independent runs and base offsets):",
    ]
    for stride in expected["strides_bytes"]:
        rows = [r for r in summary_rows if r["stride_bytes"] == stride]
        if not rows:
            continue
        lines.append(
            f"  stride={stride:5d}B: median_effective_TCCs="
            f"{statistics.median(r['tcc_req_effective_instances'] for r in rows):.2f}, "
            f"median_max_share={statistics.median(r['tcc_req_max_share'] for r in rows):.4f}, "
            f"median_nonzero={statistics.median(r['tcc_req_nonzero_instances'] for r in rows):.1f}/32"
        )

    ranked = sorted(summary_rows, key=lambda r: r["tcc_req_effective_instances"])
    lines.extend(["", "Most concentrated patterns:"])
    for row in ranked[:12]:
        lines.append(
            f"  {row['run_id']} stride={row['stride_bytes']}B "
            f"offset={row['base_offset_bytes']}B "
            f"effective={row['tcc_req_effective_instances']:.2f}/32 "
            f"max_share={row['tcc_req_max_share']:.4f} "
            f"nonzero={row['tcc_req_nonzero_instances']}/32"
        )
    if warnings:
        lines.extend(["", "Warnings:"])
        lines.extend(f"  {warning}" for warning in warnings)
    analysis_path = root / "analysis.txt"
    analysis_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(analysis_path)
    print(root / "pattern_summary.csv")
    print(root / "tcc_instances.csv")
    print(root / "reproducibility.csv")
    return 1 if warnings else 0


if __name__ == "__main__":
    raise SystemExit(main())
