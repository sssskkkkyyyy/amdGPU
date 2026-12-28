#!/usr/bin/env python3
"""Run a two/four-lane TCC_BUSY pilot with a public per-run preamble."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import random
import shutil
import socket
import subprocess
import sys
import tarfile
import time
from pathlib import Path

import run_tcc_busy_two_lane as pilot


ROOT = Path(__file__).resolve().parents[1]
GROUPS = ("target", "sham")
SUPPORTED_LANES = (2, 4)


def symbols_for_lanes(lanes: int) -> tuple[str, ...]:
    return tuple(format(value, f"0{lanes}b") for value in range(1 << lanes))


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def make_schedule(path: Path, seed: int, symbols: tuple[str, ...],
                  preamble_slots: int, payload_slots: int,
                  slot_seconds: float) -> list[str]:
    if len(symbols) != 1 << len(symbols[0]):
        raise ValueError("symbol table is not a complete bit alphabet")
    if preamble_slots % len(symbols) or payload_slots % len(symbols):
        raise ValueError("each phase must be divisible by the symbol count")
    preamble_rng = random.Random(seed)
    payload_rng = random.SystemRandom()
    labels: list[str] = []
    phases: list[str] = []
    for phase, count in (("preamble", preamble_slots), ("payload", payload_slots)):
        block = [symbol for symbol in symbols
                 for _ in range(count // len(symbols))]
        (preamble_rng if phase == "preamble" else payload_rng).shuffle(block)
        labels.extend(block)
        phases.extend([phase] * count)
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(("slot", "symbol", "seconds", "phase"))
        for index, (symbol, phase) in enumerate(zip(labels, phases)):
            writer.writerow((index, symbol, f"{slot_seconds:.6f}", phase))
    return labels


def archive(out_dir: Path) -> Path:
    archive_path = out_dir.with_suffix(".tar.gz")
    temporary = Path(str(archive_path) + ".tmp")
    with tarfile.open(temporary, "w:gz") as stream:
        stream.add(out_dir, arcname=out_dir.name)
    temporary.replace(archive_path)
    return archive_path


def preserve_failed_attempt(run_dir: Path) -> Path:
    attempts = run_dir / "attempts"
    attempts.mkdir(exist_ok=True)
    number = 1
    while (attempts / f"attempt_{number:02d}").exists():
        number += 1
    attempt_dir = attempts / f"attempt_{number:02d}"
    attempt_dir.mkdir()
    for item in list(run_dir.iterdir()):
        if item == attempts:
            continue
        shutil.move(str(item), str(attempt_dir / item.name))
    return attempt_dir


def resume_plan(out_dir: Path, expected: dict) -> tuple[list[tuple[str, int]], dict[str, int]]:
    plan_path = out_dir / "plan.json"
    if not plan_path.is_file():
        raise ValueError(f"--resume requires an existing {plan_path}")
    with plan_path.open(encoding="utf-8") as stream:
        previous = json.load(stream)
    keys = ("experiment", "device", "lanes", "runs_per_group", "groups", "seed",
            "preamble_slots", "payload_slots", "slot_ms", "counter_period_us",
            "ops_per_active_lane_per_dispatch", "dispatches_per_target_slot",
            "max_slot_jitter_us")
    mismatches = [key for key in keys if previous.get(key) != expected.get(key)]
    if mismatches:
        raise ValueError("--resume parameters differ from the original plan: " +
                         ", ".join(mismatches))
    run_order = []
    for run_id in previous.get("run_order", []):
        try:
            group, repetition = run_id.rsplit("_r", 1)
            pair = (group, int(repetition))
        except (ValueError, AttributeError) as exc:
            raise ValueError(f"invalid run id in original plan: {run_id!r}") from exc
        if pair[0] not in GROUPS or pair[1] < 1:
            raise ValueError(f"invalid run id in original plan: {run_id!r}")
        run_order.append(pair)
    expected_ids = {f"{group}_r{repetition:02d}"
                    for group in GROUPS
                    for repetition in range(1, int(expected["runs_per_group"]) + 1)}
    actual_ids = {f"{group}_r{repetition:02d}" for group, repetition in run_order}
    seeds = previous.get("public_preamble_seeds", {})
    if (len(run_order) != len(expected_ids) or actual_ids != expected_ids or
            len(seeds) != len(expected_ids) or set(seeds) != expected_ids):
        raise ValueError("original plan has an incomplete run order or preamble seed map")
    return run_order, {key: int(value) for key, value in seeds.items()}


def build(out_dir: Path) -> tuple[Path, Path]:
    hipcc = Path(os.environ.get("HIPCC", "/opt/rocm/bin/hipcc"))
    build_dir = ROOT / "build"
    build_dir.mkdir(exist_ok=True)
    monitor = build_dir / "tcc_device_counter_probe"
    victim = build_dir / "tcc_busy_preamble_multi_lane_victim"
    commands = [
        [str(hipcc), "-O2", "-std=c++17",
         str(ROOT / "src" / "tcc_device_counter_probe.cpp"),
         "-lrocprofiler-sdk", "-lhsa-runtime64", "-o", str(monitor)],
        [str(hipcc), "-O2", "-std=c++17",
         str(ROOT / "src" / "tcc_busy_preamble_multi_lane_victim.cpp"),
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
        "monitor_sha256": sha256(monitor), "victim_sha256": sha256(victim),
        "git_commit": pilot.git_commit(),
    })
    return monitor, victim


def run_one(run_dir: Path, monitor_bin: Path, victim_bin: Path,
            device: int, group: str, labels: list[str], lanes: int,
            seconds: float, period_us: int, ops_per_lane: int,
            dispatches_per_slot: int,
            max_slot_jitter_us: float) -> dict:
    start_path = run_dir / "start_at.txt"
    monitor_ready = run_dir / "monitor.ready"
    victim_ready = run_dir / "victim.ready"
    monitor_seconds = seconds + 1.0
    monitor_cmd = [
        str(monitor_bin), "--device", str(device),
        "--seconds", f"{monitor_seconds:.6f}",
        "--period-us", str(period_us),
        "--counters", "TCC_BUSY", "--fast-instances",
        "--out", str(run_dir / "samples.csv"),
        "--ready-file", str(monitor_ready),
        "--start-file", str(start_path),
    ]
    victim_cmd = [
        str(victim_bin), str(device),
        "sham" if group == "sham" else "target",
        str(run_dir / "schedule.csv"), str(start_path),
        str(victim_ready), str(run_dir / "victim.csv"), str(ops_per_lane),
        f"{max_slot_jitter_us:.3f}", str(dispatches_per_slot),
    ]
    pilot.write_json(run_dir / "commands.json", {
        "monitor": monitor_cmd, "victim": victim_cmd,
        "lanes": lanes,
        "monitor_receives_schedule": False,
        "monitor_receives_labels": False,
    })
    monitor = victim = None
    try:
        with (run_dir / "monitor.log").open("w", encoding="utf-8") as monitor_log, \
             (run_dir / "victim.log").open("w", encoding="utf-8") as victim_log:
            monitor_env = os.environ.copy()
            monitor_env["TCC_COUNTERS"] = "TCC_BUSY"
            monitor = subprocess.Popen(monitor_cmd, cwd=run_dir,
                                       stdout=monitor_log,
                                       stderr=subprocess.STDOUT, env=monitor_env)
            pilot.wait_ready(monitor_ready, monitor, 120, "device counter sampler")
            victim = subprocess.Popen(victim_cmd, cwd=run_dir,
                                      stdout=victim_log,
                                      stderr=subprocess.STDOUT)
            pilot.wait_ready(victim_ready, victim, 120, "victim process")
            wall_now = time.time()
            steady_now = time.monotonic()
            start_epoch = wall_now + 3.0
            start_steady = steady_now + 3.0
            start_path.write_text(
                f"{start_epoch:.9f} {start_steady:.9f}\n", encoding="utf-8")
            timeout = monitor_seconds + 120.0
            monitor_code = monitor.wait(timeout=timeout)
            victim_code = victim.wait(timeout=timeout)
            if monitor_code or victim_code:
                raise RuntimeError(
                    f"sampler_exit={monitor_code}, victim_exit={victim_code}")
        sample_count, _ = pilot.check_sample_vectors(run_dir / "samples.csv")
        with (run_dir / "victim.csv").open(newline="", encoding="utf-8") as stream:
            victim_rows = list(csv.DictReader(stream))
        if len(victim_rows) != len(labels):
            raise RuntimeError(f"victim logged {len(victim_rows)}/{len(labels)} slots")
        if [row["symbol"] for row in victim_rows] != labels:
            raise RuntimeError("victim symbol log differs from its blinded schedule")
        for row in victim_rows:
            expected_dispatches = dispatches_per_slot if group != "sham" else 0
            if int(row["dispatches"]) != expected_dispatches:
                raise RuntimeError(
                    f"workload dose mismatch in slot {row['slot']}: "
                    f"dispatches={row['dispatches']}/{expected_dispatches}")
            for lane in range(lanes):
                bit = int(row["symbol"][lane])
                expected_ops = (bit * ops_per_lane * dispatches_per_slot
                                if group != "sham" else 0)
                actual_ops = int(row[f"lane{lane}_atomic_ops"])
                if actual_ops != expected_ops:
                    raise RuntimeError(
                        f"workload dose mismatch in slot {row['slot']} "
                        f"lane{lane}: ops={actual_ops}/{expected_ops}")
        slot_seconds = seconds / len(labels)
        max_abs_begin_drift_us = max(
            (abs(int(row["begin_epoch_ns"]) -
                 int((start_epoch + index * slot_seconds) * 1e9)) / 1000.0
             for index, row in enumerate(victim_rows)), default=0.0)
        max_slot_lateness_us = max(float(row["slot_lateness_us"])
                                   for row in victim_rows)
        # A late wake at the start of a slot can still finish before the
        # scheduled slot end and is recorded as a diagnostic, not a hard
        # channel failure.  Only an actual overrun past the end invalidates
        # the run's slot timing.
        if max_slot_lateness_us > max_slot_jitter_us:
            raise RuntimeError(
                f"slot timing invalid: max_begin_drift={max_abs_begin_drift_us:.3f} us, "
                f"max_lateness={max_slot_lateness_us:.3f} us, "
                f"limit={max_slot_jitter_us:.3f} us")
        symbol_counts = (
            {symbol: labels.count(symbol) for symbol in symbols_for_lanes(lanes)}
            if lanes <= 4 else None)
        run_result = {
            "run_id": run_dir.name, "group": group, "status": "complete",
            "lanes": lanes,
            "start_epoch": start_epoch, "scheduled_seconds": seconds,
            "slots": len(labels),
            "symbol_counts": symbol_counts,
            "sample_count": sample_count,
            "vector_slots_per_sample": 32,
            "dispatches_per_target_slot": dispatches_per_slot,
            "ops_per_active_lane_per_target_slot": ops_per_lane * dispatches_per_slot,
            "victim_dispatches": sum(int(row["dispatches"]) for row in victim_rows),
            "max_slot_lateness_us": max_slot_lateness_us,
            "max_abs_slot_begin_drift_us": max_abs_begin_drift_us,
            "git_commit": pilot.git_commit(),
        }
        for lane in range(lanes):
            run_result[f"victim_lane{lane}_atomic_ops"] = sum(
                int(row[f"lane{lane}_atomic_ops"]) for row in victim_rows)
        pilot.write_json(run_dir / "complete.json", run_result)
        return run_result
    finally:
        pilot.terminate(victim)
        pilot.terminate(monitor)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", type=int, default=0)
    parser.add_argument("--lanes", type=int, choices=SUPPORTED_LANES, default=4,
                        help="number of parallel bit lanes; default 4")
    parser.add_argument("--runs-per-group", type=int, default=8)
    parser.add_argument("--preamble-slots", type=int, default=None,
                        help="known, balanced N-bit calibration preamble; default 64 for 2 lanes, 256 for 4 lanes")
    parser.add_argument("--payload-slots", type=int, default=64,
                        help="balanced but decoder-unknown payload slots; default 64")
    parser.add_argument("--slot-ms", type=int, default=10)
    parser.add_argument("--period-us", type=int, default=1000)
    parser.add_argument("--ops-per-lane-dispatch", type=int, default=(1 << 17))
    parser.add_argument("--dispatches-per-slot", type=int, default=40)
    parser.add_argument("--max-slot-jitter-us", type=float, default=5000.0)
    parser.add_argument("--seed", type=int, default=20261225)
    parser.add_argument("--out", default=None)
    parser.add_argument("--plan-only", action="store_true")
    parser.add_argument("--build-only", action="store_true")
    parser.add_argument("--resume", action="store_true",
                        help="continue an existing partial campaign; completed runs are skipped")
    args = parser.parse_args()

    if args.device < 0 or args.runs_per_group < 4:
        parser.error("--device must be nonnegative and --runs-per-group >= 4")
    symbols = symbols_for_lanes(args.lanes)
    if args.preamble_slots is None:
        args.preamble_slots = 64 if args.lanes == 2 else 256
    if (args.preamble_slots < 8 * len(symbols) or
            args.preamble_slots % len(symbols) or
            args.payload_slots < 32 or args.payload_slots % len(symbols)):
        parser.error("preamble/payload slots must be divisible by the symbol count; preamble >= 8 symbols, payload >= 32")
    if args.slot_ms < 10 or args.period_us < 100:
        parser.error("--slot-ms must be >= 10 and --period-us >= 100")
    if not (1 <= args.ops_per_lane_dispatch <= (1 << 17)):
        parser.error("--ops-per-lane-dispatch must be in 1..131072")
    if not (1 <= args.dispatches_per_slot <= 10000):
        parser.error("--dispatches-per-slot must be in 1..10000")
    if not (0 < args.max_slot_jitter_us <= 5000):
        parser.error("--max-slot-jitter-us must be in (0, 5000]")

    if args.out is None:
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
    run_seconds = ((args.preamble_slots + args.payload_slots) *
                   args.slot_ms / 1000.0)
    sources = [ROOT / "src" / "tcc_device_counter_probe.cpp",
               ROOT / "src" / "tcc_busy_preamble_multi_lane_victim.cpp",
               ROOT / "scripts" / "run_tcc_busy_two_lane.py",
               ROOT / "scripts" / "analyze_tcc_busy_two_lane.py",
               Path(__file__).resolve(),
               ROOT / "scripts" / "analyze_tcc_busy_preamble_multi_lane.py"]
    plan = {
        "experiment": out_dir.name,
        "device": args.device,
        "lanes": args.lanes,
        "symbols": list(symbols),
        "sensor": "separate ordinary-user process sampling all 32 TCC_BUSY VECTOR_SLOT records",
        "victim": "separate same-UID HIP process; allocation remains alive across preamble and payload",
        "address_offsets_bytes": {f"lane{lane}": lane * 256 for lane in range(args.lanes)},
        "preamble": f"balanced {len(symbols)}-symbol sequence, public to the decoder; used to select positions and thresholds with all other lanes idle",
        "payload": f"balanced {len(symbols)}-symbol sequence; labels are not passed to the sampler or decoder",
        "runs_per_group": args.runs_per_group,
        "groups": list(GROUPS),
        "seed": args.seed,
        "public_preamble_seeds": preamble_seeds,
        "preamble_slots": args.preamble_slots,
        "payload_slots": args.payload_slots,
        "slots_per_run": args.preamble_slots + args.payload_slots,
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
            "Preamble calibration assumes the receiver knows the public preamble labels.",
            "Returned vector positions are not verified physical TCC identifiers.",
            "Victim and observer share a Unix account; cross-UID access is not tested.",
            "The experiment uses synchronized synthetic slots and does not recover an application secret.",
        ],
        "git_commit": pilot.git_commit(),
        "source_sha256": {str(path.relative_to(ROOT)): sha256(path)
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
            run_order, preamble_seeds = resume_plan(out_dir, plan)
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
        archive_path = archive(out_dir)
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
            attempt_dir = preserve_failed_attempt(run_dir)
            print(f"[{index}/{len(run_order)}] {run_id}: preserving prior attempt at {attempt_dir}",
                  flush=True)
        labels = make_schedule(
            run_dir / "schedule.csv",
            preamble_seeds[run_id], symbols,
            args.preamble_slots, args.payload_slots,
            args.slot_ms / 1000.0)
        print(f"[{index}/{len(run_order)}] {run_id}: "
              f"{args.lanes} lanes, {args.preamble_slots} preamble + "
              f"{args.payload_slots} payload slots", flush=True)
        try:
            result = run_one(
                run_dir, monitor_bin, victim_bin, args.device, group,
                labels, args.lanes, run_seconds, args.period_us,
                args.ops_per_lane_dispatch, args.dispatches_per_slot,
                args.max_slot_jitter_us)
            result["preamble_slots"] = args.preamble_slots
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
    analyzer = [sys.executable,
                str(ROOT / "scripts" / "analyze_tcc_busy_preamble_multi_lane.py"),
                str(out_dir)]
    with (out_dir / "analysis_runner.log").open("w", encoding="utf-8") as log:
        analysis = subprocess.run(analyzer, cwd=ROOT, stdout=log,
                                  stderr=subprocess.STDOUT, text=True)
    if analysis.returncode:
        archive_path = archive(out_dir)
        print(f"ANALYSIS_FAILED: see {out_dir / 'analysis_runner.log'}\n"
              f"Archive: {archive_path}", file=sys.stderr, flush=True)
        return 1
    archive_path = archive(out_dir)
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
