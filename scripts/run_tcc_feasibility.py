#!/usr/bin/env python3
"""Run a compact, repeated-address feasibility check for MI210 TCC routing."""

from __future__ import annotations

import argparse
import csv
try:
    import fcntl
except ImportError:  # Allow local --plan-only inspection on Windows.
    fcntl = None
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


COUNTERS = ("TCC_READ", "TCC_REQ", "TCC_BUSY")
STRIDES = (128, 512, 2048, 8192)
OFFSETS = (0, 4096, 65536)
ADDRESS_COUNT = 4096
REPEATS = 3
ALLOCATIONS = 2
ALLOCATION_BYTES = 34 * 1024 * 1024
BLOCKS = 256
THREADS = 256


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


def write_plan(path: Path, rows: list[dict]) -> None:
    fields = (
        "launch_seq",
        "pair_id",
        "buffer_id",
        "condition",
        "stride_bytes",
        "base_offset_bytes",
        "address_count",
        "repeat",
    )
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def build_plan(run_number: int, seed: int) -> list[dict]:
    rng = random.Random(seed + run_number * 2029)
    pairs = []
    pair_id = 0
    for buffer_id in range(ALLOCATIONS):
        for stride in STRIDES:
            for offset in OFFSETS:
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
                                "stride_bytes": stride,
                                "base_offset_bytes": offset,
                                "address_count": ADDRESS_COUNT,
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


def write_json(path: Path, value: dict) -> None:
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def target_callbacks(result_json: Path) -> tuple[dict, list]:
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
    symbols = {item["kernel_id"]: item for item in root.get("kernel_symbols", [])}
    kernel_ids = {
        kernel_id
        for kernel_id, item in symbols.items()
        if "tcc_feas_probe"
        in (item.get("demangled_kernel_name", "") + item.get("kernel_name", ""))
    }
    callbacks = []
    for callback in root.get("callback_records", {}).get("counter_collection", []):
        dispatch = callback["dispatch_data"]["dispatch_info"]
        if dispatch["kernel_id"] in kernel_ids:
            callbacks.append((callback, dispatch))
    callbacks.sort(key=lambda item: item[1]["dispatch_id"])
    return {"root": root, "counter_names": counter_names}, callbacks


def check_preflight(result_json: Path) -> dict:
    metadata, callbacks = target_callbacks(result_json)
    root = metadata["root"]
    counter_names = metadata["counter_names"]
    found = sorted(set(counter_names.values()) & set(COUNTERS))
    missing = sorted(set(COUNTERS) - set(found))
    if missing:
        raise RuntimeError(f"requested counters missing from profiler JSON: {missing}")
    if len(callbacks) != 2:
        raise RuntimeError(f"preflight found {len(callbacks)} target dispatches; expected 2")
    dispatch_counts = {}
    for callback, dispatch in callbacks:
        counts = {name: 0 for name in COUNTERS}
        for record in callback.get("records", []):
            name = counter_names.get(
                (dispatch["agent_id"]["handle"], record["counter_id"]["handle"])
            )
            if name in counts:
                counts[name] += 1
        if any(count != 32 for count in counts.values()):
            raise RuntimeError(f"preflight returned non-32-instance counters: {counts}")
        dispatch_counts[str(dispatch["dispatch_id"])] = counts
    dimension_sizes = root.get("strings", {}).get("counters", {}).get("dimension_ids", [])
    instance_sizes = [
        item.get("instance_size", 0)
        for item in dimension_sizes
        if item.get("name") == "DIMENSION_INSTANCE"
    ]
    if max(instance_sizes, default=0) != 32:
        raise RuntimeError(f"DIMENSION_INSTANCE extent is {instance_sizes}; expected 32")
    return {"status": "complete", "counters": found, "dispatch_counts": dispatch_counts}


def next_attempt(run_dir: Path) -> Path:
    numbers = []
    for child in run_dir.glob("attempt_*"):
        try:
            numbers.append(int(child.name.split("_")[-1]))
        except ValueError:
            continue
    return run_dir / f"attempt_{max(numbers, default=0) + 1:02d}"


def completed_attempt(run_dir: Path) -> bool:
    for marker in run_dir.glob("attempt_*/complete.json"):
        try:
            record = json.loads(marker.read_text(encoding="utf-8"))
            if record.get("profile_exit") == 0 and (marker.parent / record["result_json"]).is_file():
                return True
        except (OSError, KeyError, json.JSONDecodeError):
            continue
    return False


def run_preflight(out_dir: Path, binary: Path, rocprofv3: Path,
                  device: int, commit: str) -> bool:
    preflight_dir = out_dir / "preflight"
    attempt = next_attempt(preflight_dir)
    profile_dir = attempt / "profile"
    profile_dir.mkdir(parents=True)
    plan_path = attempt / "plan.csv"
    write_plan(
        plan_path,
        [
            {"launch_seq": 1, "pair_id": 1, "buffer_id": 0, "condition": "read",
             "stride_bytes": 128, "base_offset_bytes": 0,
             "address_count": ADDRESS_COUNT, "repeat": 1},
            {"launch_seq": 2, "pair_id": 1, "buffer_id": 0, "condition": "control",
             "stride_bytes": 128, "base_offset_bytes": 0,
             "address_count": ADDRESS_COUNT, "repeat": 1},
        ],
    )
    command = [str(rocprofv3), "--pmc", ",".join(COUNTERS), "--output-format", "json",
               "--", str(binary), str(device), str(plan_path)]
    write_json(attempt / "command.json", {"argv": command})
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
        write_json(attempt / "complete.json", record)
        write_json(preflight_dir / "complete.json", record)
        print("Counter preflight passed: TCC_READ, TCC_REQ, TCC_BUSY each have 32 instances.",
              flush=True)
        return True
    except Exception as exc:
        record["status"] = "failed"
        record["error"] = str(exc)
        write_json(attempt / "failed.json", record)
        print(f"Counter preflight failed: {exc}; see {log_path}", file=sys.stderr, flush=True)
        return False


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Check repeatability and allocation sensitivity of MI210 TCC counter vectors"
    )
    parser.add_argument("--device", type=int, default=0)
    parser.add_argument("--runs", type=int, default=4)
    parser.add_argument("--seed", type=int, default=20261210)
    parser.add_argument("--out", default="results/tcc_feasibility_01")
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

    commit = git_commit(root) or "unknown"
    total_pairs = ALLOCATIONS * len(STRIDES) * len(OFFSETS) * REPEATS
    if args.plan_only:
        print(f"runs={args.runs}")
        print(f"paired_read_control_conditions_per_run={total_pairs}")
        print(f"profiled_dispatches_per_run={2 * total_pairs}")
        print(f"total_profiled_dispatches={2 * total_pairs * args.runs}")
        print(f"address_count_per_pattern={ADDRESS_COUNT}")
        print(f"strides_bytes={','.join(map(str, STRIDES))}")
        print(f"base_offsets_bytes={','.join(map(str, OFFSETS))}")
        print(f"allocations={ALLOCATIONS} allocation_bytes_each={ALLOCATION_BYTES}")
        print(f"profile_counters={','.join(COUNTERS)} git_commit={commit}")
        return 0

    hipcc = Path(os.environ.get("HIPCC", "/opt/rocm/bin/hipcc"))
    rocprofv3 = Path(os.environ.get("ROCPROFV3", "/opt/rocm/bin/rocprofv3"))
    if not hipcc.is_file() or not rocprofv3.is_file():
        print(f"missing HIP compiler or profiler: {hipcc}, {rocprofv3}", file=sys.stderr)
        return 2

    out_dir.mkdir(parents=True, exist_ok=True)
    if fcntl is None:
        print("campaign execution requires POSIX file locking; run on Linux", file=sys.stderr)
        return 2
    lock_file = (out_dir / ".run.lock").open("a", encoding="utf-8")
    try:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print(f"another campaign is using {out_dir}", file=sys.stderr)
        return 2

    plan_path = out_dir / "plan.json"
    config = {
        "experiment": "tcc_feasibility_01",
        "device": args.device,
        "runs": args.runs,
        "seed": args.seed,
        "strides_bytes": list(STRIDES),
        "base_offsets_bytes": list(OFFSETS),
        "address_count_per_pattern": ADDRESS_COUNT,
        "repeats_per_pattern_allocation": REPEATS,
        "allocations_per_run": ALLOCATIONS,
        "allocation_bytes_each": ALLOCATION_BYTES,
        "grid_blocks": BLOCKS,
        "threads_per_block": THREADS,
        "conditions": ["read", "control"],
        "paired_conditions_per_run": total_pairs,
        "profiled_dispatches_per_run": 2 * total_pairs,
        "profile_counters": list(COUNTERS),
        "git_commit": commit,
    }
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
        write_json(plan_path, existing)
    else:
        if args.resume:
            print(f"cannot resume: missing {plan_path}", file=sys.stderr)
            return 2
        config["created_utc"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        write_json(plan_path, config)

    binary = root / "build" / "tcc_feasibility_probe"
    source = root / "src" / "tcc_feasibility_probe.cpp"
    binary.parent.mkdir(parents=True, exist_ok=True)
    build_command = [str(hipcc), "-O2", "-std=c++17", str(source), "-o", str(binary)]
    build = subprocess.run(build_command, cwd=root, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, text=True)
    (out_dir / "build.log").write_text(build.stdout, encoding="utf-8")
    if build.returncode != 0:
        print(f"HIP build failed; see {out_dir / 'build.log'}", file=sys.stderr)
        make_archive(out_dir)
        return build.returncode
    binary_hash = sha256(binary)
    write_json(out_dir / "build.json", {"command": build_command, "binary_sha256": binary_hash})

    rocm_root = Path(os.environ.get("ROCM_ROOT", "/opt/rocm"))
    version_path = rocm_root / ".info" / "version"
    write_json(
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

    preflight_marker = out_dir / "preflight" / "complete.json"
    try:
        preflight_ok = json.loads(preflight_marker.read_text(encoding="utf-8")).get("git_commit") == commit
    except (OSError, json.JSONDecodeError):
        preflight_ok = False
    if not preflight_ok and not run_preflight(out_dir, binary, rocprofv3, args.device, commit):
        archive = make_archive(out_dir)
        print(f"Partial: {out_dir}\nArchive: {archive}")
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
        rows = build_plan(run_number, args.seed)
        run_plan = attempt / "plan.csv"
        write_plan(run_plan, rows)
        command = [str(rocprofv3), "--pmc", ",".join(COUNTERS), "--output-format", "json",
                   "--", str(binary), str(args.device), str(run_plan)]
        write_json(attempt / "command.json", {"argv": command})
        print(f"[{run_number}/{args.runs}] {run_id}: profiling {len(rows)} paired-control dispatches",
              flush=True)
        log_path = attempt / "profile.log"
        with log_path.open("w", encoding="utf-8") as log:
            result = subprocess.run(command, cwd=profile_dir, stdout=log,
                                    stderr=subprocess.STDOUT)
        profile_text = log_path.read_text(encoding="utf-8", errors="replace")
        ptr_a = re.search(r"device_input_a_ptr=(0x[0-9a-fA-F]+)", profile_text)
        ptr_b = re.search(r"device_input_b_ptr=(0x[0-9a-fA-F]+)", profile_text)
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
            "result_json": str(json_files[0].relative_to(attempt)) if len(json_files) == 1 else None,
            "git_commit": commit,
        }
        if (result.returncode == 0 and len(json_files) == 1 and launch_match and
                int(launch_match.group(1)) == len(rows)):
            write_json(attempt / "complete.json", record)
            print(f"[{run_number}/{args.runs}] {run_id}: complete", flush=True)
        else:
            write_json(attempt / "failed.json", record)
            print(f"{run_id} failed; see {log_path}", file=sys.stderr, flush=True)
            failed = True
            break

    analyzer = root / "scripts" / "analyze_tcc_feasibility.py"
    analysis = subprocess.run([sys.executable, str(analyzer), str(out_dir)], cwd=root)
    failed = failed or analysis.returncode != 0
    archive = make_archive(out_dir)
    print(f"{'Partial' if failed else 'Complete'}: {out_dir}")
    print(f"Archive: {archive}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
