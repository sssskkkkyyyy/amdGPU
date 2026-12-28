#!/usr/bin/env python3
"""Run the TCC_BUSY lane-count x slot-window preamble sweep."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_LANES = (1, 2, 4, 8, 16, 32)
DEFAULT_WINDOWS_MS = (2, 5, 10, 20, 50)
RUNNER = ROOT / "scripts" / "run_tcc_busy_preamble_32lane.py"


def parse_list(value: str, kind: type) -> list:
    return [kind(item.strip()) for item in value.split(",") if item.strip()]


def combo_parameters(lanes: int, window_ms: int, args: argparse.Namespace,
                     seed: int) -> dict:
    period_us = min(1000, max(100, window_ms * 100))
    jitter_us = min(5000, max(250, window_ms * 500))
    dispatches = 4 * window_ms
    design = args.preamble_design
    payload_slots = (args.total_payload_bits // lanes
                     if args.total_payload_bits is not None else args.payload_slots)
    if design == "adaptive":
        # Coded 1/2-lane calibration already worked; only the 4-lane
        # calibration showed wrong position assignments.  Use short one-hot
        # calibration only at 4 lanes and keep simultaneous codes elsewhere.
        if lanes == 4:
            design = "one_hot_zero"
        else:
            design = "coded_hadamard32"
        if (lanes >= 16 and args.high_lane_payload_slots is not None and
                args.total_payload_bits is None):
            payload_slots = args.high_lane_payload_slots
    if design == "coded_hadamard32":
        preamble_slots = 32
        repeats = 0
    else:
        preamble_slots = (lanes + 1) * args.preamble_repeats
        repeats = args.preamble_repeats
    run_seconds = ((preamble_slots + payload_slots) *
                   window_ms / 1000.0)
    return {
        "lanes": lanes,
        "window_ms": window_ms,
        "seed": seed,
        "period_us": period_us,
        "dispatches_per_slot": dispatches,
        "ops_per_lane_dispatch": args.ops_per_lane_dispatch,
        "max_slot_jitter_us": jitter_us,
        "preamble_design": design,
        "preamble_repeats": repeats,
        "preamble_slots": preamble_slots,
        "payload_slots": payload_slots,
        "runs_per_group": args.runs_per_group,
        "run_seconds": run_seconds,
        "scheduled_measurement_seconds": run_seconds * 2 * args.runs_per_group,
        "combo_id": f"lanes{lanes:02d}_window{window_ms:02d}ms",
        "active_lanes_note": ("simultaneous 32-slot balanced codes; per-run mapping and thresholds"
                              if design == "coded_hadamard32" else
                              "short one-hot/all-zero calibration; per-run positions and thresholds"),
    }


def write_json(path: Path, value: object) -> None:
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n",
                    encoding="utf-8")


def read_json(path: Path) -> dict | None:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", type=int, default=0)
    parser.add_argument("--lanes", default=",".join(map(str, DEFAULT_LANES)),
                        help="comma-separated lane counts; default 1,2,4,8,16,32")
    parser.add_argument("--windows-ms", default=",".join(map(str, DEFAULT_WINDOWS_MS)),
                        help="comma-separated slot durations in ms; default 2,5,10,20,50")
    parser.add_argument("--runs-per-group", type=int, default=4,
                        help="target and sham runs per lane/window combination; default 4")
    parser.add_argument("--preamble-design", choices=("one_hot_zero", "coded_hadamard32", "adaptive"),
                        default="one_hot_zero")
    parser.add_argument("--preamble-repeats", type=int, default=16)
    parser.add_argument("--payload-slots", type=int, default=None,
                        help="default 64 for one_hot_zero, 1024 for coded/adaptive")
    parser.add_argument("--total-payload-bits", type=int, default=None,
                        help="if set, payload_slots = total_payload_bits / lanes for every lane count")
    parser.add_argument("--high-lane-payload-slots", type=int, default=None,
                        help="adaptive mode: payload slots for lanes >= 16")
    parser.add_argument("--ops-per-lane-dispatch", type=int, default=16384)
    parser.add_argument("--base-seed", type=int, default=20261228)
    parser.add_argument("--max-attempts", type=int, default=2,
                        help="initial run plus at most one --resume retry per combination")
    parser.add_argument("--out", default="results/tcc_busy_preamble_batch_01")
    parser.add_argument("--plan-only", action="store_true")
    parser.add_argument("--no-plot", action="store_true",
                        help="skip plotting; batch_summary.csv/json are still written")
    args = parser.parse_args()

    lanes_list = parse_list(args.lanes, int)
    windows_list = parse_list(args.windows_ms, int)
    if not lanes_list or any(lanes < 1 or lanes > 32 for lanes in lanes_list):
        parser.error("--lanes must contain integers in 1..32")
    if not windows_list or any(window < 1 for window in windows_list):
        parser.error("--windows-ms must contain positive integers")
    if args.runs_per_group < 2:
        parser.error("--runs-per-group must be >= 2")
    if args.payload_slots is None:
        args.payload_slots = 1024 if args.preamble_design in ("coded_hadamard32", "adaptive") else 64
    if args.preamble_design in ("one_hot_zero", "adaptive") and (
            args.preamble_repeats < 8 or args.preamble_repeats % 2):
        parser.error("--preamble-repeats must be even and >= 8")
    if args.payload_slots < 32 or args.payload_slots % 2:
        parser.error("--payload-slots must be even and >= 32")
    if args.high_lane_payload_slots is not None and (
            args.high_lane_payload_slots < 32 or args.high_lane_payload_slots % 2):
        parser.error("--high-lane-payload-slots must be even and >= 32")
    if args.total_payload_bits is not None:
        if args.total_payload_bits <= 0:
            parser.error("--total-payload-bits must be positive")
        if any(args.total_payload_bits % lanes for lanes in lanes_list):
            parser.error("--total-payload-bits must be divisible by every requested lane count")
    if args.max_attempts < 1:
        parser.error("--max-attempts must be >= 1")

    out_dir = Path(args.out).resolve()
    if out_dir == ROOT or ROOT not in out_dir.parents:
        parser.error("--out must be a child of the repository")

    combos = []
    for index, lanes in enumerate(lanes_list):
        for window_index, window_ms in enumerate(windows_list):
            seed = args.base_seed + index * 1000 + window_index
            params = combo_parameters(lanes, window_ms, args, seed)
            params["out"] = str(out_dir / "combos" / params["combo_id"])
            combos.append(params)
    batch_plan = {
        "experiment": out_dir.name,
        "device": args.device,
        "lanes": lanes_list,
        "windows_ms": windows_list,
        "runs_per_group": args.runs_per_group,
        "preamble_design": args.preamble_design,
        "preamble_repeats": args.preamble_repeats if args.preamble_design != "coded_hadamard32" else 0,
        "payload_slots": None if args.total_payload_bits is not None else args.payload_slots,
        "total_payload_bits": args.total_payload_bits,
        "high_lane_payload_slots": args.high_lane_payload_slots,
        "ops_per_lane_dispatch": args.ops_per_lane_dispatch,
        "base_seed": args.base_seed,
        "max_attempts": args.max_attempts,
        "combos": combos,
        "total_scheduled_measurement_seconds": sum(
            combo["scheduled_measurement_seconds"] for combo in combos),
        "sync_assumption": "Slot timing uses a shared monotonic future start. Calibration is a fixed setup cost: primary payload-only bandwidth/goodput exclude it; target_goodput/amortized fields still retain the counted-calibration diagnostic. When --total-payload-bits is set, each run sends the same total payload bits and payload_slots = total/lanes.",
        "definitions": {
            "window_ms": "symbol slot duration",
            "raw_payload_bps": "lanes / (window_ms / 1000)",
            "amortized_bps": "lanes * payload_slots / ((preamble_slots + payload_slots) * window_s)",
            "period_us": "min(1000, max(100, window_ms * 100))",
            "dispatches_per_slot": "4 * window_ms (maintains the 32-lane 10 ms 40 x 16384 setting)",
            "max_slot_jitter_us": "min(5000, max(250, window_ms * 500))",
            "ber": "aggregate bit error rate across lanes and target runs; strict uses only positions_bijective runs",
        },
        "git_commit": subprocess.run(
            ["git", "-C", str(ROOT), "rev-parse", "HEAD"],
            check=True, capture_output=True, text=True).stdout.strip(),
    }
    if args.plan_only:
        print(json.dumps(batch_plan, indent=2))
        return 0
    if os.name != "posix":
        print("campaign execution requires the Linux ROCm server", file=sys.stderr)
        return 2

    existing_plan = read_json(out_dir / "batch_plan.json")
    if existing_plan is not None:
        keys = ("lanes", "windows_ms", "runs_per_group", "preamble_design",
                "preamble_repeats", "payload_slots", "ops_per_lane_dispatch",
                "base_seed", "max_attempts", "device")
        mismatches = []
        for key in keys:
            previous_value = existing_plan.get(key)
            if key == "preamble_design" and previous_value is None:
                previous_value = "one_hot_zero"  # plans written before coded mode
            if previous_value != batch_plan.get(key):
                mismatches.append(key)
        if existing_plan.get("combos") != batch_plan.get("combos"):
            mismatches.append("combos")
        if mismatches:
            print("BATCH_PLAN_MISMATCH: " + ", ".join(mismatches), file=sys.stderr)
            return 2
    else:
        out_dir.mkdir(parents=True, exist_ok=True)
        write_json(out_dir / "batch_plan.json", batch_plan)
    logs_dir = out_dir / "logs"
    logs_dir.mkdir(exist_ok=True)
    manifest_path = out_dir / "batch_manifest.json"

    results = []
    for index, combo in enumerate(combos, start=1):
        combo_out = Path(combo["out"])
        status = {"combo_id": combo["combo_id"], "status": "pending",
                  "attempts": [], "complete": False,
                  "lanes": combo["lanes"], "window_ms": combo["window_ms"]}
        if read_json(combo_out / "complete.json") is not None:
            status["status"] = "complete"
            status["complete"] = True
            print(f"[{index}/{len(combos)}] {combo['combo_id']}: already complete",
                  flush=True)
            results.append(status)
            write_json(manifest_path, {"batch_plan": "batch_plan.json",
                                       "results": results})
            continue
        for attempt in range(1, args.max_attempts + 1):
            command = [
                sys.executable, str(RUNNER),
                "--lanes", str(combo["lanes"]),
                "--device", str(args.device),
                "--runs-per-group", str(args.runs_per_group),
                "--preamble-design", str(combo["preamble_design"]),
                "--preamble-repeats", str(combo["preamble_repeats"]),
                "--payload-slots", str(combo["payload_slots"]),
                "--slot-ms", str(combo["window_ms"]),
                "--period-us", str(combo["period_us"]),
                "--ops-per-lane-dispatch", str(args.ops_per_lane_dispatch),
                "--dispatches-per-slot", str(combo["dispatches_per_slot"]),
                "--max-slot-jitter-us", str(combo["max_slot_jitter_us"]),
                "--seed", str(combo["seed"]),
                "--out", str(combo_out),
            ]
            if (combo_out / "plan.json").is_file() and \
                    read_json(combo_out / "complete.json") is None:
                command.append("--resume")
            log_path = logs_dir / f"{combo['combo_id']}.attempt{attempt:02d}.log"
            started = time.time()
            with log_path.open("w", encoding="utf-8") as log:
                log.write("$ " + " ".join(command) + "\n")
                log.flush()
                completed = subprocess.run(command, cwd=ROOT, stdout=log,
                                           stderr=subprocess.STDOUT, text=True)
            duration = time.time() - started
            is_complete = read_json(combo_out / "complete.json") is not None
            status["attempts"].append({
                "attempt": attempt, "returncode": completed.returncode,
                "seconds": duration, "log": str(log_path),
                "complete": is_complete,
            })
            status["status"] = "complete" if is_complete else "partial_or_failed"
            status["complete"] = is_complete
            print(f"[{index}/{len(combos)}] {combo['combo_id']} attempt "
                  f"{attempt}: complete={is_complete} rc={completed.returncode} "
                  f"({duration:.1f}s)", flush=True)
            if is_complete:
                break
        if not status.get("complete") and not status["attempts"]:
            status["status"] = "missing"
        results.append(status)
        write_json(manifest_path, {"batch_plan": "batch_plan.json",
                                   "results": results})
    complete_count = sum(item.get("complete", False) for item in results)
    write_json(manifest_path, {
        "batch_plan": "batch_plan.json",
        "results": results,
        "complete_combinations": complete_count,
        "total_combinations": len(results),
    })
    print(f"BATCH_COMPLETE_COMBINATIONS {complete_count}/{len(results)}", flush=True)
    summary_script = ROOT / "scripts" / "summarize_tcc_busy_preamble_batch.py"
    summary_log = out_dir / "summary.log"
    with summary_log.open("w", encoding="utf-8") as log:
        summary_result = subprocess.run(
            [sys.executable, str(summary_script), str(out_dir)],
            cwd=ROOT, stdout=log, stderr=subprocess.STDOUT, text=True)
    print(f"SUMMARY_EXIT {summary_result.returncode}: {summary_log}", flush=True)
    if not args.no_plot:
        plotter = ROOT / "scripts" / "plot_tcc_busy_preamble_batch.py"
        plot_log = out_dir / "plotting.log"
        with plot_log.open("w", encoding="utf-8") as log:
            result = subprocess.run([sys.executable, str(plotter), str(out_dir)],
                                    cwd=ROOT, stdout=log, stderr=subprocess.STDOUT,
                                    text=True)
        print(f"PLOTTING_EXIT {result.returncode}: {plot_log}", flush=True)
        if result.returncode:
            print("PLOTTING_WARNING: install matplotlib/pandas locally to plot; "
                  "batch_summary.csv/json are already written", flush=True)
    print(f"Batch directory: {out_dir}", flush=True)
    if summary_result.returncode:
        return 1
    return 0 if complete_count == len(results) else 3


if __name__ == "__main__":
    raise SystemExit(main())
