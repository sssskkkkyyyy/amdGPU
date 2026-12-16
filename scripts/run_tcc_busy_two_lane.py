#!/usr/bin/env python3
"""Blind two-lane TCC_BUSY feasibility test on one MI210 GPU."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import random
import socket
import subprocess
import sys
import tarfile
import time
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
TARGET_VECTOR_SLOTS = {"lane0": 26, "lane1": 17}
GROUPS = ("target_train", "target_test", "sham")
SYMBOLS = ("00", "01", "10", "11")
PROFILER_PERMISSION_WARNING = "could not be locked for profiling due to lack of permissions"


def write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n",
                    encoding="utf-8")


def git_commit() -> str | None:
    try:
        result = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "HEAD"],
                                check=True, capture_output=True, text=True)
        return result.stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def archive(out_dir: Path) -> Path:
    archive_path = out_dir.with_suffix(".tar.gz")
    temporary = Path(str(archive_path) + ".tmp")
    with tarfile.open(temporary, "w:gz") as stream:
        stream.add(out_dir, arcname=out_dir.name)
    temporary.replace(archive_path)
    return archive_path


def wait_ready(path: Path, process: subprocess.Popen, timeout_s: float,
               description: str) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if path.is_file():
            return
        if process.poll() is not None:
            raise RuntimeError(f"{description} exited {process.returncode} before ready")
        time.sleep(0.05)
    raise RuntimeError(f"timed out waiting for {description}: {path}")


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
    victim = build_dir / "tcc_busy_two_lane_victim"
    commands = [
        [str(hipcc), "-O2", "-std=c++17",
         str(ROOT / "src" / "tcc_device_counter_probe.cpp"),
         "-lrocprofiler-sdk", "-o", str(monitor)],
        [str(hipcc), "-O2", "-std=c++17",
         str(ROOT / "src" / "tcc_busy_two_lane_victim.cpp"), "-o", str(victim)],
    ]
    with (out_dir / "build.log").open("w", encoding="utf-8") as log:
        for command in commands:
            log.write("$ " + " ".join(command) + "\n")
            log.flush()
            result = subprocess.run(command, cwd=ROOT, stdout=log,
                                    stderr=subprocess.STDOUT, text=True)
            if result.returncode:
                raise RuntimeError(f"hipcc exited {result.returncode}; inspect {out_dir / 'build.log'}")
    write_json(out_dir / "build_complete.json", {
        "monitor_sha256": sha256(monitor), "victim_sha256": sha256(victim),
        "git_commit": git_commit(),
    })
    return monitor, victim


def make_schedule(path: Path, seed: int, slots: int,
                  slot_seconds: float) -> list[str]:
    labels = [symbol for symbol in SYMBOLS for _ in range(slots // len(SYMBOLS))]
    random.Random(seed).shuffle(labels)
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(("slot", "symbol", "seconds"))
        for index, symbol in enumerate(labels):
            writer.writerow((index, symbol, f"{slot_seconds:.6f}"))
    return labels


def check_sample_vectors(path: Path) -> tuple[int, int]:
    by_sample: dict[int, set[int]] = {}
    with path.open(newline="", encoding="utf-8") as stream:
        for row in csv.DictReader(stream):
            if row["counter"] != "TCC_BUSY":
                continue
            sample = int(row["sample"])
            dimension = row["dimensions"]
            prefix = "VECTOR_SLOT="
            if not dimension.startswith(prefix):
                raise RuntimeError(
                    f"sample {sample} lacks sampler VECTOR_SLOT coordinate: {dimension}")
            try:
                position = int(dimension[len(prefix):].split(";", 1)[0])
            except ValueError as exc:
                raise RuntimeError(
                    f"sample {sample} has invalid vector slot: {dimension}") from exc
            by_sample.setdefault(sample, set()).add(position)
    expected = set(range(32))
    invalid = [sample for sample, indices in by_sample.items()
               if indices != expected]
    if not by_sample:
        raise RuntimeError("sampler returned no TCC_BUSY samples")
    if invalid:
        first = invalid[0]
        raise RuntimeError(
            f"sample {first} has VECTOR_SLOT values "
            f"{sorted(by_sample[first])}; expected 0..31")
    return len(by_sample), len(invalid)


def run_one(run_dir: Path, monitor_bin: Path, victim_bin: Path,
            device: int, group: str, labels: list[str], seconds: float,
            period_us: int, ops_per_lane: int,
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
    write_json(run_dir / "commands.json", {
        "monitor": monitor_cmd, "victim": victim_cmd,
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
            wait_ready(monitor_ready, monitor, 120, "device counter sampler")
            monitor_text = (run_dir / "monitor.log").read_text(
                encoding="utf-8", errors="replace")
            if PROFILER_PERMISSION_WARNING in monitor_text:
                raise RuntimeError(
                    "ROCm profiler cannot lock the PMC because SYS_PERFMON is "
                    "unavailable; refusing to run the victim. Ask the server "
                    "administrator to enable accurate GPU performance-counter profiling.")
            victim = subprocess.Popen(victim_cmd, cwd=run_dir,
                                      stdout=victim_log,
                                      stderr=subprocess.STDOUT)
            wait_ready(victim_ready, victim, 120, "victim process")
            start_epoch = time.time() + 3.0
            start_path.write_text(f"{start_epoch:.9f}\n", encoding="utf-8")
            timeout = monitor_seconds + 120.0
            monitor_code = monitor.wait(timeout=timeout)
            victim_code = victim.wait(timeout=timeout)
            if monitor_code or victim_code:
                raise RuntimeError(
                    f"sampler_exit={monitor_code}, victim_exit={victim_code}")
        sample_count, _ = check_sample_vectors(run_dir / "samples.csv")
        with (run_dir / "victim.csv").open(newline="", encoding="utf-8") as stream:
            victim_rows = list(csv.DictReader(stream))
        if len(victim_rows) != len(labels):
            raise RuntimeError(f"victim logged {len(victim_rows)}/{len(labels)} slots")
        if [row["symbol"] for row in victim_rows] != labels:
            raise RuntimeError("victim symbol log differs from its blinded schedule")
        for row in victim_rows:
            lane0_bit = int(row["lane0_bit"])
            lane1_bit = int(row["lane1_bit"])
            expected_dispatches = dispatches_per_slot if group != "sham" else 0
            expected_lane0_ops = (lane0_bit * ops_per_lane * dispatches_per_slot
                                  if group != "sham" else 0)
            expected_lane1_ops = (lane1_bit * ops_per_lane * dispatches_per_slot
                                  if group != "sham" else 0)
            if (int(row["dispatches"]) != expected_dispatches or
                    int(row["lane0_atomic_ops"]) != expected_lane0_ops or
                    int(row["lane1_atomic_ops"]) != expected_lane1_ops):
                raise RuntimeError(
                    f"workload dose mismatch in slot {row['slot']}: "
                    f"dispatches={row['dispatches']}/{expected_dispatches}, "
                    f"lane0_ops={row['lane0_atomic_ops']}/{expected_lane0_ops}, "
                    f"lane1_ops={row['lane1_atomic_ops']}/{expected_lane1_ops}")
        slot_seconds = seconds / len(labels)
        max_abs_begin_drift_us = max(
            (abs(int(row["begin_epoch_ns"]) -
                 int((start_epoch + index * slot_seconds) * 1e9)) / 1000.0
             for index, row in enumerate(victim_rows)), default=0.0)
        max_slot_lateness_us = max(float(row["slot_lateness_us"])
                                   for row in victim_rows)
        if (max_abs_begin_drift_us > max_slot_jitter_us or
                max_slot_lateness_us > max_slot_jitter_us):
            raise RuntimeError(
                f"slot timing invalid: max_begin_drift={max_abs_begin_drift_us:.3f} us, "
                f"max_lateness={max_slot_lateness_us:.3f} us, "
                f"limit={max_slot_jitter_us:.3f} us")
        run_result = {
            "run_id": run_dir.name, "group": group, "status": "complete",
            "start_epoch": start_epoch, "scheduled_seconds": seconds,
            "slots": len(labels),
            "symbol_counts": {symbol: labels.count(symbol) for symbol in SYMBOLS},
            "sample_count": sample_count,
            "vector_slots_per_sample": 32,
            "dispatches_per_target_slot": dispatches_per_slot,
            "ops_per_active_lane_per_target_slot": ops_per_lane * dispatches_per_slot,
            "victim_dispatches": sum(int(row["dispatches"]) for row in victim_rows),
            "victim_lane0_atomic_ops": sum(int(row["lane0_atomic_ops"])
                                             for row in victim_rows),
            "victim_lane1_atomic_ops": sum(int(row["lane1_atomic_ops"])
                                             for row in victim_rows),
            "max_slot_lateness_us": max(float(row["slot_lateness_us"])
                                         for row in victim_rows),
            "max_abs_slot_begin_drift_us": max_abs_begin_drift_us,
            "git_commit": git_commit(),
        }
        write_json(run_dir / "complete.json", run_result)
        return run_result
    finally:
        terminate(victim)
        terminate(monitor)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", type=int, default=0)
    parser.add_argument("--runs-per-group", type=int, default=8,
                        help="independent complete runs per group; default 8")
    parser.add_argument("--slots", type=int, default=64,
                        help="balanced four-symbol slots per run; default 64")
    parser.add_argument("--slot-ms", type=int, default=100,
                        help="symbol duration; default 100 ms")
    parser.add_argument("--period-us", type=int, default=1000,
                        help="counter polling sleep; default 1000 us")
    parser.add_argument("--ops-per-lane-dispatch", type=int, default=(1 << 17),
                        help="atomic operations per active address per kernel; default 131072")
    parser.add_argument("--dispatches-per-slot", type=int, default=400,
                        help="fixed target kernel dispatches per slot; default 400")
    parser.add_argument("--max-slot-jitter-us", type=float, default=5000.0,
                        help="maximum absolute slot-start drift or end lateness per run")
    parser.add_argument("--seed", type=int, default=20261220)
    parser.add_argument("--out", default="results/tcc_busy_two_lane_02")
    parser.add_argument("--build-only", action="store_true")
    parser.add_argument("--plan-only", action="store_true")
    args = parser.parse_args()

    if args.device < 0 or args.runs_per_group < 4:
        parser.error("--device must be nonnegative and --runs-per-group >= 4")
    if args.slots < 32 or args.slots % 4:
        parser.error("--slots must be >= 32 and divisible by four")
    if args.slot_ms < 10 or args.period_us < 100:
        parser.error("--slot-ms must be >= 10 and --period-us >= 100")
    if not (1 <= args.ops_per_lane_dispatch <= (1 << 17)):
        parser.error("--ops-per-lane-dispatch must be in 1..131072")
    if not (1 <= args.dispatches_per_slot <= 10000):
        parser.error("--dispatches-per-slot must be in 1..10000")
    if not (0 < args.max_slot_jitter_us <= 5000):
        parser.error("--max-slot-jitter-us must be in (0, 5000]")

    out_dir = Path(args.out).resolve()
    if out_dir == ROOT or ROOT not in out_dir.parents:
        parser.error("--out must be a child directory of the repository")
    run_seconds = args.slots * args.slot_ms / 1000.0
    run_order = [(group, repetition)
                 for group in GROUPS
                 for repetition in range(1, args.runs_per_group + 1)]
    random.Random(args.seed ^ 0x2A11).shuffle(run_order)
    source_paths = (ROOT / "src" / "tcc_device_counter_probe.cpp",
                    ROOT / "src" / "tcc_busy_two_lane_victim.cpp",
                    Path(__file__).resolve(),
                    ROOT / "scripts" / "analyze_tcc_busy_two_lane.py")
    plan = {
        "experiment": out_dir.name,
        "device": args.device,
        "sensor": "TCC_BUSY samples keyed by their returned vector slots from a separate ordinary-user process; DIMENSION_INSTANCE is recorded only as a diagnostic",
        "victim": "separate same-UID HIP process issuing a fixed number of the same masked-kernel dispatches per target slot; each active address receives the same fixed atomic operation count",
        "selected_vector_slots": TARGET_VECTOR_SLOTS,
        "mapping_caveat": "vector slots are empirical positions in the sampler return array, not established DIMENSION_INSTANCE or physical TCC identifiers",
        "symbol_encoding": {"lane0": "offset 0", "lane1": "offset 256", "symbols": list(SYMBOLS)},
        "per_active_lane_atomic_ops_per_dispatch": args.ops_per_lane_dispatch,
        "target_dispatches_per_slot": args.dispatches_per_slot,
        "per_active_lane_atomic_ops_per_slot": args.ops_per_lane_dispatch * args.dispatches_per_slot,
        "kernel_control": "the same atomic_masked kernel, launch geometry, and dispatch count are used for all target symbols including 00; an inactive address performs no atomic operation",
        "groups": list(GROUPS),
        "runs_per_group": args.runs_per_group,
        "slots_per_run": args.slots,
        "slot_ms": args.slot_ms,
        "counter_period_us": args.period_us,
        "max_slot_jitter_us": args.max_slot_jitter_us,
        "max_slot_lateness_us": args.max_slot_jitter_us,
        "balanced_symbols_per_run": args.slots // len(SYMBOLS),
        "independent_unit": "whole run; slots and sensor samples are repeated observations nested within a run",
        "training": "lane-specific thresholds fit only on target_train complete runs",
        "controls": {"target_test": "held-out same-UID cross-process victim runs",
                     "sham": "balanced randomized symbols but no GPU atomic traffic"},
        "run_order": [f"{group}_r{repetition:02d}" for group, repetition in run_order],
        "scheduled_measurement_seconds": run_seconds * len(run_order),
        "sampler_blinding": "sampler command receives no schedule path and no labels",
        "git_commit": git_commit(),
        "limitations": [
            "The experiment tests two empirical sampler coordinates, not 32 verified physical TCC channels.",
            "The victim and observer run as the same Unix user; cross-UID permissions are not tested.",
            "The harness provides synchronized slot boundaries; this is not an unsynchronized attack.",
            "The payload is synthetic and does not recover an application secret.",
            "The raw rate assumes two uncoded bits per slot; errors and synchronization overhead reduce usable throughput.",
        ],
        "source_sha256": {str(path.relative_to(ROOT)): sha256(path)
                           for path in source_paths},
    }
    if args.plan_only:
        print(json.dumps(plan, indent=2))
        print("\nSuggested server command:")
        print("  python3 scripts/run_tcc_busy_two_lane.py --device 0 --runs-per-group 8 --slots 64 --slot-ms 100 --period-us 1000 --ops-per-lane-dispatch 131072 --dispatches-per-slot 400 --max-slot-jitter-us 5000 --seed 20261221 --out results/tcc_busy_two_lane_02")
        return 0
    if os.name != "posix":
        print("campaign execution requires the Linux ROCm server", file=sys.stderr)
        return 2
    if out_dir.exists():
        print(f"output already exists; choose a new directory: {out_dir}", file=sys.stderr)
        return 2

    out_dir.mkdir(parents=True)
    write_json(out_dir / "plan.json", plan)
    if args.build_only:
        try:
            build(out_dir)
        except Exception as exc:
            write_json(out_dir / "failed.json", {"status": "build_failed", "error": str(exc)})
            print(f"BUILD_FAILED: {exc}", file=sys.stderr)
            return 1
        print(f"BUILD_COMPLETE: {out_dir / 'build.log'}")
        return 0
    write_json(out_dir / "environment.json", {
        "utc_epoch": time.time(), "hostname": socket.gethostname(),
        "platform": sys.platform,
        "euid": os.geteuid(), "egid": os.getegid(),
        "groups": os.getgroups(),
        "HIP_VISIBLE_DEVICES": os.environ.get("HIP_VISIBLE_DEVICES"),
        "ROCR_VISIBLE_DEVICES": os.environ.get("ROCR_VISIBLE_DEVICES"),
        "git_commit": git_commit(),
    })

    try:
        monitor_bin, victim_bin = build(out_dir)
    except Exception as exc:
        write_json(out_dir / "failed.json", {"status": "build_failed", "error": str(exc)})
        archive_path = archive(out_dir)
        print(f"BUILD_FAILED: {exc}\nArchive: {archive_path}", file=sys.stderr)
        return 1

    completed: list[dict] = []
    try:
        for index, (group, repetition) in enumerate(run_order, start=1):
            run_id = f"{group}_r{repetition:02d}"
            run_dir = out_dir / run_id
            run_dir.mkdir()
            labels = make_schedule(
                run_dir / "schedule.csv",
                args.seed + index * 100003 + repetition,
                args.slots, args.slot_ms / 1000.0)
            print(f"[{index}/{len(run_order)}] {run_id}: 4 symbols, {args.slots} x {args.slot_ms} ms",
                  flush=True)
            try:
                result = run_one(run_dir, monitor_bin, victim_bin, args.device,
                                 group, labels, run_seconds, args.period_us,
                                 args.ops_per_lane_dispatch,
                                 args.dispatches_per_slot,
                                 args.max_slot_jitter_us)
            except Exception as exc:
                write_json(run_dir / "failed.json", {
                    "run_id": run_id, "group": group, "status": "failed",
                    "error": str(exc), "git_commit": git_commit(),
                })
                raise
            completed.append(result)
    except Exception as exc:
        write_json(out_dir / "failed.json", {
            "status": "partial", "error": str(exc),
            "completed_runs": len(completed), "expected_runs": len(run_order),
        })
        archive_path = archive(out_dir)
        print(f"Partial: {out_dir}\nERROR: {exc}\nArchive: {archive_path}",
              file=sys.stderr, flush=True)
        return 1

    write_json(out_dir / "complete.json", {
        "status": "complete", "expected_runs": len(run_order),
        "completed_runs": len(completed), "git_commit": git_commit(),
    })
    analyzer = [sys.executable, str(ROOT / "scripts" / "analyze_tcc_busy_two_lane.py"),
                str(out_dir)]
    with (out_dir / "analysis_runner.log").open("w", encoding="utf-8") as log:
        result = subprocess.run(analyzer, cwd=ROOT, stdout=log,
                                stderr=subprocess.STDOUT, text=True)
    if result.returncode:
        archive_path = archive(out_dir)
        print(f"WARNING: analysis exited {result.returncode}; see {out_dir / 'analysis_runner.log'}\nArchive: {archive_path}",
              file=sys.stderr, flush=True)
        return 1
    archive_path = archive(out_dir)
    print(f"Complete: {out_dir}\nArchive: {archive_path}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
