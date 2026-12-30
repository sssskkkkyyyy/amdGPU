#!/usr/bin/env python3
"""Screen MI200 TCC counters for cross-process visibility with a mixed victim.

Each run uses one counter in device-counting mode, a separate same-account
victim process, and randomized balanced active/idle slots. The active slots
execute read, write, copy, and atomic kernels back-to-back so a counter that
responds to any of those traffic types can show a signal.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import random
import subprocess
import sys
import time
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_COUNTERS = [
    "TCC_BUSY", "TCC_CYCLE", "TCC_BUBBLE",
    "TCC_REQ", "TCC_STREAMING_REQ", "TCC_NC_REQ", "TCC_UC_REQ", "TCC_CC_REQ", "TCC_RW_REQ",
    "TCC_READ", "TCC_WRITE", "TCC_ATOMIC", "TCC_HIT", "TCC_MISS",
    "TCC_PROBE", "TCC_PROBE_ALL",
    "TCC_WRITEBACK", "TCC_NORMAL_WRITEBACK", "TCC_ALL_TC_OP_WB_WRITEBACK",
    "TCC_NORMAL_EVICT", "TCC_ALL_TC_OP_INV_EVICT",
    "TCC_TAG_STALL",
    "TCC_EA",
    "TCC_PERF_SEL_EA_RDREQ", "TCC_PERF_SEL_EA_RDREQ_LEVEL",
    "TCC_PERF_SEL_EA_WRREQ", "TCC_PERF_SEL_EA_WRREQ_ATOMIC",
    "TCC_PERF_SEL_EA_WRREQ_ATOMIC_LEVEL", "TCC_PERF_SEL_EA_WRREQ_LEVEL",
    "TCC_EA_RDREQ", "TCC_EA_RDREQ_32B", "TCC_EA_RD_UNCACHED_32B",
    "TCC_EA_RDREQ_LEVEL", "TCC_EA_RDREQ_DRAM",
    "TCC_EA_RDREQ_IO_CREDIT_STALL", "TCC_EA_RDREQ_GMI_CREDIT_STALL",
    "TCC_EA_RDREQ_DRAM_CREDIT_STALL",
    "TCC_EA_WRREQ", "TCC_EA_WRREQ_64B", "TCC_EA_WR_UNCACHED_32B",
    "TCC_EA_WRREQ_LEVEL", "TCC_EA_WRREQ_DRAM",
    "TCC_EA_WRREQ_STALL", "TCC_EA_WRREQ_IO_CREDIT_STALL",
    "TCC_EA_WRREQ_GMI_CREDIT_STALL", "TCC_EA_WRREQ_DRAM_CREDIT_STALL",
    "TCC_TOO_MANY_EA_WRREQS_STALL", "TCC_EA_ATOMIC", "TCC_EA_ATOMIC_LEVEL",
]


def write_json(path: Path, value: object) -> None:
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def wait_ready(path: Path, process: subprocess.Popen, timeout_s: float, label: str) -> None:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if path.is_file():
            return
        code = process.poll()
        if code is not None:
            raise RuntimeError(f"{label} exited {code} before ready")
        time.sleep(0.02)
    raise RuntimeError(f"timed out waiting for {label} ready file {path}")


def terminate(process: subprocess.Popen | None) -> None:
    if process is None or process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)


def make_schedule(path: Path, seed: int, slots: int, slot_seconds: float) -> list[str]:
    labels = ["active"] * (slots // 2) + ["idle"] * (slots // 2)
    random.Random(seed).shuffle(labels)
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(("slot", "label", "seconds"))
        for index, label in enumerate(labels):
            writer.writerow((index, label, f"{slot_seconds:.6f}"))
    return labels


def build(out_dir: Path) -> tuple[Path, Path]:
    hipcc = Path(os.environ.get("HIPCC", "/opt/rocm/bin/hipcc"))
    build_dir = ROOT / "build"
    build_dir.mkdir(exist_ok=True)
    monitor = build_dir / "tcc_device_counter_probe"
    victim = build_dir / "tcc_counter_screen_victim"
    commands = [
        [str(hipcc), "-O2", "-std=c++17",
         str(ROOT / "src" / "tcc_device_counter_probe.cpp"),
         "-lrocprofiler-sdk", "-lhsa-runtime64", "-o", str(monitor)],
        [str(hipcc), "-O2", "-std=c++17",
         str(ROOT / "src" / "tcc_counter_screen_victim.cpp"),
         "-o", str(victim)],
    ]
    with (out_dir / "build.log").open("w", encoding="utf-8") as log:
        for command in commands:
            log.write("$ " + " ".join(command) + "\n")
            log.flush()
            result = subprocess.run(command, cwd=ROOT, stdout=log,
                                    stderr=subprocess.STDOUT, text=True)
            if result.returncode:
                raise RuntimeError(f"hipcc exited {result.returncode}; see {out_dir / 'build.log'}")
    return monitor, victim


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", type=int, default=0)
    parser.add_argument("--counters", default=",".join(DEFAULT_COUNTERS),
                        help="comma-separated TCC_* counter names")
    parser.add_argument("--runs-per-counter", type=int, default=2)
    parser.add_argument("--slots", type=int, default=16)
    parser.add_argument("--slot-ms", type=int, default=250)
    parser.add_argument("--period-us", type=int, default=20000)
    parser.add_argument("--seed", type=int, default=20261229)
    parser.add_argument("--out", default="results/tcc_counter_scope_screen_01")
    parser.add_argument("--plan-only", action="store_true")
    parser.add_argument("--build-only", action="store_true")
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()

    counters = [item.strip() for item in args.counters.split(",") if item.strip()]
    if not counters or any(not name.startswith("TCC_") for name in counters):
        parser.error("--counters must be TCC_* names")
    if args.runs_per_counter < 1 or args.slots < 8 or args.slots % 2:
        parser.error("--runs-per-counter >=1 and --slots even >=8 required")
    if args.slot_ms < 50 or args.period_us < 1000:
        parser.error("--slot-ms >=50 and --period-us >=1000 required")
    if len(counters) != len(set(counters)):
        parser.error("duplicate counter names")
    out_dir = Path(args.out).resolve()
    if out_dir == ROOT or ROOT not in out_dir.parents:
        parser.error("--out must be a child of the repository")
    total_seconds = args.slots * args.slot_ms / 1000.0
    plan = {
        "experiment": out_dir.name,
        "device": args.device,
        "counters": counters,
        "runs_per_counter": args.runs_per_counter,
        "slots": args.slots,
        "slot_ms": args.slot_ms,
        "total_seconds": total_seconds,
        "period_us": args.period_us,
        "seed": args.seed,
        "mode": "device counting, one counter per monitor session, separate victim",
        "victim_mode": "mixed active: read/write/copy/atomic each round; idle slots no kernels",
        "threat_model": "same-host, same-account GPU access; device-level counter, not per-process attribution",
        "start_lead_seconds": 3.0,
        "git_commit": subprocess.run(["git", "-C", str(ROOT), "rev-parse", "HEAD"],
                                     check=True, capture_output=True, text=True).stdout.strip(),
    }
    if args.plan_only:
        print(json.dumps(plan, indent=2, sort_keys=True))
        return 0
    if os.name != "posix":
        print("collection requires the Linux ROCm server", file=sys.stderr)
        return 2
    if out_dir.exists() and not args.resume:
        print(f"output exists; use --resume or a new directory: {out_dir}", file=sys.stderr)
        return 2
    out_dir.mkdir(parents=True, exist_ok=True)
    plan_path = out_dir / "plan.json"
    if args.resume and plan_path.exists():
        previous = json.loads(plan_path.read_text(encoding="utf-8"))
        for key in ("counters", "runs_per_counter", "slots", "slot_ms", "period_us", "seed"):
            if previous.get(key) != plan.get(key):
                print(f"RESUME_MISMATCH: {key}", file=sys.stderr)
                return 2
    else:
        write_json(plan_path, plan)
    try:
        monitor_bin, victim_bin = build(out_dir)
    except Exception as exc:
        print(f"BUILD_FAILED: {exc}", file=sys.stderr)
        return 1
    if args.build_only:
        print(f"BUILD_COMPLETE: {out_dir / 'build.log'}")
        return 0

    jobs = [(counter, repetition) for counter in counters
            for repetition in range(1, args.runs_per_counter + 1)]
    results = []
    for index, (counter, repetition) in enumerate(jobs, start=1):
        run_id = f"r{repetition:02d}"
        run_dir = out_dir / "runs" / counter / run_id
        completed = run_dir / "complete.json"
        if args.resume and completed.is_file():
            results.append(json.loads(completed.read_text(encoding="utf-8")))
            continue
        run_dir.mkdir(parents=True, exist_ok=True)
        schedule_path = run_dir / "schedule.csv"
        labels = make_schedule(schedule_path, args.seed + index * 7919,
                               args.slots, args.slot_ms / 1000.0)
        start_path = run_dir / "start_at.txt"
        monitor_ready = run_dir / "monitor.ready"
        victim_ready = run_dir / "victim.ready"
        monitor_cmd = [
            str(monitor_bin), "--device", str(args.device),
            "--seconds", f"{total_seconds:.6f}", "--period-us", str(args.period_us),
            "--counters", counter, "--out", str(run_dir / "samples.csv"),
            "--ready-file", str(monitor_ready), "--start-file", str(start_path),
        ]
        victim_cmd = [str(victim_bin), str(args.device), str(schedule_path),
                      str(start_path), str(victim_ready),
                      str(run_dir / "victim.csv"), "mixed"]
        monitor = victim = None
        try:
            with (run_dir / "monitor.log").open("w", encoding="utf-8") as monitor_log, \
                 (run_dir / "victim.log").open("w", encoding="utf-8") as victim_log:
                # The probe prioritizes the TCC_COUNTERS environment variable over
                # its --counters CLI argument. An inherited TCC_COUNTERS from an
                # earlier shell experiment would silently collect the old counter
                # set for every directory; force this run's single counter here.
                monitor_env = os.environ.copy()
                monitor_env["TCC_COUNTERS"] = counter
                monitor_env["TCC_DEVICE_ORDINAL"] = str(args.device)
                monitor = subprocess.Popen(monitor_cmd, cwd=run_dir,
                                           stdout=monitor_log, stderr=subprocess.STDOUT,
                                           env=monitor_env)
                wait_ready(monitor_ready, monitor, 120, "monitor")
                victim = subprocess.Popen(victim_cmd, cwd=run_dir,
                                          stdout=victim_log, stderr=subprocess.STDOUT)
                wait_ready(victim_ready, victim, 120, "victim")
                wall_now = time.time()
                steady_now = time.monotonic()
                start_epoch = wall_now + 3.0
                start_steady = steady_now + 3.0
                start_path.write_text(f"{start_epoch:.9f} {start_steady:.9f}\n",
                                      encoding="utf-8")
                timeout = total_seconds + 120.0
                monitor_code = monitor.wait(timeout=timeout)
                victim_code = victim.wait(timeout=timeout)
                if monitor_code or victim_code:
                    raise RuntimeError(f"monitor_exit={monitor_code}, victim_exit={victim_code}")
            metadata = {
                "run_id": run_id, "counter": counter, "condition": "mixed",
                "status": "complete", "start_epoch": start_epoch,
                "seconds": total_seconds, "slots": args.slots,
                "slot_ms": args.slot_ms, "period_us": args.period_us,
                "active_slots": labels.count("active"), "idle_slots": labels.count("idle"),
            }
            write_json(completed, metadata)
            results.append(metadata)
            print(f"[{index}/{len(jobs)}] {counter}/{run_id}: complete", flush=True)
        except Exception as exc:
            write_json(run_dir / "failed.json", {
                "run_id": run_id, "counter": counter, "error": str(exc),
            })
            print(f"[{index}/{len(jobs)}] {counter}/{run_id}: FAILED {exc}",
                  file=sys.stderr, flush=True)
        finally:
            terminate(victim)
            terminate(monitor)

    summary = {
        "experiment": out_dir.name, "counters": counters,
        "runs_per_counter": args.runs_per_counter, "completed_runs": len(results),
        "expected_runs": len(jobs),
        "status": "complete" if len(results) == len(jobs) else "partial",
    }
    write_json(out_dir / "dataset_summary.json", summary)
    print(f"DATASET_COMPLETE {len(results)}/{len(jobs)}", flush=True)
    return 0 if len(results) == len(jobs) else 3


if __name__ == "__main__":
    raise SystemExit(main())
