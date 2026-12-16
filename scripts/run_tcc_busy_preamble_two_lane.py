#!/usr/bin/env python3
"""Run a two-lane TCC_BUSY pilot with a known calibration preamble."""

from __future__ import annotations

import argparse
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
SYMBOLS = ("00", "01", "10", "11")
GROUPS = ("target", "sham")


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def make_schedule(path: Path, seed: int, preamble_slots: int,
                  payload_slots: int, slot_seconds: float) -> list[str]:
    preamble_rng = random.Random(seed)
    payload_rng = random.SystemRandom()
    labels: list[str] = []
    phases: list[str] = []
    for phase, count in (("preamble", preamble_slots), ("payload", payload_slots)):
        block = [symbol for symbol in SYMBOLS
                 for _ in range(count // len(SYMBOLS))]
        (preamble_rng if phase == "preamble" else payload_rng).shuffle(block)
        labels.extend(block)
        phases.extend([phase] * count)
    with path.open("w", newline="", encoding="utf-8") as stream:
        import csv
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
    keys = ("experiment", "device", "runs_per_group", "groups", "seed",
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


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", type=int, default=0)
    parser.add_argument("--runs-per-group", type=int, default=8)
    parser.add_argument("--preamble-slots", type=int, default=64,
                        help="known, balanced four-symbol calibration preamble")
    parser.add_argument("--payload-slots", type=int, default=64,
                        help="balanced but decoder-unknown payload slots")
    parser.add_argument("--slot-ms", type=int, default=100)
    parser.add_argument("--period-us", type=int, default=1000)
    parser.add_argument("--ops-per-lane-dispatch", type=int, default=(1 << 17))
    parser.add_argument("--dispatches-per-slot", type=int, default=400)
    parser.add_argument("--max-slot-jitter-us", type=float, default=5000.0)
    parser.add_argument("--seed", type=int, default=20261224)
    parser.add_argument("--out", default="results/tcc_busy_preamble_two_lane_01")
    parser.add_argument("--plan-only", action="store_true")
    parser.add_argument("--build-only", action="store_true")
    parser.add_argument("--resume", action="store_true",
                        help="continue an existing partial campaign; completed runs are skipped")
    args = parser.parse_args()

    if args.device < 0 or args.runs_per_group < 4:
        parser.error("--device must be nonnegative and --runs-per-group >= 4")
    if (args.preamble_slots < 32 or args.payload_slots < 32 or
            args.preamble_slots % 4 or args.payload_slots % 4):
        parser.error("preamble and payload slots must each be >=32 and divisible by four")
    if args.slot_ms < 10 or args.period_us < 100:
        parser.error("--slot-ms must be >=10 and --period-us >=100")
    if not (1 <= args.ops_per_lane_dispatch <= (1 << 17)):
        parser.error("--ops-per-lane-dispatch must be in 1..131072")
    if not (1 <= args.dispatches_per_slot <= 10000):
        parser.error("--dispatches-per-slot must be in 1..10000")
    if not (0 < args.max_slot_jitter_us <= 5000):
        parser.error("--max-slot-jitter-us must be in (0, 5000]")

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
               ROOT / "src" / "tcc_busy_two_lane_victim.cpp",
               ROOT / "scripts" / "run_tcc_busy_two_lane.py",
               ROOT / "scripts" / "analyze_tcc_busy_two_lane.py",
               Path(__file__).resolve(),
               ROOT / "scripts" / "analyze_tcc_busy_preamble_two_lane.py"]
    plan = {
        "experiment": out_dir.name,
        "device": args.device,
        "sensor": "separate ordinary-user process sampling all 32 TCC_BUSY VECTOR_SLOT records",
        "victim": "separate same-UID HIP process; allocation remains alive across preamble and payload",
        "address_offsets_bytes": {"lane0": 0, "lane1": 256},
        "preamble": "balanced four-symbol sequence, public to the decoder; used to select positions and thresholds",
        "payload": "balanced four-symbol sequence; labels are not passed to the sampler or decoder",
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
        monitor_bin, victim_bin = pilot.build(out_dir)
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
            preamble_seeds[run_id],
            args.preamble_slots, args.payload_slots,
            args.slot_ms / 1000.0)
        print(f"[{index}/{len(run_order)}] {run_id}: "
              f"{args.preamble_slots} preamble + {args.payload_slots} payload slots",
              flush=True)
        try:
            result = pilot.run_one(
                run_dir, monitor_bin, victim_bin, args.device, group,
                labels, run_seconds, args.period_us,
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
                str(ROOT / "scripts" / "analyze_tcc_busy_preamble_two_lane.py"),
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
