#!/usr/bin/env python3
"""Measure how selected address bits change single-address MI210 TCC profiles."""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path

import run_tcc_feasibility as common


COUNTERS = common.COUNTERS
DEFAULT_RESIDUE_STEP = 1024
DEFAULT_RESIDUE_COUNT = 8
DEFAULT_BITS = tuple(range(13, 21))
REPEATS = 2
ALLOCATIONS = 2
ACTIVE_LANES = common.BLOCKS * common.THREADS


def address_offsets(residues: tuple[int, ...], bits: tuple[int, ...]) -> tuple[int, ...]:
    return tuple(sorted(
        {residue for residue in residues}
        | {residue + (1 << bit) for residue in residues for bit in bits}
    ))


def write_plan(path: Path, rows: list[dict]) -> None:
    common.write_plan(path, rows)


def build_plan(run_number: int, seed: int, offsets: tuple[int, ...]) -> list[dict]:
    import random

    rng = random.Random(seed + run_number * 7919)
    pairs = []
    pair_id = 0
    for buffer_id in range(ALLOCATIONS):
        for offset in offsets:
            for repeat in range(1, REPEATS + 1):
                pair_id += 1
                conditions = ["read", "control"]
                rng.shuffle(conditions)
                pairs.append(
                    [
                        {
                            "pair_id": pair_id,
                            "buffer_id": buffer_id,
                            "condition": condition,
                            "stride_bytes": 0,
                            "base_offset_bytes": offset,
                            "address_count": ACTIVE_LANES,
                            "repeat": repeat,
                        }
                        for condition in conditions
                    ]
                )
    rng.shuffle(pairs)
    rows = [row for pair in pairs for row in pair]
    for launch_seq, row in enumerate(rows, start=1):
        row["launch_seq"] = launch_seq
    return rows


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Flip selected address bits while keeping a single-address TCC probe"
    )
    parser.add_argument("--device", type=int, default=0)
    parser.add_argument("--runs", type=int, default=4)
    parser.add_argument("--seed", type=int, default=20261212)
    parser.add_argument("--residue-step", type=int, default=DEFAULT_RESIDUE_STEP)
    parser.add_argument("--residue-count", type=int, default=DEFAULT_RESIDUE_COUNT)
    parser.add_argument(
        "--bits", default=','.join(map(str, DEFAULT_BITS)),
        help="comma-separated address bits to flip (6..20), e.g. 6,7,8,12",
    )
    parser.add_argument("--out", default="results/tcc_address_bits_01")
    parser.add_argument(
        "--reference-map", type=Path,
        help="optional frozen ordinal map CSV passed to the address-bit analyzer",
    )
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--plan-only", action="store_true")
    args = parser.parse_args()
    if args.device < 0 or args.runs < 2:
        parser.error("--device must be nonnegative and --runs must be at least 2")
    if args.residue_step < 128 or args.residue_step % 128 or args.residue_count < 1:
        parser.error("--residue-step must be a positive multiple of 128 and --residue-count positive")
    try:
        bits = tuple(int(item) for item in args.bits.split(',') if item.strip())
    except ValueError:
        parser.error("--bits must be a comma-separated list of integers")
    if not bits or len(set(bits)) != len(bits) or any(bit < 6 or bit > 20 for bit in bits):
        parser.error("--bits must contain unique bit positions from 6 through 20")
    residues = tuple(index * args.residue_step for index in range(args.residue_count))
    set_bits = list(bits)
    invalid_residues = [residue for residue in residues
                        if any(residue & (1 << bit) for bit in set_bits)]
    if invalid_residues:
        parser.error("every baseline residue must have all selected address bits set to zero")
    offsets = address_offsets(residues, bits)
    expected_offsets = len(residues) * (1 + len(bits))
    if len(offsets) != expected_offsets:
        parser.error("baseline and flipped addresses overlap; choose a larger residue step")
    if max(offsets) + 4 > common.ALLOCATION_BYTES:
        parser.error("selected addresses exceed the HIP allocation size")
    pairs_per_run = len(offsets) * REPEATS * ALLOCATIONS
    dispatches_per_run = pairs_per_run * 2

    root = Path(__file__).resolve().parents[1]
    out_dir = Path(args.out).resolve()
    reference_map = args.reference_map.resolve() if args.reference_map else None
    if reference_map and not reference_map.is_file():
        parser.error(f"reference map does not exist: {reference_map}")
    reference_map_record = None
    if reference_map:
        try:
            reference_map_record = str(reference_map.relative_to(root))
        except ValueError:
            reference_map_record = str(reference_map)
    if out_dir == root or root not in out_dir.parents:
        parser.error("--out must be a child directory of the repository")
    if out_dir.exists() and not args.resume and not args.plan_only:
        parser.error(f"output already exists; choose a new directory: {out_dir}")
    if args.resume and not (out_dir / "plan.json").is_file():
        parser.error(f"cannot resume without an existing plan: {out_dir / 'plan.json'}")

    commit = common.git_commit(root) or "unknown"
    if args.plan_only:
        print(f"runs={args.runs}")
        print(f"candidate_addresses_per_allocation={len(offsets)}")
        print(f"baseline_residue_count={len(residues)} residue_step_bytes={args.residue_step}")
        print(f"baseline_residues_bytes={','.join(map(str, residues))}")
        print(f"flipped_address_bits={','.join(map(str, bits))}")
        print(f"repeats_per_address_allocation={REPEATS}")
        print(f"paired_read_control_conditions_per_run={pairs_per_run}")
        print(f"profiled_dispatches_per_run={dispatches_per_run}")
        print(f"total_profiled_dispatches={dispatches_per_run * args.runs}")
        print(f"all_lanes_load_same_address={ACTIVE_LANES}")
        print(f"allocations={ALLOCATIONS} allocation_bytes_each={common.ALLOCATION_BYTES}")
        print(f"profile_counters={','.join(COUNTERS)} git_commit={commit}")
        if reference_map:
            print(f"frozen_reference_map={reference_map}")
        return 0

    if common.fcntl is None:
        print("campaign execution requires POSIX file locking; run on Linux", file=sys.stderr)
        return 2
    hipcc = Path(os.environ.get("HIPCC", "/opt/rocm/bin/hipcc"))
    rocprofv3 = Path(os.environ.get("ROCPROFV3", "/opt/rocm/bin/rocprofv3"))
    if not hipcc.is_file() or not rocprofv3.is_file():
        print(f"missing HIP compiler or profiler: {hipcc}, {rocprofv3}", file=sys.stderr)
        return 2

    out_dir.mkdir(parents=True, exist_ok=True)
    lock_file = (out_dir / ".run.lock").open("a", encoding="utf-8")
    try:
        common.fcntl.flock(lock_file.fileno(), common.fcntl.LOCK_EX | common.fcntl.LOCK_NB)
    except BlockingIOError:
        print(f"another campaign is using {out_dir}", file=sys.stderr)
        return 2

    config = {
        "experiment": out_dir.name,
        "device": args.device,
        "runs": args.runs,
        "seed": args.seed,
        "strides_bytes": [0],
        "base_offsets_bytes": list(offsets),
        "address_count_per_pattern": ACTIVE_LANES,
        "unique_address_count_per_pattern": 1,
        "active_lanes_per_pattern": ACTIVE_LANES,
        "repeats_per_pattern_allocation": REPEATS,
        "allocations_per_run": ALLOCATIONS,
        "allocation_bytes_each": common.ALLOCATION_BYTES,
        "grid_blocks": common.BLOCKS,
        "threads_per_block": common.THREADS,
        "conditions": ["read", "control"],
        "paired_conditions_per_run": pairs_per_run,
        "profiled_dispatches_per_run": dispatches_per_run,
        "expected_read_delta_total": None,
        "profile_counters": list(COUNTERS),
        "residues_bytes": list(residues),
        "residue_step_bytes": args.residue_step,
        "flipped_address_bits": list(bits),
        "reference_map": reference_map_record,
        "reference_map_sha256": common.sha256(reference_map) if reference_map else None,
        "analysis_description": (
            f"Each read dispatch sends {ACTIVE_LANES} lanes to one 32-bit address. "
            f"For each {args.residue_step}-byte-spaced residue, compare the baseline offset "
            f"with offsets formed by flipping address bits {','.join(map(str, bits))}. The scan uses "
            "two allocations per run and two randomized read/control repeats per "
            "candidate. It tests relative address-bit effects within an allocation; "
            "it does not assume profiler ordinals are physical TCC identifiers."
        ),
        "git_commit": commit,
    }
    plan_path = out_dir / "plan.json"
    if plan_path.exists():
        if not args.resume:
            print(f"output already has a plan; use --resume: {out_dir}", file=sys.stderr)
            return 2
        existing = json.loads(plan_path.read_text(encoding="utf-8"))
        if existing.get("git_commit") != commit and any(out_dir.glob("run_*/attempt_*/complete.json")):
            print("cannot resume with changed code after successful runs; use a new output directory",
                  file=sys.stderr)
            return 2
        for key, value in config.items():
            if key != "git_commit" and existing.get(key) != value:
                print(f"resume configuration mismatch for {key}", file=sys.stderr)
                return 2
        existing["git_commit"] = commit
        common.write_json(plan_path, existing)
    else:
        if args.resume:
            print(f"cannot resume: missing {plan_path}", file=sys.stderr)
            return 2
        config["created_utc"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        common.write_json(plan_path, config)

    binary = root / "build" / "tcc_feasibility_probe"
    source = root / "src" / "tcc_feasibility_probe.cpp"
    binary.parent.mkdir(parents=True, exist_ok=True)
    build_command = [str(hipcc), "-O2", "-std=c++17", str(source), "-o", str(binary)]
    build = subprocess.run(build_command, cwd=root, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, text=True)
    (out_dir / "build.log").write_text(build.stdout, encoding="utf-8")
    if build.returncode != 0:
        print(f"HIP build failed; see {out_dir / 'build.log'}", file=sys.stderr)
        common.make_archive(out_dir)
        return build.returncode
    binary_hash = common.sha256(binary)
    common.write_json(out_dir / "build.json", {"command": build_command,
                                                "binary_sha256": binary_hash})

    rocm_root = Path(os.environ.get("ROCM_ROOT", "/opt/rocm"))
    version_path = rocm_root / ".info" / "version"
    common.write_json(
        out_dir / "environment.json",
        {
            "utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "hostname": socket.gethostname(),
            "device": args.device,
            "rocm_version": version_path.read_text(encoding="utf-8").strip()
            if version_path.is_file() else None,
            "HIP_VISIBLE_DEVICES": os.environ.get("HIP_VISIBLE_DEVICES"),
            "ROCR_VISIBLE_DEVICES": os.environ.get("ROCR_VISIBLE_DEVICES"),
            "git_commit": commit,
            "binary_sha256": binary_hash,
        },
    )

    marker = out_dir / "preflight" / "complete.json"
    try:
        preflight_ok = json.loads(marker.read_text(encoding="utf-8")).get("git_commit") == commit
    except (OSError, json.JSONDecodeError):
        preflight_ok = False
    if not preflight_ok and not common.run_preflight(out_dir, binary, rocprofv3, args.device, commit):
        archive = common.make_archive(out_dir)
        print(f"Partial: {out_dir}\nArchive: {archive}")
        return 1

    failed = False
    for run_number in range(1, args.runs + 1):
        run_id = f"run_{run_number:02d}"
        run_dir = out_dir / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        if common.completed_attempt(run_dir):
            print(f"[{run_number}/{args.runs}] {run_id} already complete; skip", flush=True)
            continue
        attempt = common.next_attempt(run_dir)
        profile_dir = attempt / "profile"
        profile_dir.mkdir(parents=True)
        rows = build_plan(run_number, args.seed, offsets)
        run_plan = attempt / "plan.csv"
        write_plan(run_plan, rows)
        command = [str(rocprofv3), "--pmc", ",".join(COUNTERS), "--output-format", "json",
                   "--", str(binary), str(args.device), str(run_plan)]
        common.write_json(attempt / "command.json", {"argv": command})
        print(f"[{run_number}/{args.runs}] {run_id}: profiling {len(rows)} address-bit read/control dispatches",
              flush=True)
        log_path = attempt / "profile.log"
        with log_path.open("w", encoding="utf-8") as log:
            result = subprocess.run(command, cwd=profile_dir, stdout=log,
                                    stderr=subprocess.STDOUT)
        profile_text = log_path.read_text(encoding="utf-8", errors="replace")
        ptr_a = re.search(r"device_input_a_ptr=(0x[0-9a-fA-F]+)", profile_text)
        ptr_b = re.search(r"device_input_b_ptr=(0x[0-9a-fA-F]+)", profile_text)
        pointers = [int(match.group(1), 16) for match in (ptr_a, ptr_b) if match]
        selected_mask = sum(1 << bit for bit in bits)
        address_bits_isolated = (
            len(pointers) == ALLOCATIONS and
            all(((pointer + residue) & selected_mask) == 0
                for pointer in pointers for residue in residues)
        )
        launch_match = re.search(r"status=complete launches=(\d+)", profile_text)
        json_files = sorted(profile_dir.rglob("*_results.json"))
        record = {
            "run_id": run_id,
            "attempt": attempt.name,
            "profile_exit": result.returncode,
            "planned_dispatches": len(rows),
            "reported_dispatches": int(launch_match.group(1)) if launch_match else None,
            "device_input_a_ptr": ptr_a.group(1) if ptr_a else None,
            "device_input_b_ptr": ptr_b.group(1) if ptr_b else None,
            "allocation_bases_selected_bits_zero": address_bits_isolated,
            "selected_address_bits_mask": hex(selected_mask),
            "allocation_bases_2mib_aligned": (
                len(pointers) == ALLOCATIONS and
                all(pointer % (1 << 21) == 0 for pointer in pointers)
            ),
            "result_json": str(json_files[0].relative_to(attempt)) if len(json_files) == 1 else None,
            "git_commit": commit,
        }
        if (result.returncode == 0 and len(json_files) == 1 and launch_match and
                int(launch_match.group(1)) == len(rows) and address_bits_isolated):
            common.write_json(attempt / "complete.json", record)
            print(f"[{run_number}/{args.runs}] {run_id}: complete", flush=True)
        else:
            if result.returncode != 0:
                record["error"] = (
                    f"profile command exited with status {result.returncode}; "
                    "inspect profile.log before evaluating pointer isolation"
                )
            elif len(json_files) != 1:
                record["error"] = (
                    f"expected one profiler result JSON, found {len(json_files)}"
                )
            elif not launch_match or int(launch_match.group(1)) != len(rows):
                record["error"] = (
                    "probe launch count did not match the plan; inspect profile.log"
                )
            elif not address_bits_isolated:
                record["error"] = (
                    "allocation base plus one or more baseline residues had a selected address bit set; "
                    "the corresponding address-bit flips would not be isolated"
                )
            common.write_json(attempt / "failed.json", record)
            print(f"{run_id} failed or address-bit isolation check failed; see {log_path}",
                  file=sys.stderr, flush=True)
            failed = True
            break

    analysis = subprocess.run(
        [sys.executable, str(root / "scripts" / "analyze_tcc_feasibility.py"), str(out_dir)],
        cwd=root,
    )
    failed = failed or analysis.returncode != 0
    if analysis.returncode == 0:
        bit_analysis_command = [
            sys.executable, str(root / "scripts" / "analyze_tcc_address_bits.py"),
            str(out_dir),
        ]
        if reference_map:
            bit_analysis_command.extend(["--reference-map", str(reference_map)])
        bit_analysis = subprocess.run(
            bit_analysis_command,
            cwd=root,
        )
        failed = failed or bit_analysis.returncode != 0
    archive = common.make_archive(out_dir)
    print(f"{'Partial' if failed else 'Complete'}: {out_dir}")
    print(f"Archive: {archive}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
