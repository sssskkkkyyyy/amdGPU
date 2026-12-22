#!/usr/bin/env python3
"""Run a blinded, cross-process MI210 TCC access-pattern inference campaign."""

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

from run_tcc_counter_visibility import (
    archive,
    build,
    git_commit,
    process_access_metadata,
    terminate,
    wait_ready,
    write_json,
)


def make_schedule(path: Path, seed: int, slots: int, slot_seconds: float) -> list[str]:
    if slots < 8 or slots % 2:
        raise ValueError("slots must be even and at least 8")
    labels = ["bit0"] * (slots // 2) + ["bit1"] * (slots // 2)
    random.Random(seed).shuffle(labels)
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(("slot", "label", "seconds"))
        for index, label in enumerate(labels):
            writer.writerow((index, label, f"{slot_seconds:.6f}"))
    return labels


def make_conditions(runs_per_group: int) -> list[dict]:
    conditions: list[dict] = []
    for group, working_set_mib, mode in (
        ("target_train", 64, "pattern_mix"),
        ("target_test", 64, "pattern_mix"),
        ("negative_1m", 1, "pattern_mix"),
        ("sham", 64, "sham"),
    ):
        for repetition in range(1, runs_per_group + 1):
            conditions.append({
                "run_id": f"{group}_r{repetition:02d}",
                "group": group,
                "working_set_mib": working_set_mib,
                "mode": mode,
                "repetition": repetition,
            })
    return conditions


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", type=int, default=0)
    parser.add_argument("--runs-per-group", type=int, default=8,
                        help="independent complete runs per group; default 8")
    parser.add_argument("--slots", type=int, default=32,
                        help="balanced bit0/bit1 slots per run; default 32")
    parser.add_argument("--slot-ms", type=int, default=1000,
                        help="duration of each pattern slot; default 1000 ms")
    parser.add_argument("--period-us", type=int, default=1000,
                        help="device-counter polling sleep; default 1000 us")
    parser.add_argument("--dispatches-per-slot", type=int, default=3000,
                        help="fixed HIP dispatches in each labeled slot")
    parser.add_argument("--gpu-event-sample-stride", type=int, default=100,
                        help="record GPU event time every N dispatches; 0 disables")
    parser.add_argument("--counters", default="TCC_BUSY",
                        help="comma-separated device counters; compare TCC_BUSY,TCC_HIT,TCC_MISS")
    parser.add_argument("--seed", type=int, default=20261215)
    parser.add_argument("--out", default="results/tcc_blind_pattern_01")
    parser.add_argument("--build-only", action="store_true")
    parser.add_argument("--plan-only", action="store_true")
    args = parser.parse_args()

    if args.device < 0 or args.runs_per_group < 4:
        parser.error("--device must be nonnegative and --runs-per-group >= 4")
    if args.slots < 8 or args.slots % 2:
        parser.error("--slots must be even and >= 8")
    if args.slot_ms < 10 or args.period_us < 100:
        parser.error("--slot-ms must be >= 10 and --period-us >= 100")
    if args.dispatches_per_slot <= 0:
        parser.error("--dispatches-per-slot must be positive")
    if args.gpu_event_sample_stride < 0:
        parser.error("--gpu-event-sample-stride must be nonnegative")
    counter_names = list(dict.fromkeys(
        name.strip() for name in args.counters.split(",") if name.strip()))
    if not counter_names:
        parser.error("--counters must contain at least one counter name")

    root = Path(__file__).resolve().parents[1]
    out_dir = Path(args.out).resolve()
    if out_dir == root or root not in out_dir.parents:
        parser.error("--out must be a child directory of the repository")

    conditions = make_conditions(args.runs_per_group)
    order = list(conditions)
    random.Random(args.seed ^ 0xB11D).shuffle(order)
    slot_seconds = args.slot_ms / 1000.0
    run_seconds = args.slots * slot_seconds
    minimum_samples_per_slot = max(2, min(20, args.slot_ms // 3))
    plan = {
        "experiment": out_dir.name,
        "device": args.device,
        "sensor": "device-wide requested TCC counters, each summed over reported records",
        "observer": "separate process using ROCprofiler device counting; launches no GPU kernels and receives no schedule labels",
        "victim": "separate HIP process; bit0 selects read_t and bit1 selects read_s within each fixed-duration slot",
        "read_t": "four immediate rereads per address before advancing through the 64 MiB working set",
        "read_s": "four scans of the same working set before reusing each address",
        "controls": {
            "negative_1m": "same labeled modes and dispatch count at 1 MiB; victim kernel uses a common access path for both labels",
            "sham": "random balanced pseudo-label schedule, but no victim kernels are launched",
        },
        "run_groups": ["target_train", "target_test", "negative_1m", "sham"],
        "runs_per_group": args.runs_per_group,
        "independent_unit": "complete run; slots are repeated observations within a run",
        "slots_per_run": args.slots,
        "slot_ms": args.slot_ms,
        "analysis_minimum_samples_per_slot": minimum_samples_per_slot,
        "fixed_dispatches_per_labeled_slot": args.dispatches_per_slot,
        "gpu_event_sample_stride": args.gpu_event_sample_stride,
        "counter_period_us": args.period_us,
        "counters": counter_names,
        "run_order": [condition["run_id"] for condition in order],
        "scheduled_measurement_seconds": run_seconds * len(conditions),
        "classifier": "Each requested counter uses a frozen target_train threshold; the TCC_BUSY-specific analyzer runs only for TCC_BUSY, and multicounter analysis reports TCC_REQ separately without test-label threshold fitting",
        "git_commit": git_commit(root),
        "limitations": [
            "Same-account process-boundary feasibility only; this does not test cross-UID access.",
            "The runner controls victim start and slot timing; this is an aligned-window inference test, not an unsynchronized end-to-end attack.",
            "The 64 MiB target uses synthetic access patterns and does not recover a real application secret.",
            "TCC instance coordinates are not assumed to map to physical TCC channel IDs.",
        ],
    }

    if args.plan_only:
        print(json.dumps(plan, indent=2))
        print("Suggested command:")
        print("  python3 scripts/run_tcc_blind_pattern.py --device 0 --runs-per-group 8 --slots 32 --slot-ms 1000 --period-us 1000 --dispatches-per-slot 3000 --gpu-event-sample-stride 100 --counters TCC_BUSY,TCC_HIT,TCC_MISS --seed 20261215 --out results/tcc_blind_pattern_01")
        print("  python3 scripts/analyze_tcc_blind_pattern.py results/tcc_blind_pattern_01")
        print("  python3 scripts/analyze_tcc_pattern_runtime.py results/tcc_blind_pattern_01")
        return 0
    if os.name != "posix":
        print("campaign execution requires Linux; use --plan-only on this host", file=sys.stderr)
        return 2
    if out_dir.exists():
        print(f"output already exists; choose a new directory: {out_dir}", file=sys.stderr)
        return 2

    out_dir.mkdir(parents=True)
    if args.build_only:
        try:
            build(root, Path(os.environ.get("HIPCC", "/opt/rocm/bin/hipcc")), out_dir)
        except Exception as exc:
            write_json(out_dir / "build_failed.json", {"error": str(exc)})
            print(f"BUILD_FAILED: {exc}", file=sys.stderr)
            return 1
        print(f"BUILD_COMPLETE: {out_dir / 'build.log'}")
        return 0

    write_json(out_dir / "plan.json", plan)
    write_json(out_dir / "environment.json", {
        "utc_epoch": time.time(),
        "hostname": socket.gethostname(),
        "platform": sys.platform,
        **process_access_metadata(),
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

    completed: list[dict] = []
    error: str | None = None
    for run_index, condition in enumerate(order, start=1):
        run_id = condition["run_id"]
        run_dir = out_dir / run_id
        run_dir.mkdir()
        labels = make_schedule(
            run_dir / "schedule.csv",
            args.seed + run_index * 100003 + condition["repetition"],
            args.slots,
            slot_seconds,
        )
        start_path = run_dir / "start_at.txt"
        monitor_ready = run_dir / "monitor.ready"
        victim_ready = run_dir / "victim.ready"
        monitor_seconds = run_seconds + 4.0
        monitor_cmd = [
            str(monitor_bin), "--device", str(args.device),
            "--seconds", f"{monitor_seconds:.6f}",
            "--period-us", str(args.period_us),
            "--counters", ",".join(counter_names),
            "--out", str(run_dir / "samples.csv"),
            "--ready-file", str(monitor_ready),
            "--start-file", str(start_path),
            "--fast-sample",
        ]
        victim_cmd = [
            str(victim_bin), str(args.device), condition["mode"],
            str(run_dir / "schedule.csv"), str(start_path),
            str(victim_ready), str(run_dir / "victim.csv"),
            str(condition["working_set_mib"] * 1024 * 1024),
            str(args.dispatches_per_slot if condition["mode"] == "pattern_mix" else 0),
            str(args.gpu_event_sample_stride),
        ]
        write_json(run_dir / "commands.json", {
            "monitor": monitor_cmd,
            "victim": victim_cmd,
            "note": "The monitor receives no schedule path or class labels.",
        })

        monitor = victim = None
        try:
            with (run_dir / "monitor.log").open("w", encoding="utf-8") as monitor_log, \
                 (run_dir / "victim.log").open("w", encoding="utf-8") as victim_log:
                monitor_env = os.environ.copy()
                monitor_env["TCC_COUNTERS"] = ",".join(counter_names)
                monitor = subprocess.Popen(
                    monitor_cmd, cwd=run_dir, stdout=monitor_log,
                    stderr=subprocess.STDOUT, env=monitor_env)
                wait_ready(monitor_ready, monitor, 120, "device counter sampler")
                victim = subprocess.Popen(
                    victim_cmd, cwd=run_dir, stdout=victim_log,
                    stderr=subprocess.STDOUT)
                wait_ready(victim_ready, victim, 120, "victim")
                start_epoch = time.time() + 3.0
                start_path.write_text(f"{start_epoch:.9f}\n", encoding="utf-8")
                timeout = monitor_seconds + 120.0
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
            if len(victim_rows) != args.slots:
                raise RuntimeError(f"{run_id} produced {len(victim_rows)}/{args.slots} victim slots")
            if condition["mode"] == "pattern_mix":
                if any(int(row["kernel_dispatches"]) != args.dispatches_per_slot
                       for row in victim_rows):
                    raise RuntimeError(f"{run_id} did not meet the fixed dispatch count")
                expected_patterns = {"bit0": "read_t", "bit1": "read_s"}
                if any(row["access_pattern"] != expected_patterns[row["label"]]
                       for row in victim_rows):
                    raise RuntimeError(f"{run_id} victim pattern labels do not match the schedule")
            elif any(int(row["kernel_dispatches"]) != 0 for row in victim_rows):
                raise RuntimeError(f"{run_id} sham unexpectedly launched victim kernels")

            result = {
                **condition,
                "status": "complete",
                "start_epoch": start_epoch,
                "scheduled_seconds": run_seconds,
                "slot_ms": args.slot_ms,
                "slots": args.slots,
                "label_counts": {label: labels.count(label) for label in ("bit0", "bit1")},
                "dispatches_per_labeled_slot": args.dispatches_per_slot,
                "monitor_rows": max(0, sum(1 for _ in (run_dir / "samples.csv").open(encoding="utf-8")) - 1),
                "git_commit": git_commit(root),
            }
            write_json(run_dir / "complete.json", result)
            completed.append(result)
            print(f"[{len(completed)}/{len(order)}] {run_id}: complete", flush=True)
        except Exception as exc:
            error = str(exc)
            terminate(victim)
            terminate(monitor)
            write_json(run_dir / "failed.json", {
                **condition, "status": "failed", "error": error,
                "git_commit": git_commit(root),
            })
            print(f"{run_id} failed: {error}", file=sys.stderr, flush=True)
            break

    if error:
        write_json(out_dir / "failed.json", {
            "status": "partial", "error": error,
            "completed_runs": len(completed), "expected_runs": len(order),
        })
        archive_path = archive(out_dir)
        print(f"Partial: {out_dir}\nArchive: {archive_path}", flush=True)
        return 1

    write_json(out_dir / "complete.json", {
        "status": "complete", "expected_runs": len(order),
        "completed_runs": len(completed), "git_commit": git_commit(root),
    })
    analyze_log = out_dir / "analysis_runner.log"
    runtime_log = out_dir / "runtime_analysis_runner.log"
    if "TCC_BUSY" in counter_names:
        with analyze_log.open("w", encoding="utf-8") as log:
            result = subprocess.run(
                [sys.executable, str(root / "scripts" / "analyze_tcc_blind_pattern.py"),
                 str(out_dir), "--minimum-samples-per-slot",
                 str(minimum_samples_per_slot)],
                cwd=root, stdout=log, stderr=subprocess.STDOUT, text=True)
        if result.returncode != 0:
            print(f"WARNING: analysis failed with exit={result.returncode}; see {analyze_log}",
                  file=sys.stderr, flush=True)
        with runtime_log.open("w", encoding="utf-8") as log:
            runtime_result = subprocess.run(
                [sys.executable, str(root / "scripts" / "analyze_tcc_pattern_runtime.py"),
                 str(out_dir)],
                cwd=root, stdout=log, stderr=subprocess.STDOUT, text=True)
        if runtime_result.returncode != 0:
            print(f"WARNING: runtime normalization analysis failed with exit="
                  f"{runtime_result.returncode}; see {runtime_log}",
                  file=sys.stderr, flush=True)
    else:
        analyze_log.write_text("Skipped: TCC_BUSY was not requested.\n", encoding="utf-8")
        runtime_log.write_text("Skipped: TCC_BUSY was not requested.\n", encoding="utf-8")
    multicounter_log = out_dir / "multicounter_analysis_runner.log"
    with multicounter_log.open("w", encoding="utf-8") as log:
        multicounter_result = subprocess.run(
            [sys.executable, str(root / "scripts" / "analyze_tcc_multicounter.py"),
             str(out_dir), "--minimum-samples-per-slot",
             str(minimum_samples_per_slot)],
            cwd=root, stdout=log, stderr=subprocess.STDOUT, text=True)
    if multicounter_result.returncode != 0:
        print(f"WARNING: multicounter analysis failed with exit="
              f"{multicounter_result.returncode}; see {multicounter_log}",
              file=sys.stderr, flush=True)
    archive_path = archive(out_dir)
    print(f"Complete: {out_dir}\nArchive: {archive_path}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
