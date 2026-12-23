#!/usr/bin/env python3
"""Build the batch summary with the standard library only (no matplotlib/pandas)."""

from __future__ import annotations

import argparse
import csv
import json
import math
from pathlib import Path


SUMMARY_FIELDS = [
    "combo_id", "lanes", "window_ms", "period_us", "preamble_design",
    "preamble_slots", "payload_slots", "runs_per_group_expected",
    "target_decoded_runs", "target_bijective_runs", "sham_decoded_runs",
    "timing_valid_runs", "quality_rows", "complete",
    "target_bit_errors_strict", "target_bit_decisions_strict",
    "target_bit_BER_strict", "target_symbol_decisions_strict",
    "target_symbol_errors_strict", "target_symbol_accuracy_strict",
    "target_bit_errors_all", "target_bit_decisions_all", "target_bit_BER_all",
    "target_symbol_accuracy_all", "sham_bit_BER", "sham_symbol_accuracy",
    "raw_payload_bps", "amortized_bps", "target_goodput_bps",
    "target_raw_goodput_bps", "calibration_overhead_fraction", "status",
]


def read_json(path: Path) -> dict | None:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def read_csv(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    with path.open(newline="", encoding="utf-8") as stream:
        return list(csv.DictReader(stream))


def truthy(value: object) -> bool:
    return str(value).strip().lower() in ("true", "1", "yes")


def number(value: object) -> float | None:
    try:
        if value is None or value == "":
            return None
        result = float(value)
        return result if math.isfinite(result) else None
    except (TypeError, ValueError):
        return None


def sum_row_metrics(rows: list[dict]) -> dict:
    bit_errors = bit_decisions = 0.0
    symbol_errors = symbol_decisions = 0.0
    for row in rows:
        lanes = int(row.get("lanes", 0))
        for lane in range(lanes):
            slots = number(row.get(f"lane{lane}_payload_slots"))
            if not slots:
                continue
            errors = number(row.get(f"lane{lane}_payload_errors"))
            if errors is None:
                ber = number(row.get(f"lane{lane}_payload_BER"))
                if ber is None:
                    continue
                errors = ber * slots
            bit_errors += errors
            bit_decisions += slots
        symbol_slots = number(row.get("payload_symbol_slots"))
        if symbol_slots:
            symbol_err = number(row.get("payload_symbol_errors"))
            if symbol_err is None:
                accuracy = number(row.get("payload_symbol_accuracy"))
                if accuracy is not None:
                    symbol_err = (1.0 - accuracy) * symbol_slots
            if symbol_err is not None:
                symbol_errors += symbol_err
                symbol_decisions += symbol_slots
    return {
        "bit_errors": bit_errors, "bit_decisions": bit_decisions,
        "bit_BER": bit_errors / bit_decisions if bit_decisions else None,
        "symbol_errors": symbol_errors,
        "symbol_decisions": symbol_decisions,
        "symbol_accuracy": (1.0 - symbol_errors / symbol_decisions
                            if symbol_decisions else None),
    }


def combo_summary(combo_dir: Path, plan: dict) -> dict:
    lanes = int(plan.get("lanes", 0) or 0)
    window_ms = int(plan.get("slot_ms", 0) or 0)
    preamble_slots = int(plan.get("preamble_slots", 0) or 0)
    payload_slots = int(plan.get("payload_slots", 0) or 0)
    rows = read_csv(combo_dir / "preamble_payload_decoder.csv")
    target_rows = [row for row in rows if row.get("group") == "target"]
    sham_rows = [row for row in rows if row.get("group") == "sham"]
    bijective_rows = [row for row in target_rows
                      if truthy(row.get("selected_positions_bijective")) or
                      truthy(row.get("positions_bijective"))]
    strict = sum_row_metrics(bijective_rows)
    all_target = sum_row_metrics(target_rows)
    sham = sum_row_metrics(sham_rows)
    quality = read_csv(combo_dir / "run_quality.csv")
    expected_runs = int(plan.get("runs_per_group", 0) or 0)
    window_s = window_ms / 1000.0 if window_ms else None
    raw_bps = lanes / window_s if window_s else None
    amortized_bps = (lanes * payload_slots /
                     ((preamble_slots + payload_slots) * window_s)
                     if window_s and preamble_slots + payload_slots else None)
    goodput_bps = (amortized_bps * (1.0 - strict["bit_BER"])
                   if amortized_bps is not None and strict["bit_BER"] is not None
                   else None)
    raw_goodput_bps = (raw_bps * (1.0 - strict["bit_BER"])
                       if raw_bps is not None and strict["bit_BER"] is not None
                       else None)
    calibration_overhead_fraction = (
        1.0 - payload_slots / (preamble_slots + payload_slots)
        if preamble_slots + payload_slots else None)
    return {
        "combo_id": combo_dir.name,
        "lanes": lanes,
        "window_ms": window_ms,
        "period_us": plan.get("counter_period_us"),
        "preamble_design": plan.get("preamble_design", ""),
        "preamble_slots": preamble_slots,
        "payload_slots": payload_slots,
        "runs_per_group_expected": expected_runs,
        "target_decoded_runs": len(target_rows),
        "target_bijective_runs": len(bijective_rows),
        "sham_decoded_runs": len(sham_rows),
        "timing_valid_runs": sum(truthy(row.get("timing_valid")) for row in quality),
        "quality_rows": len(quality),
        "complete": (combo_dir / "complete.json").is_file(),
        "target_bit_errors_strict": strict["bit_errors"],
        "target_bit_decisions_strict": strict["bit_decisions"],
        "target_bit_BER_strict": strict["bit_BER"],
        "target_symbol_decisions_strict": strict["symbol_decisions"],
        "target_symbol_errors_strict": strict["symbol_errors"],
        "target_symbol_accuracy_strict": strict["symbol_accuracy"],
        "target_bit_errors_all": all_target["bit_errors"],
        "target_bit_decisions_all": all_target["bit_decisions"],
        "target_bit_BER_all": all_target["bit_BER"],
        "target_symbol_accuracy_all": all_target["symbol_accuracy"],
        "sham_bit_BER": sham["bit_BER"],
        "sham_symbol_accuracy": sham["symbol_accuracy"],
        "raw_payload_bps": raw_bps,
        "amortized_bps": amortized_bps,
        "target_goodput_bps": goodput_bps,
        "target_raw_goodput_bps": raw_goodput_bps,
        "calibration_overhead_fraction": calibration_overhead_fraction,
        "status": "complete" if (combo_dir / "complete.json").is_file() else "partial",
    }


def build_summary_rows(root: Path) -> list[dict]:
    batch_plan = read_json(root / "batch_plan.json") or {}
    rows = []
    for combo in batch_plan.get("combos", []):
        combo_id = combo["combo_id"]
        combo_dir = root / "combos" / combo_id
        combo_plan = read_json(combo_dir / "plan.json") or combo
        if not combo_dir.is_dir():
            rows.append({
                "combo_id": combo_id, "lanes": combo["lanes"],
                "window_ms": combo["window_ms"],
                "period_us": combo.get("period_us"),
                "preamble_design": "one_hot_zero",
                "preamble_slots": combo.get("preamble_slots"),
                "payload_slots": combo.get("payload_slots"),
                "runs_per_group_expected": combo.get("runs_per_group"),
                "target_decoded_runs": 0, "target_bijective_runs": 0,
                "sham_decoded_runs": 0, "timing_valid_runs": 0,
                "quality_rows": 0, "complete": False, "status": "missing",
            })
            continue
        rows.append(combo_summary(combo_dir, combo_plan))
    rows.sort(key=lambda row: (int(row.get("lanes") or 0),
                               int(row.get("window_ms") or 0)))
    return rows


def write_summary(root: Path) -> list[dict]:
    rows = build_summary_rows(root)
    with (root / "batch_summary.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=SUMMARY_FIELDS,
                                extrasaction="ignore", lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    (root / "batch_summary.json").write_text(
        json.dumps(rows, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return rows


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("batch_dir", type=Path)
    args = parser.parse_args()
    root = args.batch_dir.resolve()
    if not (root / "batch_plan.json").is_file():
        parser.error(f"missing batch_plan.json under {root}")
    rows = write_summary(root)
    ok = sum(bool(row.get("complete")) for row in rows)
    print(f"summary rows={len(rows)} complete_combinations={ok}/{len(rows)}")
    print(root / "batch_summary.csv")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
