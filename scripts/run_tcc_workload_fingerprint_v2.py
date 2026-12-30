#!/usr/bin/env python3
"""Collect labeled TCC_BUSY traces for co-resident GPU workload fingerprinting."""

from __future__ import annotations

import argparse
import csv
import json
import os
import random
import re
import subprocess
import sys
import time
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
COUNTERS = ("TCC_BUSY", "TCC_CYCLE", "TCC_EA_RDREQ_LEVEL")
TRACE_NAMES = {
    "TCC_BUSY": "trace_busy.csv",
    "TCC_CYCLE": "trace_cycle.csv",
    "TCC_EA_RDREQ_LEVEL": "trace_ea_level.csv",
}
DEFAULT_WORKLOADS = (
    "idle", "vector_add", "copy", "transpose", "reduction",
    "gemm", "conv", "atomic_hist", "random",
)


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


def build(out_dir: Path) -> tuple[Path, Path]:
    hipcc = Path(os.environ.get("HIPCC", "/opt/rocm/bin/hipcc"))
    build_dir = ROOT / "build"
    build_dir.mkdir(exist_ok=True)
    monitor = build_dir / "tcc_device_counter_probe"
    victim = build_dir / "tcc_workload_fingerprint_victim"
    commands = [
        [str(hipcc), "-O2", "-std=c++17",
         str(ROOT / "src" / "tcc_device_counter_probe.cpp"),
         "-lrocprofiler-sdk", "-lhsa-runtime64", "-o", str(monitor)],
        [str(hipcc), "-O2", "-std=c++17",
         str(ROOT / "src" / "tcc_workload_fingerprint_victim.cpp"),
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


def compact_traces(samples_path: Path, run_dir: Path) -> None:
    """Convert multi-counter monitor rows to one compact trace per counter."""
    data: dict[str, dict[int, tuple[int, list[tuple[int, float]]]]] = {
        name: {} for name in COUNTERS
    }
    with samples_path.open(newline="", encoding="utf-8") as stream:
        for row in csv.DictReader(stream):
            name = row.get("counter")
            if name not in data:
                continue
            sample = int(row["sample"])
            epoch_ns = int(row["epoch_ns"])
            record_index = int(row["record_index"])
            value = float(row["value"])
            entry = data[name].setdefault(sample, (epoch_ns, []))
            entry[1].append((record_index, value))
    for name in COUNTERS:
        fields = ["sample", "epoch_ns"] + [f"slot{slot}" for slot in range(32)]
        with (run_dir / TRACE_NAMES[name]).open("w", newline="", encoding="utf-8") as stream:
            writer = csv.DictWriter(stream, fieldnames=fields, lineterminator="\n")
            writer.writeheader()
            for sample in sorted(data[name]):
                epoch_ns, records = data[name][sample]
                values = [value for _, value in sorted(records)]
                row = {"sample": sample, "epoch_ns": epoch_ns}
                for slot in range(32):
                    row[f"slot{slot}"] = values[slot] if slot < len(values) else ""
                writer.writerow(row)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", type=int, default=0)
    parser.add_argument("--workloads", default=",".join(DEFAULT_WORKLOADS))
    parser.add_argument("--runs-per-class", type=int, default=12)
    parser.add_argument("--seconds", type=float, default=1.0)
    parser.add_argument("--period-us", type=int, default=1000)
    parser.add_argument("--seed", type=int, default=20261229)
    parser.add_argument("--out", default="results/tcc_workload_fingerprint_02")
    parser.add_argument("--plan-only", action="store_true")
    parser.add_argument("--build-only", action="store_true")
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()

    workloads = [item.strip() for item in args.workloads.split(",") if item.strip()]
    if not workloads or any(item not in DEFAULT_WORKLOADS for item in workloads):
        parser.error("--workloads must be a comma-separated subset of " + ",".join(DEFAULT_WORKLOADS))
    if args.seconds <= 0 or args.period_us < 100 or args.runs_per_class < 4:
        parser.error("require seconds>0, period_us>=100, runs_per_class>=4")
    out_dir = Path(args.out).resolve()
    if out_dir == ROOT or ROOT not in out_dir.parents:
        parser.error("--out must be a child of the repository")
    plan = {
        "experiment": out_dir.name,
        "device": args.device,
        "workloads": workloads,
        "runs_per_class": args.runs_per_class,
        "seconds": args.seconds,
        "period_us": args.period_us,
        "sample_period_ms": args.period_us / 1000.0,
        "seed": args.seed,
        "counters": list(COUNTERS),
        "monitor": "separate ordinary-user device counter process; three TCC counters; aggregate records; no fast-instances",
        "victim": "separate HIP process; one labelled workload class per run",
        "threat_model": "same-host, same-account GPU access; device-level counters, not per-process attribution",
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
        for key in ("device", "workloads", "runs_per_class", "seconds", "period_us", "seed", "counters"):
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

    pairs = [(workload, repetition) for workload in workloads
             for repetition in range(1, args.runs_per_class + 1)]
    random.Random(args.seed ^ 0x51F7).shuffle(pairs)
    results = []
    for index, (workload, repetition) in enumerate(pairs, start=1):
        run_id = f"r{repetition:02d}"
        run_dir = out_dir / "runs" / workload / run_id
        trace_paths = [run_dir / TRACE_NAMES[name] for name in COUNTERS]
        metadata_path = run_dir / "complete.json"
        if args.resume and all(path.is_file() for path in trace_paths) and metadata_path.is_file():
            results.append(json.loads(metadata_path.read_text(encoding="utf-8")))
            continue
        run_dir.mkdir(parents=True, exist_ok=True)
        start_path = run_dir / "start_at.txt"
        monitor_ready = run_dir / "monitor.ready"
        victim_ready = run_dir / "workload.ready"
        monitor_cmd = [
            str(monitor_bin), "--device", str(args.device),
            "--seconds", f"{args.seconds:.6f}", "--period-us", str(args.period_us),
            "--counters", ",".join(COUNTERS),
            "--out", str(run_dir / "samples.csv"),
            "--ready-file", str(monitor_ready), "--start-file", str(start_path),
        ]
        victim_cmd = [str(victim_bin), str(args.device), workload,
                      f"{args.seconds:.6f}", str(start_path), str(victim_ready),
                      str(run_dir / "workload.csv")]
        monitor = victim = None
        try:
            with (run_dir / "monitor.log").open("w", encoding="utf-8") as monitor_log, \
                 (run_dir / "workload.log").open("w", encoding="utf-8") as workload_log:
                monitor_env = os.environ.copy()
                monitor_env["TCC_COUNTERS"] = ",".join(COUNTERS)
                monitor_env["TCC_DEVICE_ORDINAL"] = str(args.device)
                monitor = subprocess.Popen(monitor_cmd, cwd=run_dir,
                                           stdout=monitor_log, stderr=subprocess.STDOUT,
                                           env=monitor_env)
                wait_ready(monitor_ready, monitor, 120, "monitor")
                if workload != "idle":
                    victim = subprocess.Popen(victim_cmd, cwd=run_dir,
                                              stdout=workload_log, stderr=subprocess.STDOUT)
                    wait_ready(victim_ready, victim, 120, "workload victim")
                wall_now = time.time()
                steady_now = time.monotonic()
                start_epoch = wall_now + 3.0
                start_steady = steady_now + 3.0
                start_path.write_text(f"{start_epoch:.9f} {start_steady:.9f}\n",
                                      encoding="utf-8")
                timeout = args.seconds + 120.0
                monitor_code = monitor.wait(timeout=timeout)
                victim_code = victim.wait(timeout=timeout) if victim is not None else 0
                if monitor_code or victim_code:
                    raise RuntimeError(
                        f"monitor_exit={monitor_code}, workload_exit={victim_code}")
            monitor_text = (run_dir / "monitor.log").read_text(encoding="utf-8", errors="replace")
            selected = re.search(r"device_counter_ready device=(\d+)", monitor_text)
            if selected is None:
                raise RuntimeError("monitor log has no device_counter_ready line")
            if int(selected.group(1)) != args.device:
                raise RuntimeError(
                    f"monitor selected device={selected.group(1)} but requested device={args.device}")
            compact_traces(run_dir / "samples.csv", run_dir)
            metadata = {
                "run_id": run_id, "workload": workload, "group": "fingerprint",
                "counters": list(COUNTERS),
                "device": args.device,
                "seconds": args.seconds, "period_us": args.period_us,
                "start_epoch": start_epoch, "status": "complete",
            }
            write_json(metadata_path, metadata)
            results.append(metadata)
            print(f"[{index}/{len(pairs)}] {workload}/{run_id}: complete", flush=True)
        except Exception as exc:
            write_json(run_dir / "failed.json", {
                "run_id": run_id, "workload": workload, "error": str(exc),
            })
            print(f"[{index}/{len(pairs)}] {workload}/{run_id}: FAILED {exc}",
                  file=sys.stderr, flush=True)
        finally:
            terminate(victim)
            terminate(monitor)

    complete = [item for item in results if item.get("status") == "complete"]
    summary = {
        "experiment": out_dir.name,
        "workloads": workloads,
        "runs_per_class": args.runs_per_class,
        "seconds": args.seconds,
        "period_us": args.period_us,
        "completed_runs": len(complete),
        "expected_runs": len(pairs),
        "status": "complete" if len(complete) == len(pairs) else "partial",
    }
    write_json(out_dir / "dataset_summary.json", summary)
    print(f"DATASET_COMPLETE {len(complete)}/{len(pairs)}", flush=True)
    return 0 if len(complete) == len(pairs) else 3


if __name__ == "__main__":
    raise SystemExit(main())
