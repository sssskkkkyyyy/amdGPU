#!/usr/bin/env python3
"""Probe ordinary-user device-wide TCC counter visibility across processes."""

from __future__ import annotations

import argparse
import csv
import json
import os
import random
import socket
import subprocess
import sys
import tarfile
import time
from pathlib import Path


def git_commit(root: Path) -> str | None:
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            check=True, capture_output=True, text=True)
        return result.stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None


def write_json(path: Path, obj: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, indent=2, sort_keys=True) + "\n",
                    encoding="utf-8")


def process_access_metadata() -> dict:
    import grp
    import pwd

    euid = os.geteuid()
    try:
        username = pwd.getpwuid(euid).pw_name
    except KeyError:
        username = None
    groups = []
    for gid in sorted(set(os.getgroups()) | {os.getegid()}):
        try:
            groups.append({"gid": gid, "name": grp.getgrgid(gid).gr_name})
        except KeyError:
            groups.append({"gid": gid, "name": None})
    cap_eff = None
    try:
        for line in Path("/proc/self/status").read_text(encoding="utf-8").splitlines():
            if line.startswith("CapEff:"):
                cap_eff = line.split("\t", 1)[1].strip()
                break
    except OSError:
        pass
    devices = {}
    for device_path in (Path("/dev/kfd"), *sorted(Path("/dev/dri").glob("renderD*"))):
        devices[str(device_path)] = {
            "exists": device_path.exists(),
            "readable": os.access(device_path, os.R_OK),
            "writable": os.access(device_path, os.W_OK),
        }
    return {"euid": euid, "username": username, "egid": os.getegid(),
            "groups": groups, "CapEff": cap_eff, "device_access": devices}


def make_schedule(path: Path, seed: int, slots: int, slot_seconds: float) -> list[str]:
    if slots % 2:
        raise ValueError("slots must be even to balance active and idle labels")
    labels = ["active"] * (slots // 2) + ["idle"] * (slots // 2)
    random.Random(seed).shuffle(labels)
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(("slot", "label", "seconds"))
        for index, label in enumerate(labels):
            writer.writerow((index, label, f"{slot_seconds:.6f}"))
    return labels


def wait_ready(path: Path, process: subprocess.Popen, timeout_s: float,
               label: str) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if path.is_file():
            return
        if process.poll() is not None:
            raise RuntimeError(f"{label} exited {process.returncode} before ready; inspect its log")
        time.sleep(0.05)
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


def archive(out_dir: Path) -> Path:
    archive_path = out_dir.with_suffix(".tar.gz")
    with tarfile.open(archive_path, "w:gz") as stream:
        stream.add(out_dir, arcname=out_dir.name)
    return archive_path


def build(root: Path, hipcc: Path, out_dir: Path) -> tuple[Path, Path]:
    build_dir = root / "build"
    build_dir.mkdir(exist_ok=True)
    monitor = build_dir / "tcc_device_counter_probe"
    victim = build_dir / "tcc_counter_victim"
    commands = [
        [str(hipcc), "-O2", "-std=c++17",
         str(root / "src" / "tcc_device_counter_probe.cpp"),
         "-lrocprofiler-sdk", "-lhsa-runtime64", "-o", str(monitor)],
        [str(hipcc), "-O2", "-std=c++17",
         str(root / "src" / "tcc_counter_victim.cpp"),
         "-o", str(victim)],
    ]
    with (out_dir / "build.log").open("w", encoding="utf-8") as log:
        for command in commands:
            log.write("$ " + " ".join(command) + "\n")
            log.flush()
            result = subprocess.run(command, cwd=root, stdout=log,
                                    stderr=subprocess.STDOUT, text=True)
            if result.returncode != 0:
                raise RuntimeError(f"build failed with exit={result.returncode}; see {out_dir / 'build.log'}")
    return monitor, victim


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Check whether an ordinary-user device counter sampler sees a separate victim process")
    parser.add_argument("--device", type=int, default=0)
    parser.add_argument("--runs", type=int, default=8,
                        help="independent repetitions per condition; default 8")
    parser.add_argument("--slots", type=int, default=32,
                        help="balanced active/idle slots per run; default 32")
    parser.add_argument("--slot-ms", type=int, default=500)
    parser.add_argument("--period-ms", type=int, default=None)
    parser.add_argument("--period-us", type=int, default=None,
                        help="counter polling sleep in microseconds; overrides --period-ms")
    parser.add_argument("--dispatches-per-active-slot", type=int, default=0,
                        help="fixed active-slot kernel count; 0 runs for the full slot")
    parser.add_argument("--gpu-event-sample-stride", type=int, default=0,
                        help="time every Nth active kernel with HIP events; 0 disables device timing")
    parser.add_argument("--working-sets", default="1,16,64",
                        help="comma-separated working-set sizes in MiB (allowed: 1,16,64)")
    parser.add_argument("--counters", default="TCC_READ,TCC_REQ,TCC_BUSY",
                        help="comma-separated TCC counters for the device sampler")
    parser.add_argument("--fast-sample", action="store_true",
                        help="aggregate a single counter's records and skip dimension queries")
    parser.add_argument("--seed", type=int, default=20261211)
    parser.add_argument("--out", default="results/tcc_counter_visibility_01")
    parser.add_argument("--train-summary", default=None,
                        help="prior campaign counter_visibility_run_summary.csv for a frozen cross-campaign threshold")
    parser.add_argument("--plan-only", action="store_true")
    parser.add_argument("--build-only", action="store_true")
    args = parser.parse_args()
    if args.device < 0 or args.runs < 2 or args.slots < 8 or args.slots % 2:
        parser.error("--device must be nonnegative, --runs >= 2, and --slots even and >= 8")
    if args.slot_ms < 2:
        parser.error("--slot-ms must be >= 2")
    if args.period_us is not None and args.period_us < 0:
        parser.error("--period-us must be nonnegative")
    if args.period_us is not None and args.period_ms is not None:
        parser.error("choose either --period-ms or --period-us")
    if args.period_us is None and args.period_ms is not None and args.period_ms < 1:
        parser.error("--period-ms must be >= 1")
    period_us = (args.period_us if args.period_us is not None else
                 (args.period_ms if args.period_ms is not None else 100) * 1000)
    period_args = ("--period-us", str(period_us))
    if args.dispatches_per_active_slot < 0 or args.gpu_event_sample_stride < 0:
        parser.error("dispatch count and GPU event sample stride must be nonnegative")
    counters = sorted(set(name.strip() for name in args.counters.split(",") if name.strip()))
    if not counters or any(not name.startswith("TCC_") for name in counters):
        parser.error("--counters must be a comma-separated list of TCC_* names")
    try:
        working_sets = sorted(set(int(value.strip()) for value in args.working_sets.split(",")
                                  if value.strip()))
    except ValueError:
        parser.error("--working-sets must be a comma-separated list from 1,16,64")
    if not working_sets or any(value not in (1, 16, 64) for value in working_sets):
        parser.error("--working-sets accepts only 1, 16, and/or 64")

    root = Path(__file__).resolve().parents[1]
    out_dir = Path(args.out).resolve()
    if out_dir == root or root not in out_dir.parents:
        parser.error("--out must be a child directory of the repository")
    seconds = args.slots * args.slot_ms / 1000.0
    conditions = [(mode, mib, repetition)
                  for mib in working_sets
                  for mode in ("read_t", "read_s", "sham")
                  for repetition in range(1, args.runs + 1)]
    total_runs = len(conditions)
    run_order = conditions
    random.Random(args.seed ^ 0x544343).shuffle(run_order)
    plan = {
        "experiment": out_dir.name,
        "device": args.device,
        "runs_per_condition_and_working_set": args.runs,
        "conditions": ["read_t", "read_s", "sham"],
        "working_set_mib": working_sets,
        "condition_run_order": [f"{mode}_{mib}m_r{repetition}"
                                for mode, mib, repetition in run_order],
        "slots_per_run": args.slots,
        "balanced_active_idle_slots": args.slots,
        "slot_ms": args.slot_ms,
        "dispatches_per_active_slot": args.dispatches_per_active_slot or None,
        "gpu_event_sample_stride": args.gpu_event_sample_stride or None,
        "counter_period_ms": period_us / 1000.0,
        "counter_period_us": period_us,
        "fast_sample_mode": args.fast_sample,
        "counters": counters,
        "measurement_seconds_per_run": seconds,
        "minimum_scheduled_measurement_seconds": seconds * total_runs,
        "method": "ROCprofiler-SDK device counting service called from a normal user process; sampler launches no GPU kernels",
        "gpu_event_timing": (f"HIP events around every {args.gpu_event_sample_stride}th active kernel"
                             if args.gpu_event_sample_stride else None),
        "victim": "separate HIP process; independent allocation; read_t repeatedly reuses each address; read_s scans the working set before reusing addresses",
        "sham": "separate HIP process with matching schedule labels but no kernels during slots",
        "git_commit": git_commit(root),
        "frozen_threshold_training_summary": args.train_summary,
    }
    if args.plan_only:
        print(json.dumps(plan, indent=2))
        print("commands:")
        print("  python3 scripts/run_tcc_counter_visibility.py --device 0 --runs 16 --working-sets 64 --slots 32 --slot-ms 1000 --period-ms 20 --dispatches-per-active-slot 3500 --gpu-event-sample-stride 128 --counters TCC_READ,TCC_REQ,TCC_BUSY --seed 20261218 --out results/tcc_busy_gpu_time_06")
        print("  python3 scripts/analyze_tcc_counter_visibility.py results/tcc_busy_gpu_time_06")
        return 0
    if os.name != "posix":
        print("campaign execution requires Linux; use --plan-only on this host", file=sys.stderr)
        return 2
    if out_dir.exists():
        print(f"output already exists; choose a new directory: {out_dir}", file=sys.stderr)
        return 2
    if args.build_only:
        out_dir.mkdir(parents=True)
        try:
            build(root, Path(os.environ.get("HIPCC", "/opt/rocm/bin/hipcc")), out_dir)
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
    hipcc = Path(os.environ.get("HIPCC", "/opt/rocm/bin/hipcc"))
    try:
        monitor_bin, victim_bin = build(root, hipcc, out_dir)
    except Exception as exc:
        write_json(out_dir / "failed.json", {"status": "failed", "error": str(exc)})
        archive_path = archive(out_dir)
        print(f"BUILD_FAILED: {exc}\nArchive: {archive_path}", file=sys.stderr)
        return 1

    completed = []
    error = None
    for run_index, (mode, mib, repetition) in enumerate(run_order, start=1):
        run_id = f"{mode}_{mib}m_r{repetition}"
        run_dir = out_dir / run_id
        run_dir.mkdir()
        schedule_path = run_dir / "schedule.csv"
        labels = make_schedule(schedule_path,
                               args.seed + run_index * 10000 + repetition,
                               args.slots, args.slot_ms / 1000.0)
        start_path = run_dir / "start_at.txt"
        monitor_ready = run_dir / "monitor.ready"
        victim_ready = run_dir / "victim.ready"
        total_seconds = seconds + 1.0
        monitor_cmd = [
            str(monitor_bin), "--device", str(args.device),
            "--seconds", f"{total_seconds:.6f}",
            *period_args,
            "--counters", ",".join(counters),
            "--out", str(run_dir / "samples.csv"),
            "--ready-file", str(monitor_ready),
            "--start-file", str(start_path),
        ]
        if args.fast_sample:
            monitor_cmd.append("--fast-sample")
        victim_cmd = [
            str(victim_bin), str(args.device), mode, str(schedule_path),
            str(start_path), str(victim_ready), str(run_dir / "victim.csv"),
            str(mib * 1024 * 1024), str(args.dispatches_per_active_slot),
            str(args.gpu_event_sample_stride),
        ]
        (run_dir / "commands.json").write_text(
            json.dumps({"monitor": monitor_cmd, "victim": victim_cmd}, indent=2) + "\n",
            encoding="utf-8")
        monitor = victim = None
        try:
            with (run_dir / "monitor.log").open("w", encoding="utf-8") as monitor_log, \
                 (run_dir / "victim.log").open("w", encoding="utf-8") as victim_log:
                monitor_env = os.environ.copy()
                monitor_env["TCC_COUNTERS"] = ",".join(counters)
                monitor = subprocess.Popen(monitor_cmd, cwd=run_dir,
                                           stdout=monitor_log, stderr=subprocess.STDOUT,
                                           env=monitor_env)
                wait_ready(monitor_ready, monitor, 120, "device counter sampler")
                victim = subprocess.Popen(victim_cmd, cwd=run_dir,
                                          stdout=victim_log, stderr=subprocess.STDOUT)
                wait_ready(victim_ready, victim, 120, "victim")
                start_epoch = time.time() + 3.0
                start_path.write_text(f"{start_epoch:.9f}\n", encoding="utf-8")
                timeout = total_seconds + 120
                try:
                    monitor_code = monitor.wait(timeout=timeout)
                    victim_code = victim.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    raise RuntimeError(f"{run_id} exceeded {timeout:.1f}s timeout")
                if monitor_code != 0 or victim_code != 0:
                    raise RuntimeError(
                        f"{run_id} failed: sampler_exit={monitor_code}, victim_exit={victim_code}")
            with (run_dir / "victim.csv").open(newline="", encoding="utf-8") as stream:
                victim_rows = list(csv.DictReader(stream))
            active_rows = [row for row in victim_rows if row["label"] == "active"]
            active_dispatches = [int(row["kernel_dispatches"]) for row in active_rows]
            if (args.dispatches_per_active_slot > 0 and mode != "sham" and
                    any(count != args.dispatches_per_active_slot
                        for count in active_dispatches)):
                raise RuntimeError(
                    f"{run_id} did not meet fixed dispatch count "
                    f"{args.dispatches_per_active_slot} in every active slot")
            if args.gpu_event_sample_stride > 0:
                for row in active_rows:
                    expected_samples = (
                        int(row["kernel_dispatches"]) // args.gpu_event_sample_stride
                        if mode != "sham" else 0)
                    if int(row["gpu_event_sample_count"]) != expected_samples:
                        raise RuntimeError(
                            f"{run_id} GPU event sample count mismatch in slot {row['slot']}: "
                            f"{row['gpu_event_sample_count']} != {expected_samples}")
                    if expected_samples and float(row["gpu_event_elapsed_us"]) <= 0:
                        raise RuntimeError(
                            f"{run_id} has nonpositive GPU event duration in slot {row['slot']}")
            run_result = {
                "run_id": run_id, "condition": mode, "working_set_mib": mib, "status": "complete",
                "start_epoch": start_epoch, "scheduled_seconds": seconds,
                "active_labels": labels.count("active"),
                "idle_labels": labels.count("idle"),
                "dispatches_per_active_slot": args.dispatches_per_active_slot or None,
                "gpu_event_sample_stride": args.gpu_event_sample_stride or None,
                "active_kernel_dispatches": active_dispatches,
                "monitor_rows": max(0, sum(1 for _ in (run_dir / "samples.csv").open(encoding="utf-8")) - 1)
                if (run_dir / "samples.csv").is_file() else 0,
                "git_commit": git_commit(root),
            }
            write_json(run_dir / "complete.json", run_result)
            completed.append(run_result)
            print(f"[{len(completed)}/{total_runs}] {run_id}: complete", flush=True)
        except Exception as exc:
            error = str(exc)
            terminate(victim)
            terminate(monitor)
            write_json(run_dir / "failed.json", {
                "run_id": run_id, "condition": mode, "working_set_mib": mib, "status": "failed",
                "error": error, "git_commit": git_commit(root),
            })
            print(f"{run_id} failed: {error}", file=sys.stderr, flush=True)
            break

    if error:
        write_json(out_dir / "failed.json", {
            "status": "partial", "error": error,
            "completed_runs": len(completed), "expected_runs": total_runs,
        })
        archive_path = archive(out_dir)
        print(f"Partial: {out_dir}\nArchive: {archive_path}", flush=True)
        return 1

    write_json(out_dir / "complete.json", {
        "status": "complete", "expected_runs": total_runs,
        "completed_runs": len(completed), "git_commit": git_commit(root),
    })
    analysis_log = out_dir / "analysis_runner.log"
    with analysis_log.open("w", encoding="utf-8") as log:
        analyze_cmd = [sys.executable, str(root / "scripts" / "analyze_tcc_counter_visibility.py"),
                       str(out_dir)]
        if args.train_summary:
            analyze_cmd.extend(["--train-summary", str(Path(args.train_summary).resolve())])
        result = subprocess.run(
            analyze_cmd,
            cwd=root, stdout=log, stderr=subprocess.STDOUT, text=True)
    if result.returncode != 0:
        print(f"WARNING: analysis failed with exit={result.returncode}; see {analysis_log}",
              file=sys.stderr, flush=True)
    temporal_log = out_dir / "temporal_analysis_runner.log"
    temporal_cmd = [sys.executable,
                    str(root / "scripts" / "analyze_tcc_temporal_resolution.py"),
                    str(out_dir)]
    with temporal_log.open("w", encoding="utf-8") as log:
        result = subprocess.run(temporal_cmd, cwd=root, stdout=log,
                                stderr=subprocess.STDOUT, text=True)
    if result.returncode != 0:
        print(f"WARNING: temporal analysis failed with exit={result.returncode}; "
              f"see {temporal_log}", file=sys.stderr, flush=True)
    archive_path = archive(out_dir)
    print(f"Complete: {out_dir}\nArchive: {archive_path}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
