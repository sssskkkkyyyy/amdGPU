#!/usr/bin/env python3
"""Run a 1..32-lane TCC_BUSY campaign with one-hot or simultaneous coded calibration."""

from __future__ import annotations

import argparse
import csv
import json
import os
import random
import socket
import subprocess
import sys
import time
from pathlib import Path

import run_tcc_busy_preamble_multi_lane as multi
import run_tcc_busy_two_lane as pilot
from tcc_busy_preamble_codes import CODE_LENGTH, codes_for_lanes, symbols_for_codes


ROOT = Path(__file__).resolve().parents[1]
GROUPS = ("target", "sham")
SUPPORTED_LANES = (1, 2, 4, 8, 16, 32)


def one_hot(lanes: int, lane: int) -> str:
    return "".join("1" if index == lane else "0" for index in range(lanes))


def make_schedule(path: Path, seed: int, lanes: int, repeats: int,
                  payload_slots: int, slot_seconds: float) -> list[str]:
    if repeats < 2 or payload_slots < 4 or payload_slots % 2:
        raise ValueError("invalid one-hot preamble or payload slot count")
    preamble_rng = random.Random(seed)
    payload_rng = random.SystemRandom()
    if repeats % 2:
        raise ValueError("preamble repeats must be even for split-half balance")
    half = repeats // 2
    preamble: list[str] = []
    for _ in range(2):
        block = []
        for lane in range(lanes):
            block.extend([one_hot(lanes, lane)] * half)
        block.extend(["0" * lanes] * half)
        preamble_rng.shuffle(block)
        preamble.extend(block)

    lane_payloads = []
    for _ in range(lanes):
        bits = [0] * (payload_slots // 2) + [1] * (payload_slots // 2)
        payload_rng.shuffle(bits)
        lane_payloads.append(bits)
    payload = ["".join(str(lane_payloads[lane][slot])
                        for lane in range(lanes))
               for slot in range(payload_slots)]
    labels = preamble + payload
    phases = ["preamble"] * len(preamble) + ["payload"] * len(payload)
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(("slot", "symbol", "seconds", "phase"))
        for index, (symbol, phase) in enumerate(zip(labels, phases)):
            writer.writerow((index, symbol, f"{slot_seconds:.6f}", phase))
    return labels


def make_coded_schedule(path: Path, lanes: int, payload_slots: int,
                        slot_seconds: float) -> list[str]:
    """32 public balanced calibration symbols, then a long held-out payload."""
    codes = codes_for_lanes(lanes)
    preamble = symbols_for_codes(codes)
    if len(preamble) != CODE_LENGTH:
        raise ValueError("coded preamble length mismatch")
    payload_rng = random.SystemRandom()
    lane_payloads = []
    for _ in range(lanes):
        bits = [0] * (payload_slots // 2) + [1] * (payload_slots // 2)
        payload_rng.shuffle(bits)
        lane_payloads.append(bits)
    payload = ["".join(str(lane_payloads[lane][slot])
                        for lane in range(lanes))
               for slot in range(payload_slots)]
    labels = preamble + payload
    phases = ["preamble"] * len(preamble) + ["payload"] * len(payload)
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(("slot", "symbol", "seconds", "phase"))
        for index, (symbol, phase) in enumerate(zip(labels, phases)):
            writer.writerow((index, symbol, f"{slot_seconds:.6f}", phase))
    return labels


def build(out_dir: Path) -> tuple[Path, Path]:
    hipcc = Path(os.environ.get("HIPCC", "/opt/rocm/bin/hipcc"))
    build_dir = ROOT / "build"
    build_dir.mkdir(exist_ok=True)
    monitor = build_dir / "tcc_device_counter_probe"
    victim = build_dir / "tcc_busy_preamble_32lane_victim"
    commands = [
        [str(hipcc), "-O2", "-std=c++17",
         str(ROOT / "src" / "tcc_device_counter_probe.cpp"),
         "-lrocprofiler-sdk", "-lhsa-runtime64", "-o", str(monitor)],
        [str(hipcc), "-O2", "-std=c++17",
         str(ROOT / "src" / "tcc_busy_preamble_32lane_victim.cpp"),
         "-o", str(victim)],
    ]
    with (out_dir / "build.log").open("w", encoding="utf-8") as log:
        for command in commands:
            log.write("$ " + " ".join(command) + "\n")
            log.flush()
            result = subprocess.run(command, cwd=ROOT, stdout=log,
                                    stderr=subprocess.STDOUT, text=True)
            if result.returncode:
                raise RuntimeError(f"hipcc exited {result.returncode}; inspect {out_dir / 'build.log'}")
    pilot.write_json(out_dir / "build_complete.json", {
        "monitor_sha256": multi.sha256(monitor),
        "victim_sha256": multi.sha256(victim),
        "git_commit": pilot.git_commit(),
    })
    return monitor, victim


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", type=int, default=0)
    parser.add_argument("--lanes", type=int, choices=SUPPORTED_LANES, default=32,
                        help="number of parallel lanes; default 32")
    parser.add_argument("--runs-per-group", type=int, default=8)
    parser.add_argument("--preamble-design", choices=("one_hot_zero", "coded_hadamard32"),
                        default="one_hot_zero")
    parser.add_argument("--preamble-repeats", type=int, default=16,
                        help="one-hot mode only: repeats of each lane symbol and all-zero")
    parser.add_argument("--payload-slots", type=int, default=None,
                        help="default 64 for one_hot_zero, 1024 for coded_hadamard32")
    parser.add_argument("--slot-ms", type=int, default=10)
    parser.add_argument("--period-us", type=int, default=1000)
    parser.add_argument("--ops-per-lane-dispatch", type=int, default=(1 << 17))
    parser.add_argument("--dispatches-per-slot", type=int, default=5,
                        help="default 5 keeps total atomic work near the four-lane 40-dispatch campaign")
    parser.add_argument("--max-slot-jitter-us", type=float, default=5000.0)
    parser.add_argument("--seed", type=int, default=20261226)
    parser.add_argument("--out", default=None)
    parser.add_argument("--plan-only", action="store_true")
    parser.add_argument("--build-only", action="store_true")
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()

    if args.device < 0 or args.runs_per_group < 4:
        parser.error("--device must be nonnegative and --runs-per-group >= 4")
    if args.payload_slots is None:
        args.payload_slots = 1024 if args.preamble_design == "coded_hadamard32" else 64
    if args.preamble_design == "one_hot_zero" and (
            args.preamble_repeats < 8 or args.preamble_repeats % 2):
        parser.error("--preamble-repeats must be even and >= 8 for the split discovery half")
    if args.payload_slots < 32 or args.payload_slots % 2:
        parser.error("--payload-slots must be even and >= 32")
    if args.slot_ms < 2 or args.period_us < 100:
        parser.error("--slot-ms must be >= 2 and --period-us >= 100")
    if not (1 <= args.ops_per_lane_dispatch <= (1 << 17)):
        parser.error("--ops-per-lane-dispatch must be in 1..131072")
    if not (1 <= args.dispatches_per_slot <= 10000):
        parser.error("--dispatches-per-slot must be in 1..10000")
    if not (0 < args.max_slot_jitter_us <= 5000):
        parser.error("--max-slot-jitter-us must be in (0, 5000]")

    preamble_slots = (CODE_LENGTH if args.preamble_design == "coded_hadamard32"
                      else (args.lanes + 1) * args.preamble_repeats)
    if args.out is None:
        if args.preamble_design == "coded_hadamard32":
            args.out = f"results/tcc_busy_coded_{args.lanes}lane_{args.slot_ms}ms_01"
        else:
            args.out = f"results/tcc_busy_preamble_{args.lanes}lane_10ms_01"
    out_dir = Path(args.out).resolve()
    if out_dir == ROOT or ROOT not in out_dir.parents:
        parser.error("--out must be a child of the repository")

    run_order = [(group, repetition) for group in GROUPS
                 for repetition in range(1, args.runs_per_group + 1)]
    random.Random(args.seed ^ 0x70A3).shuffle(run_order)
    preamble_seeds = {
        f"{group}_r{repetition:02d}": args.seed + index * 100003 + repetition
        for index, (group, repetition) in enumerate(run_order, start=1)
    }
    run_seconds = ((preamble_slots + args.payload_slots) *
                   args.slot_ms / 1000.0)
    sources = [ROOT / "src" / "tcc_device_counter_probe.cpp",
               ROOT / "src" / "tcc_busy_preamble_32lane_victim.cpp",
               ROOT / "scripts" / "run_tcc_busy_preamble_multi_lane.py",
               ROOT / "scripts" / "analyze_tcc_busy_preamble_multi_lane.py",
               ROOT / "scripts" / "analyze_tcc_busy_preamble_coded.py",
               ROOT / "scripts" / "tcc_busy_preamble_codes.py",
               Path(__file__).resolve()]
    plan = {
        "experiment": out_dir.name,
        "device": args.device,
        "lanes": args.lanes,
        "sensor": "separate ordinary-user process sampling all 32 TCC_BUSY VECTOR_SLOT records",
        "victim": "separate same-UID HIP process; 8 KiB aligned window; 32 addresses at 256-byte strides",
        "address_offsets_bytes": {f"lane{lane}": lane * 256
                                    for lane in range(args.lanes)},
        "preamble_design": args.preamble_design,
        "preamble_repeats": args.preamble_repeats if args.preamble_design == "one_hot_zero" else 0,
        "preamble": ("32 simultaneous balanced lane codes; 16 high and 16 low calibration slots per lane; mapping and thresholds fit jointly"
                     if args.preamble_design == "coded_hadamard32" else
                     "for each lane, repeats a single-active lane symbol and the all-zero idle symbol; positions and thresholds are selected per lane with all other lanes idle"),
        "payload": "per-lane balanced random N-bit symbols; payload labels are not passed to the sampler or decoder",
        "runs_per_group": args.runs_per_group,
        "groups": list(GROUPS),
        "seed": args.seed,
        "public_preamble_seeds": preamble_seeds,
        "preamble_slots": preamble_slots,
        "payload_slots": args.payload_slots,
        "slots_per_run": preamble_slots + args.payload_slots,
        "slot_ms": args.slot_ms,
        "counter_period_us": args.period_us,
        "ops_per_active_lane_per_dispatch": args.ops_per_lane_dispatch,
        "dispatches_per_target_slot": args.dispatches_per_slot,
        "max_slot_jitter_us": args.max_slot_jitter_us,
        "max_slot_lateness_us": args.max_slot_jitter_us,
        "independent_unit": "whole run; counter samples and slots are nested observations",
        "run_order": [f"{group}_r{repetition:02d}"
                      for group, repetition in run_order],
        "scheduled_measurement_seconds": run_seconds * len(run_order),
        "limitations": [
            "Preamble calibration assumes the receiver knows the public one-hot and all-zero preamble labels.",
            "Returned vector positions are not verified physical TCC identifiers.",
            "Victim and observer share a Unix account; cross-UID access is not tested.",
            "The experiment uses synchronized synthetic slots and does not recover an application secret.",
            "The 32-lane pilot uses a reduced per-lane dose of 5 dispatches/slot and 131072 atomics/dispatch/lane; compare with the 4-lane 40-dispatch campaign before attributing a negative result to lane count alone.",
        ],
        "git_commit": pilot.git_commit(),
        "source_sha256": {str(path.relative_to(ROOT)): multi.sha256(path)
                           for path in sources},
    }
    if args.plan_only:
        print(json.dumps(plan, indent=2))
        return 0
    if os.name != "posix":
        print("campaign execution requires the Linux ROCm server", file=sys.stderr)
        return 2
    if args.resume:
        if not out_dir.is_dir():
            print(f"--resume requires an existing campaign directory: {out_dir}",
                  file=sys.stderr)
            return 2
        try:
            previous_plan = json.loads((out_dir / "plan.json").read_text(encoding="utf-8"))
            previous_design = previous_plan.get("preamble_design", "one_hot_zero")
            if previous_design != plan.get("preamble_design", "one_hot_zero"):
                raise ValueError(
                    f"calibration mode changed: existing {previous_design!r}, "
                    f"requested {plan.get('preamble_design')!r}")
            run_order, preamble_seeds = multi.resume_plan(out_dir, plan)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            print(f"RESUME_REJECTED: {exc}", file=sys.stderr)
            return 2
        pilot.write_json(out_dir / f"resume_{int(time.time())}.json", {
            "utc_epoch": time.time(), "arguments": vars(args),
            "git_commit": pilot.git_commit(),
        })
    else:
        if out_dir.exists():
            print(f"output already exists; choose a new directory or use --resume: {out_dir}",
                  file=sys.stderr)
            return 2
        out_dir.mkdir(parents=True)
        pilot.write_json(out_dir / "plan.json", plan)
        pilot.write_json(out_dir / "environment.json", {
            "utc_epoch": time.time(), "hostname": socket.gethostname(),
            "platform": sys.platform, "euid": os.geteuid(),
            "groups": os.getgroups(),
            "HIP_VISIBLE_DEVICES": os.environ.get("HIP_VISIBLE_DEVICES"),
            "ROCR_VISIBLE_DEVICES": os.environ.get("ROCR_VISIBLE_DEVICES"),
            "git_commit": pilot.git_commit(),
        })
    try:
        monitor_bin, victim_bin = build(out_dir)
    except Exception as exc:
        pilot.write_json(out_dir / "failed.json", {"status": "build_failed",
                                                   "error": str(exc)})
        archive_path = multi.archive(out_dir)
        print(f"BUILD_FAILED: {exc}\nArchive: {archive_path}", file=sys.stderr)
        return 1
    if args.build_only:
        print(f"BUILD_COMPLETE: {out_dir / 'build.log'}")
        return 0

    completed = []
    failures = []
    for index, (group, repetition) in enumerate(run_order, start=1):
        run_id = f"{group}_r{repetition:02d}"
        run_dir = out_dir / run_id
        complete_path = run_dir / "complete.json"
        if complete_path.is_file():
            try:
                with complete_path.open(encoding="utf-8") as stream:
                    previous_result = json.load(stream)
                if previous_result.get("status") == "complete":
                    completed.append(previous_result)
                    print(f"[{index}/{len(run_order)}] {run_id}: already complete, skipping",
                          flush=True)
                    continue
            except (OSError, json.JSONDecodeError):
                pass
        run_dir.mkdir(exist_ok=True)
        if any(run_dir.iterdir()):
            attempt_dir = multi.preserve_failed_attempt(run_dir)
            print(f"[{index}/{len(run_order)}] {run_id}: preserving prior attempt at {attempt_dir}",
                  flush=True)
        if args.preamble_design == "coded_hadamard32":
            labels = make_coded_schedule(
                run_dir / "schedule.csv", args.lanes,
                args.payload_slots, args.slot_ms / 1000.0)
        else:
            labels = make_schedule(
                run_dir / "schedule.csv",
                preamble_seeds[run_id], args.lanes, args.preamble_repeats,
                args.payload_slots, args.slot_ms / 1000.0)
        print(f"[{index}/{len(run_order)}] {run_id}: {args.lanes} lanes, "
              f"{preamble_slots} {args.preamble_design} calibration + "
              f"{args.payload_slots} payload slots", flush=True)
        try:
            result = multi.run_one(
                run_dir, monitor_bin, victim_bin, args.device, group,
                labels, args.lanes, run_seconds, args.period_us,
                args.ops_per_lane_dispatch, args.dispatches_per_slot,
                args.max_slot_jitter_us)
            result["preamble_slots"] = preamble_slots
            result["payload_slots"] = args.payload_slots
            pilot.write_json(complete_path, result)
            completed.append(result)
        except Exception as exc:
            error = {"run_id": run_id, "group": group,
                     "status": "failed", "error": str(exc),
                     "git_commit": pilot.git_commit()}
            pilot.write_json(run_dir / "failed.json", error)
            failures.append(error)
            print(f"RUN_FAILED: {run_id}: {exc}; continuing with remaining runs",
                  file=sys.stderr, flush=True)

    if failures:
        pilot.write_json(out_dir / "failed.json", {
            "status": "partial", "failed_runs": failures,
            "completed_runs": len(completed), "expected_runs": len(run_order),
        })
    else:
        pilot.write_json(out_dir / "complete.json", {
            "status": "complete", "expected_runs": len(run_order),
            "completed_runs": len(completed), "git_commit": pilot.git_commit(),
        })
        stale_failure = out_dir / "failed.json"
        if stale_failure.exists():
            stale_failure.unlink()
    analyzer_script = ("analyze_tcc_busy_preamble_coded.py"
                       if args.preamble_design == "coded_hadamard32"
                       else "analyze_tcc_busy_preamble_multi_lane.py")
    analyzer = [sys.executable,
                str(ROOT / "scripts" / analyzer_script),
                str(out_dir)]
    with (out_dir / "analysis_runner.log").open("w", encoding="utf-8") as log:
        analysis = subprocess.run(analyzer, cwd=ROOT, stdout=log,
                                  stderr=subprocess.STDOUT, text=True)
    if analysis.returncode:
        archive_path = multi.archive(out_dir)
        print(f"ANALYSIS_FAILED: see {out_dir / 'analysis_runner.log'}\n"
              f"Archive: {archive_path}", file=sys.stderr, flush=True)
        return 1
    archive_path = multi.archive(out_dir)
    if failures:
        print(f"Partial: {out_dir}\nUnfinished runs: " +
              ", ".join(item["run_id"] for item in failures) +
              f"\nAnalysis: {out_dir / 'preamble_payload_analysis.txt'}\n"
              f"Archive: {archive_path}", file=sys.stderr, flush=True)
        return 1
    print(f"Complete: {out_dir}\nArchive: {archive_path}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
