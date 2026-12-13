#!/usr/bin/env python3
"""Compare device-wide TCC samples with local and separate-process activity."""

from __future__ import annotations

import argparse
import json
import os
import random
import socket
import subprocess
import sys
import time
from pathlib import Path

from run_tcc_counter_visibility import (
    archive, build, git_commit, make_schedule, process_access_metadata,
    terminate, wait_ready, write_json,
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", type=int, default=0)
    parser.add_argument("--runs", type=int, default=8,
                        help="independent runs per condition; default 8")
    parser.add_argument("--slots", type=int, default=32,
                        help="balanced active/idle slots per run; default 32")
    parser.add_argument("--slot-ms", type=int, default=500)
    parser.add_argument("--period-ms", type=int, default=100)
    parser.add_argument("--working-set-mib", type=int, default=64,
                        choices=(1, 2, 4, 8, 16, 32, 64))
    parser.add_argument("--seed", type=int, default=20261217)
    parser.add_argument("--out", default="results/tcc_counter_scope_01")
    parser.add_argument("--plan-only", action="store_true")
    parser.add_argument("--build-only", action="store_true")
    args = parser.parse_args()
    if args.device < 0 or args.runs < 2 or args.slots < 8 or args.slots % 2:
        parser.error("--device >= 0, --runs >= 2, and even --slots >= 8 required")
    if args.slot_ms < 250 or args.period_ms < 20:
        parser.error("--slot-ms >= 250 and --period-ms >= 20 required")

    root = Path(__file__).resolve().parents[1]
    out_dir = Path(args.out).resolve()
    if out_dir == root or root not in out_dir.parents:
        parser.error("--out must be a child directory of the repository")
    seconds = args.slots * args.slot_ms / 1000.0
    conditions = [(scope, mode, repetition)
                  for scope in ("local", "cross")
                  for mode in ("read_t", "sham")
                  for repetition in range(1, args.runs + 1)]
    run_order = list(conditions)
    random.Random(args.seed ^ 0x53434F50).shuffle(run_order)
    plan = {
        "experiment": out_dir.name,
        "device": args.device,
        "working_set_mib": args.working_set_mib,
        "conditions": ["local_read_t", "local_sham", "cross_read_t", "cross_sham"],
        "runs_per_condition": args.runs,
        "condition_run_order": [f"{scope}_{mode}_r{rep}" for scope, mode, rep in run_order],
        "slots_per_run": args.slots,
        "slot_ms": args.slot_ms,
        "counter_period_ms": args.period_ms,
        "measurement_seconds_per_run": seconds,
        "minimum_scheduled_measurement_seconds": seconds * len(run_order),
        "method": "same ROCprofiler device-counting service and counter sample API in both topologies",
        "local": "sampler process also runs the read_t kernel on a worker thread; sham uses the same process and schedule without GPU kernels",
        "cross": "sampler process launches no kernels; a separate HIP victim process runs the same read_t kernel and schedule",
        "victim_kernel": "volatile 64-bit working-set reads, four reads per address, same reduction and partial-output store in both modes",
        "independent_unit": "complete process run; sample intervals and slots are nested measurements",
        "git_commit": git_commit(root),
    }
    if args.plan_only:
        print(json.dumps(plan, indent=2))
        print("run: python3 scripts/run_tcc_counter_scope_control.py --device 0 --runs 8 --out results/tcc_counter_scope_01")
        print("analyze: python3 scripts/analyze_tcc_counter_scope_control.py results/tcc_counter_scope_01")
        return 0
    if os.name != "posix":
        print("campaign execution requires Linux; use --plan-only on this host", file=sys.stderr)
        return 2
    if out_dir.exists():
        print(f"output already exists; choose a new directory: {out_dir}", file=sys.stderr)
        return 2

    hipcc = Path(os.environ.get("HIPCC", "/opt/rocm/bin/hipcc"))
    if args.build_only:
        out_dir.mkdir(parents=True)
        try:
            build(root, hipcc, out_dir)
        except Exception as exc:
            write_json(out_dir / "build_failed.json", {"error": str(exc)})
            print(f"BUILD_FAILED: {exc}", file=sys.stderr)
            return 1
        print(f"BUILD_COMPLETE: {out_dir / 'build.log'}")
        return 0

    out_dir.mkdir(parents=True)
    write_json(out_dir / "plan.json", plan)
    write_json(out_dir / "environment.json", {
        "utc_epoch": time.time(), "hostname": socket.gethostname(),
        "platform": sys.platform, **process_access_metadata(),
        "HIP_VISIBLE_DEVICES": os.environ.get("HIP_VISIBLE_DEVICES"),
        "ROCR_VISIBLE_DEVICES": os.environ.get("ROCR_VISIBLE_DEVICES"),
        "git_commit": git_commit(root),
    })
    try:
        monitor_bin, victim_bin = build(root, hipcc, out_dir)
    except Exception as exc:
        write_json(out_dir / "failed.json", {"status": "build_failed", "error": str(exc)})
        archive_path = archive(out_dir)
        print(f"BUILD_FAILED: {exc}\nArchive: {archive_path}", file=sys.stderr)
        return 1

    completed = []
    failure = None
    bytes_count = args.working_set_mib * 1024 * 1024
    for index, (scope, mode, repetition) in enumerate(run_order, start=1):
        run_id = f"{scope}_{mode}_r{repetition:02d}"
        run_dir = out_dir / run_id
        run_dir.mkdir()
        schedule_path = run_dir / "schedule.csv"
        # Reuse the same randomized label sequence for all four conditions
        # within a repetition, enabling a matched run-level contrast.
        make_schedule(schedule_path, args.seed + repetition,
                      args.slots, args.slot_ms / 1000.0)
        start_path = run_dir / "start_at.txt"
        monitor_ready = run_dir / "monitor.ready"
        victim_ready = run_dir / "victim.ready"
        duration = seconds + 1.0
        monitor_cmd = [
            str(monitor_bin), "--device", str(args.device),
            "--seconds", f"{duration:.6f}", "--period-ms", str(args.period_ms),
            "--out", str(run_dir / "samples.csv"),
            "--ready-file", str(monitor_ready), "--start-file", str(start_path),
        ]
        victim_cmd = None
        if scope == "local":
            monitor_cmd += ["--local-mode", mode, "--schedule", str(schedule_path),
                            "--work-log", str(run_dir / "local_work.csv"),
                            "--working-set-bytes", str(bytes_count)]
        else:
            victim_cmd = [
                str(victim_bin), str(args.device), mode, str(schedule_path),
                str(start_path), str(victim_ready), str(run_dir / "victim.csv"),
                str(bytes_count),
            ]
        write_json(run_dir / "commands.json", {"monitor": monitor_cmd,
                                                "victim": victim_cmd})
        monitor_log = (run_dir / "monitor.log").open("w", encoding="utf-8")
        victim_log = (run_dir / "victim.log").open("w", encoding="utf-8") if victim_cmd else None
        monitor = victim = None
        try:
            monitor = subprocess.Popen(monitor_cmd, cwd=root, stdout=monitor_log,
                                       stderr=subprocess.STDOUT, text=True)
            wait_ready(monitor_ready, monitor, 90, "monitor")
            if victim_cmd:
                victim = subprocess.Popen(victim_cmd, cwd=root, stdout=victim_log,
                                          stderr=subprocess.STDOUT, text=True)
                wait_ready(victim_ready, victim, 60, "victim")
            start_epoch = time.time() + 2.0
            start_path.write_text(f"{start_epoch:.9f}\n", encoding="utf-8")
            try:
                monitor_code = monitor.wait(timeout=duration + 60)
                victim_code = victim.wait(timeout=30) if victim else 0
            except subprocess.TimeoutExpired as exc:
                raise RuntimeError(f"{run_id} timed out; inspect process logs") from exc
            if monitor_code != 0 or victim_code != 0:
                raise RuntimeError(f"{run_id} failed: monitor={monitor_code}, victim={victim_code}")
            metadata = {
                "run_id": run_id, "status": "complete", "scope": scope,
                "condition": f"{scope}_{mode}", "mode": mode,
                "repetition": repetition,
                "working_set_mib": args.working_set_mib,
                "start_epoch": start_epoch, "slots": args.slots,
                "slot_ms": args.slot_ms, "period_ms": args.period_ms,
                "monitor_exit": monitor_code, "victim_exit": victim_code,
                "git_commit": git_commit(root),
            }
            write_json(run_dir / "complete.json", metadata)
            completed.append(run_id)
            print(f"[{index}/{len(run_order)}] {run_id}: complete", flush=True)
        except Exception as exc:
            failure = str(exc)
            write_json(run_dir / "failed.json", {"run_id": run_id,
                                                 "status": "failed", "error": failure})
            print(f"[{index}/{len(run_order)}] {run_id} failed: {failure}", file=sys.stderr, flush=True)
        finally:
            terminate(victim)
            terminate(monitor)
            monitor_log.close()
            if victim_log:
                victim_log.close()
        if failure:
            break

    if failure:
        write_json(out_dir / "failed.json", {"status": "partial", "error": failure,
                                             "completed_runs": completed})
    else:
        write_json(out_dir / "complete.json", {"status": "complete",
                                               "completed_runs": completed,
                                               "run_count": len(completed)})
    analyzer = root / "scripts" / "analyze_tcc_counter_scope_control.py"
    result = subprocess.run([sys.executable, str(analyzer), str(out_dir)], cwd=root,
                            capture_output=True, text=True)
    print(result.stdout, end="")
    if result.returncode:
        print(result.stderr, file=sys.stderr)
    archive_path = archive(out_dir)
    print(f"{'Complete' if not failure and result.returncode == 0 else 'Partial'}: {out_dir}")
    print(f"Archive: {archive_path}")
    return 0 if not failure and result.returncode == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
