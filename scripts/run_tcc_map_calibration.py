#!/usr/bin/env python3
"""Calibrate per-instance TCC counters with paired read/control patterns."""

from __future__ import annotations

import argparse
import csv
import fcntl
import hashlib
import json
import os
import random
import re
import socket
import subprocess
import sys
import tarfile
import time
from pathlib import Path


STRIDES = (128, 256, 512, 1024, 2048, 4096, 8192)
BASE_OFFSETS = (0, 128, 256, 512, 1024, 2048, 4096, 8192, 16384, 32768, 65536)
FOOTPRINT_BYTES = 8 * 1024 * 1024
REGION_SLOT_BYTES = 10 * 1024 * 1024
REGION_COUNT = len(STRIDES) * len(BASE_OFFSETS)
BUFFER_BYTES = REGION_COUNT * REGION_SLOT_BYTES
BLOCKS = 256
THREADS = 256
COUNTERS = ("TCC_READ", "TCC_REQ", "TCC_BUSY")


def git_commit(root: Path) -> str | None:
    try:
        return subprocess.check_output(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
    except Exception:
        return None


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def make_archive(out_dir: Path) -> Path:
    archive = out_dir.with_suffix(".tar.gz")
    temporary = archive.with_suffix(archive.suffix + ".tmp")
    with tarfile.open(temporary, "w:gz") as tf:
        tf.add(out_dir, arcname=out_dir.name)
    temporary.replace(archive)
    return archive


def build_pattern_plan(run_number: int, seed: int) -> list[dict[str, int | str]]:
    rng = random.Random(seed + run_number * 1009)
    modes = [(stride, offset) for stride in STRIDES for offset in BASE_OFFSETS]
    region_slots = list(range(len(modes)))
    rng.shuffle(region_slots)
    patterns: list[dict[str, int | str]] = []
    for (stride, offset), region_slot in zip(modes, region_slots):
        count = FOOTPRINT_BYTES // stride
        for condition in ("read", "control"):
            patterns.append(
                {
                    "condition": condition,
                    "stride_bytes": stride,
                    "base_offset_bytes": offset,
                    "region_slot": region_slot,
                    "address_count": count,
                }
            )
    rng.shuffle(patterns)
    for launch_seq, pattern in enumerate(patterns, start=1):
        pattern["launch_seq"] = launch_seq
    return patterns


def write_plan(path: Path, patterns: list[dict[str, int | str]]) -> None:
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(
            stream,
            fieldnames=(
                "launch_seq",
                "condition",
                "stride_bytes",
                "base_offset_bytes",
                "region_slot",
                "address_count",
            ),
            lineterminator="\n",
        )
        writer.writeheader()
        writer.writerows(patterns)


def load_or_create_plan(out_dir: Path, args: argparse.Namespace, commit: str) -> dict:
    path = out_dir / "plan.json"
    config = {
        "experiment": "tcc_map_calibration",
        "device": args.device,
        "runs": args.runs,
        "seed": args.seed,
        "strides_bytes": list(STRIDES),
        "base_offsets_bytes": list(BASE_OFFSETS),
        "region_slot_bytes": REGION_SLOT_BYTES,
        "region_count": REGION_COUNT,
        "fixed_address_span_bytes": FOOTPRINT_BYTES,
        "allocation_bytes": BUFFER_BYTES,
        "grid_blocks": BLOCKS,
        "threads_per_block": THREADS,
        "conditions": ["read", "control"],
        "patterns_per_run": len(STRIDES) * len(BASE_OFFSETS) * 2,
        "profile_counters": list(COUNTERS),
        "git_commit": commit,
    }
    if path.exists():
        if not args.resume:
            raise SystemExit(f"output already has a plan; use --resume: {out_dir}")
        existing = json.loads(path.read_text(encoding="utf-8"))
        if existing.get("git_commit") != commit:
            completed = list(out_dir.glob("run_*/attempt_*/complete.json"))
            if completed:
                raise SystemExit(
                    "cannot resume with changed code after successful runs; "
                    "use a new output directory"
                )
            existing["git_commit"] = commit
            existing["code_revision_updated_utc"] = time.strftime(
                "%Y-%m-%dT%H:%M:%SZ", time.gmtime()
            )
            path.write_text(json.dumps(existing, indent=2) + "\n", encoding="utf-8")
        for key, value in config.items():
            if key == "git_commit":
                continue
            if existing.get(key) != value:
                raise SystemExit(
                    f"resume configuration mismatch for {key}: "
                    f"{existing.get(key)!r} != {value!r}"
                )
        return existing
    if args.resume:
        raise SystemExit(f"cannot resume: missing {path}")
    out_dir.mkdir(parents=True, exist_ok=True)
    config["created_utc"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
    return config


def completed_attempt(run_dir: Path) -> bool:
    for marker in run_dir.glob("attempt_*/complete.json"):
        try:
            record = json.loads(marker.read_text(encoding="utf-8"))
            result_path = marker.parent / record["result_json"]
            if record.get("profile_exit") == 0 and result_path.is_file():
                return True
        except (OSError, KeyError, json.JSONDecodeError):
            continue
    return False


def next_attempt(run_dir: Path) -> Path:
    numbers = []
    for child in run_dir.glob("attempt_*"):
        try:
            numbers.append(int(child.name.split("_")[-1]))
        except ValueError:
            continue
    return run_dir / f"attempt_{max(numbers, default=0) + 1:02d}"


def check_preflight(result_json: Path) -> dict:
    document = json.loads(result_json.read_text(encoding="utf-8"))
    root = document["rocprofiler-sdk-tool"][0]
    agents = {item["id"]["handle"]: item for item in root.get("agents", [])}
    gpu_handles = {
        handle
        for handle, item in agents.items()
        if "MI210" in item.get("product_name", "")
        or item.get("name", "").startswith("gfx90a")
    }
    counter_names = {
        (item["agent_id"]["handle"], item["id"]["handle"]): item["name"]
        for item in root.get("counters", [])
        if item.get("agent_id", {}).get("handle") in gpu_handles
    }
    found = sorted({name for name in counter_names.values() if name in COUNTERS})
    missing = sorted(set(COUNTERS) - set(found))
    if missing:
        raise RuntimeError(f"requested counters missing from profiler JSON: {missing}")

    symbols = {item["kernel_id"]: item for item in root.get("kernel_symbols", [])}
    callbacks = []
    for callback in root.get("callback_records", {}).get("counter_collection", []):
        dispatch = callback["dispatch_data"]["dispatch_info"]
        symbol = symbols.get(dispatch["kernel_id"], {})
        name = symbol.get("demangled_kernel_name", "") + symbol.get("kernel_name", "")
        if "tcc_cal_read" in name or "tcc_cal_control" in name:
            callbacks.append((callback, dispatch))
    if len(callbacks) != 2:
        raise RuntimeError(f"preflight found {len(callbacks)} target kernels; expected 2")

    counts = {}
    for callback, dispatch in callbacks:
        name_counts = {name: 0 for name in COUNTERS}
        for record in callback.get("records", []):
            name = counter_names.get(
                (dispatch["agent_id"]["handle"], record["counter_id"]["handle"])
            )
            if name in name_counts:
                name_counts[name] += 1
        counts[str(dispatch["kernel_id"])] = name_counts
        if any(count != 32 for count in name_counts.values()):
            raise RuntimeError(
                f"preflight kernel {dispatch['kernel_id']} returned counter dimensions "
                f"{name_counts}; expected 32 values for each counter"
            )
    dim_sizes = root.get("strings", {}).get("counters", {}).get("dimension_ids", [])
    instance_sizes = [
        item.get("instance_size", 0)
        for item in dim_sizes
        if item.get("name") == "DIMENSION_INSTANCE"
    ]
    if max(instance_sizes, default=0) != 32:
        raise RuntimeError(
            f"DIMENSION_INSTANCE extent is {instance_sizes}; expected an extent of 32"
        )
    return {"status": "complete", "counters": found, "kernel_counter_rows": counts}


def run_preflight(
    out_dir: Path, binary: Path, rocprofv3: Path, device: int, commit: str
) -> bool:
    preflight_root = out_dir / "preflight"
    attempt = next_attempt(preflight_root)
    preflight_root.mkdir(parents=True, exist_ok=True)
    attempt.mkdir(parents=True)
    profile_dir = attempt / "profile"
    profile_dir.mkdir(parents=True, exist_ok=True)
    plan_path = attempt / "plan.csv"
    write_plan(
        plan_path,
        [
            {
                "launch_seq": 1,
                "condition": "read",
                "stride_bytes": 128,
                "base_offset_bytes": 0,
                "region_slot": 0,
                "address_count": 256,
            },
            {
                "launch_seq": 2,
                "condition": "control",
                "stride_bytes": 128,
                "base_offset_bytes": 0,
                "region_slot": 0,
                "address_count": 256,
            },
        ],
    )
    command = [
        str(rocprofv3),
        "--pmc",
        ",".join(COUNTERS),
        "--output-format",
        "json",
        "--",
        str(binary),
        str(device),
        str(plan_path),
    ]
    (attempt / "command.json").write_text(
        json.dumps(command, indent=2) + "\n", encoding="utf-8"
    )
    log_path = attempt / "profile.log"
    with log_path.open("w", encoding="utf-8") as log:
        result = subprocess.run(command, cwd=profile_dir, stdout=log, stderr=subprocess.STDOUT)
    json_files = sorted(profile_dir.rglob("*_results.json"))
    record = {"profile_exit": result.returncode, "result_jsons": [str(p) for p in json_files]}
    try:
        if result.returncode != 0 or len(json_files) != 1:
            raise RuntimeError(
                f"profiler exit={result.returncode}, result JSON files={len(json_files)}"
            )
        record.update(check_preflight(json_files[0]))
        record["git_commit"] = commit
        (attempt / "complete.json").write_text(
            json.dumps(record, indent=2) + "\n", encoding="utf-8"
        )
        (preflight_root / "complete.json").write_text(
            json.dumps(record, indent=2) + "\n", encoding="utf-8"
        )
        print("Counter preflight passed: TCC_READ, TCC_REQ, TCC_BUSY each have 32 instances.", flush=True)
        return True
    except Exception as exc:
        record["status"] = "failed"
        record["error"] = str(exc)
        (attempt / "failed.json").write_text(
            json.dumps(record, indent=2) + "\n", encoding="utf-8"
        )
        print(f"Counter preflight failed: {exc}; see {log_path}", file=sys.stderr, flush=True)
        return False


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Calibrate per-instance TCC counters and scan controlled address offsets"
    )
    parser.add_argument("--device", type=int, default=0)
    parser.add_argument("--runs", type=int, default=8)
    parser.add_argument("--seed", type=int, default=20261209)
    parser.add_argument("--out", default="results/tcc_map_calibration_01")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--plan-only", action="store_true")
    args = parser.parse_args()

    if args.device < 0 or args.runs < 2:
        parser.error("--device must be nonnegative and --runs must be at least 2")

    root = Path(__file__).resolve().parents[1]
    out_dir = Path(args.out).resolve()
    if out_dir == root or root not in out_dir.parents:
        parser.error("--out must be a child directory of the repository")
    if out_dir.exists() and not args.resume and not args.plan_only:
        parser.error(f"output already exists; choose a new directory: {out_dir}")
    if args.resume and not (out_dir / "plan.json").is_file():
        parser.error(f"cannot resume without an existing plan: {out_dir / 'plan.json'}")

    hipcc = Path(os.environ.get("HIPCC", "/opt/rocm/bin/hipcc"))
    rocprofv3 = Path(os.environ.get("ROCPROFV3", "/opt/rocm/bin/rocprofv3"))
    binary = root / "build" / "tcc_map_calibrate"
    source = root / "src" / "tcc_map_calibrate.cpp"
    commit = git_commit(root) or "unknown"

    if args.plan_only:
        print(f"runs={args.runs}")
        print(f"patterns_per_run={len(STRIDES) * len(BASE_OFFSETS) * 2}")
        print(f"total_profiled_kernels={args.runs * len(STRIDES) * len(BASE_OFFSETS) * 2}")
        print(f"strides_bytes={','.join(map(str, STRIDES))}")
        print(f"base_offsets_bytes={','.join(map(str, BASE_OFFSETS))}")
        print(f"fixed_address_span_bytes={FOOTPRINT_BYTES}")
        print(f"region_slot_bytes={REGION_SLOT_BYTES}")
        print(f"region_count={REGION_COUNT}")
        print(f"allocation_bytes={BUFFER_BYTES}")
        print(f"profile_counters={','.join(COUNTERS)}")
        print(f"git_commit={commit}")
        return 0

    if not hipcc.is_file() or not rocprofv3.is_file():
        print(f"missing HIP compiler or profiler: {hipcc}, {rocprofv3}", file=sys.stderr)
        return 2

    out_dir.mkdir(parents=True, exist_ok=True)
    lock_file = (out_dir / ".run.lock").open("a", encoding="utf-8")
    try:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print(f"another campaign is using {out_dir}", file=sys.stderr)
        return 2

    try:
        load_or_create_plan(out_dir, args, commit)
    except SystemExit as exc:
        print(exc, file=sys.stderr)
        return 2

    build_dir = root / "build"
    build_dir.mkdir(parents=True, exist_ok=True)
    build_cmd = [str(hipcc), "-O2", "-std=c++17", str(source), "-o", str(binary)]
    build_result = subprocess.run(
        build_cmd, cwd=root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
    )
    (out_dir / "build.log").write_text(build_result.stdout, encoding="utf-8")
    if build_result.returncode != 0:
        print(f"HIP build failed; see {out_dir / 'build.log'}", file=sys.stderr)
        make_archive(out_dir)
        return build_result.returncode

    binary_hash = sha256(binary)
    (out_dir / "build.json").write_text(
        json.dumps({"command": build_cmd, "binary_sha256": binary_hash}, indent=2) + "\n",
        encoding="utf-8",
    )
    rocm_root = Path(os.environ.get("ROCM_ROOT", "/opt/rocm"))
    version_path = rocm_root / ".info" / "version"
    environment = {
        "utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "hostname": socket.gethostname(),
        "device": args.device,
        "rocm_root": str(rocm_root),
        "rocm_version": version_path.read_text(encoding="utf-8").strip()
        if version_path.is_file()
        else None,
        "HIP_VISIBLE_DEVICES": os.environ.get("HIP_VISIBLE_DEVICES"),
        "ROCR_VISIBLE_DEVICES": os.environ.get("ROCR_VISIBLE_DEVICES"),
        "git_commit": commit,
        "binary_sha256": binary_hash,
    }
    (out_dir / "environment.json").write_text(
        json.dumps(environment, indent=2) + "\n", encoding="utf-8"
    )

    preflight_marker = out_dir / "preflight" / "complete.json"
    preflight_complete = False
    if preflight_marker.is_file():
        try:
            preflight_complete = (
                json.loads(preflight_marker.read_text(encoding="utf-8")).get("git_commit")
                == commit
            )
        except json.JSONDecodeError:
            preflight_complete = False
    if not preflight_complete:
        if not run_preflight(out_dir, binary, rocprofv3, args.device, commit):
            archive = make_archive(out_dir)
            print(f"Partial: {out_dir}")
            print(f"Archive: {archive}")
            return 1

    failed = False
    for run_number in range(1, args.runs + 1):
        run_id = f"run_{run_number:02d}"
        run_dir = out_dir / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        if completed_attempt(run_dir):
            print(f"[{run_number}/{args.runs}] {run_id} already complete; skip", flush=True)
            continue

        attempt = next_attempt(run_dir)
        profile_dir = attempt / "profile"
        profile_dir.mkdir(parents=True)
        patterns = build_pattern_plan(run_number, args.seed)
        plan_path = attempt / "plan.csv"
        write_plan(plan_path, patterns)
        command = [
            str(rocprofv3),
            "--pmc",
            ",".join(COUNTERS),
            "--output-format",
            "json",
            "--",
            str(binary),
            str(args.device),
            str(plan_path),
        ]
        (attempt / "command.json").write_text(
            json.dumps(command, indent=2) + "\n", encoding="utf-8"
        )
        print(
            f"[{run_number}/{args.runs}] {run_id}: profiling "
            f"{len(patterns)} read/control launches",
            flush=True,
        )
        log_path = attempt / "profile.log"
        with log_path.open("w", encoding="utf-8") as log:
            result = subprocess.run(command, cwd=profile_dir, stdout=log, stderr=subprocess.STDOUT)
        profile_text = log_path.read_text(encoding="utf-8", errors="replace")
        pointer_match = re.search(r"device_input_ptr=(0x[0-9a-fA-F]+)", profile_text)
        json_files = sorted(profile_dir.rglob("*_results.json"))
        launch_match = re.search(r"status=complete launches=(\d+)", profile_text)
        expected_launches = len(patterns)
        complete = {
            "run_id": run_id,
            "attempt": attempt.name,
            "profile_exit": result.returncode,
            "kernel_patterns_planned": expected_launches,
            "reported_launches": int(launch_match.group(1)) if launch_match else None,
            "result_json": str(json_files[0].relative_to(attempt)) if len(json_files) == 1 else None,
            "device_input_ptr": pointer_match.group(1) if pointer_match else None,
        }
        if (
            result.returncode == 0
            and len(json_files) == 1
            and launch_match
            and int(launch_match.group(1)) == expected_launches
        ):
            (attempt / "complete.json").write_text(
                json.dumps(complete, indent=2) + "\n", encoding="utf-8"
            )
            print(f"[{run_number}/{args.runs}] {run_id}: complete", flush=True)
        else:
            (attempt / "failed.json").write_text(
                json.dumps(complete, indent=2) + "\n", encoding="utf-8"
            )
            print(
                f"{run_id} failed (profile_exit={result.returncode}, "
                f"json_files={len(json_files)}, launches={complete['reported_launches']}); "
                f"see {log_path}",
                file=sys.stderr,
                flush=True,
            )
            failed = True
            break

    analyzer = root / "scripts" / "analyze_tcc_map_calibration.py"
    analysis = subprocess.run([sys.executable, str(analyzer), str(out_dir)], cwd=root)
    failed = failed or analysis.returncode != 0
    archive = make_archive(out_dir)
    if failed:
        print(f"Partial: {out_dir}")
        print(f"Archive: {archive}")
        print("Some work failed; inspect logs and use --resume after fixing the cause.")
        return 1
    print(f"Complete: {out_dir}")
    print(f"Archive: {archive}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
