#!/usr/bin/env python3
"""Characterize TCC counter responses to controlled MI210 kernel behavior."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import os
from pathlib import Path
import random
import socket
import statistics
import subprocess
import sys
import tarfile
import time

ROOT = Path(__file__).resolve().parents[1]
PROFILE_GROUPS = [
    ("traffic", ["TCC_READ", "TCC_REQ", "TCC_BUSY"]),
    ("cache", ["TCC_READ", "TCC_HIT", "TCC_MISS"]),
]
CONDITIONS = [f"{op}{mib}" for mib in (1, 16, 64) for op in ("R", "H", "W", "A")] + ["C"]
KERNEL_FOR_OP = {
    "F": "counter_read_stream",
    "R": "counter_read_stream",
    "H": "counter_read_hot",
    "W": "counter_write_stream",
    "A": "counter_atomic_stream",
    "C": "counter_compute",
}


def write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def git_commit() -> str | None:
    try:
        return subprocess.check_output(["git", "-C", str(ROOT), "rev-parse", "HEAD"],
                                       text=True, stderr=subprocess.DEVNULL).strip()
    except (OSError, subprocess.CalledProcessError):
        return None


def run_logged(argv: list[str], cwd: Path, log_path: Path, timeout: int) -> int:
    with log_path.open("w", encoding="utf-8") as log:
        log.write("$ " + " ".join(str(item) for item in argv) + "\n")
        log.flush()
        process = subprocess.Popen([str(item) for item in argv], cwd=cwd,
                                   stdout=log, stderr=subprocess.STDOUT,
                                   start_new_session=True)
        try:
            return process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            import signal
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
            raise TimeoutError(f"Timed out after {timeout}s; see {log_path}")


def read_environment() -> dict:
    status = ""
    try:
        status = Path("/proc/self/status").read_text(encoding="utf-8")
    except OSError:
        pass
    cap_eff = next((line.split(":", 1)[1].strip() for line in status.splitlines()
                    if line.startswith("CapEff:")), None)
    return {
        "utc_epoch": time.time(), "hostname": socket.gethostname(),
        "platform": sys.platform, "uid": os.getuid() if hasattr(os, "getuid") else None,
        "euid": os.geteuid() if hasattr(os, "geteuid") else None,
        "groups": os.getgroups() if hasattr(os, "getgroups") else [],
        "CapEff": cap_eff,
        "kfd_read_write": os.access("/dev/kfd", os.R_OK | os.W_OK),
        "HIP_VISIBLE_DEVICES": os.environ.get("HIP_VISIBLE_DEVICES"),
        "ROCR_VISIBLE_DEVICES": os.environ.get("ROCR_VISIBLE_DEVICES"),
        "git_commit": git_commit(),
    }


def make_conditions(rounds: int, seed: int, repeat: int) -> list[str]:
    rng = random.Random(seed + repeat * 104729)
    result = []
    for _ in range(rounds):
        block = list(CONDITIONS)
        rng.shuffle(block)
        result.extend(block)
    return result


def parse_dispatches(folder: Path, requested_conditions: list[str], counters: list[str],
                     mode: str, repeat: int) -> list[dict]:
    with (folder / "times.csv").open(newline="", encoding="utf-8") as stream:
        timing_rows = list(csv.DictReader(stream))
    expected_sequence = [item for condition in requested_conditions for item in ("F", condition)]
    if [row["condition"] for row in timing_rows] != expected_sequence:
        raise ValueError("Timing CSV dispatch sequence differs from the condition plan")

    profile_files = list(folder.rglob("*_results.json"))
    if len(profile_files) != 1:
        raise ValueError(f"Expected one profiler JSON, found {len(profile_files)}")
    document = json.loads(profile_files[0].read_text(encoding="utf-8"))["rocprofiler-sdk-tool"][0]
    counter_names = {
        (counter["agent_id"]["handle"], counter["id"]["handle"]): counter["name"]
        for counter in document["counters"] if "agent_id" in counter
    }
    symbols = {symbol["kernel_id"]: (symbol.get("demangled_kernel_name") or symbol["kernel_name"])
               for symbol in document["kernel_symbols"]}
    events = []
    for callback in document["callback_records"]["counter_collection"]:
        dispatch = callback["dispatch_data"]
        info = dispatch["dispatch_info"]
        name = symbols.get(info["kernel_id"], "")
        if "counter_" in name:
            events.append(dispatch | {"records": callback["records"], "kernel_name": name})
    events.sort(key=lambda event: event["dispatch_info"]["dispatch_id"])
    if len(events) != len(timing_rows):
        raise ValueError(f"Expected {len(timing_rows)} kernel dispatch records, found {len(events)}")

    result = []
    for index, (timing, event) in enumerate(zip(timing_rows, events)):
        op = timing["condition"][0]
        if KERNEL_FOR_OP[op] not in event["kernel_name"]:
            raise ValueError(f"Kernel order mismatch at dispatch {index}: {timing['condition']} / {event['kernel_name']}")
        elapsed_ms = float(timing["elapsed_ms"])
        if not math.isfinite(elapsed_ms) or elapsed_ms <= 0:
            raise ValueError(f"Invalid HIP event duration at dispatch {index}")
        info = event["dispatch_info"]
        start_ns = int(event["start_timestamp"])
        end_ns = int(event["end_timestamp"])
        if start_ns <= 0 or end_ns <= start_ns:
            raise ValueError(f"Invalid profiler timestamps at dispatch {index}")
        row = {
            "repeat": repeat, "mode": mode, "dispatch_index": index,
            "condition": timing["condition"], "op": op,
            "mib": int(timing["condition"][1:]) if op != "C" and op != "F" else (64 if op == "F" else 0),
            "logical_bytes": int(timing["logical_bytes"]),
            "unique_bytes": int(timing["unique_bytes"]),
            "hip_event_us": elapsed_ms * 1000,
            "profiler_dispatch_us": (end_ns - start_ns) / 1000,
            "kernel_name": event["kernel_name"],
            "flush_dispatch": op == "F",
        }
        for counter in counters:
            values = [float(record["value"]) for record in event["records"]
                      if counter_names.get((info["agent_id"]["handle"],
                                            record["counter_id"]["handle"])) == counter]
            if len(values) != 32 or any(not math.isfinite(value) or value < 0 for value in values):
                raise ValueError(f"{counter}: expected 32 finite nonnegative instances; got {len(values)}")
            row[counter] = sum(values)
        result.append(row)
    return result


def profile(binary: Path, profiler: Path, device: int, conditions: list[str],
            counters: list[str], folder: Path, timeout: int, repeat: int, mode: str) -> list[dict]:
    folder.mkdir(parents=True, exist_ok=False)
    command = [profiler, "--pmc", ",".join(counters), "--output-format", "json", "--",
               binary, str(device), ";".join(conditions), folder / "times.csv", str(repeat)]
    status = run_logged(command, folder, folder / "profile.log", timeout)
    if status != 0:
        raise RuntimeError(f"rocprofv3 exited {status}; inspect {folder / 'profile.log'}")
    all_rows = parse_dispatches(folder, conditions, counters, mode, repeat)
    with (folder / "dispatch_records.csv").open("w", newline="", encoding="utf-8") as stream:
        fields = list(all_rows[0])
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(all_rows)
    measured = [row for row in all_rows if not row["flush_dispatch"]]
    return measured


def write_csv(path: Path, rows: list[dict]) -> None:
    if not rows:
        return
    fields = list(dict.fromkeys(key for row in rows for key in row))
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def summarize(out: Path, all_rows: list[dict], warnings: list[str]) -> None:
    grouped: dict[tuple, list[dict]] = {}
    for row in all_rows:
        key = (row["mode"], row["op"], row["mib"], row["repeat"])
        grouped.setdefault(key, []).append(row)
    per_run = []
    for (mode, op, mib, repeat), samples in sorted(grouped.items()):
        row = {"mode": mode, "op": op, "mib": mib, "repeat": repeat,
               "samples": len(samples),
               "logical_bytes": 0 if op == "C" else mib * 1024 * 1024,
               "median_unique_bytes": statistics.median(float(sample["unique_bytes"])
                                                          for sample in samples)}
        metric_keys = set.intersection(*(set(sample) for sample in samples)) - {
            "mode", "op", "mib", "repeat", "condition", "dispatch_index",
            "kernel_name", "flush_dispatch", "logical_bytes", "unique_bytes",
        }
        for key in sorted(metric_keys):
            row[key] = statistics.median(float(sample[key]) for sample in samples)
        logical_bytes = 0 if op == "C" else mib * 1024 * 1024
        if logical_bytes:
            for key in ("TCC_READ", "TCC_REQ", "TCC_BUSY", "TCC_HIT", "TCC_MISS"):
                if key in row:
                    row[key + "_per_MiB"] = row[key] / mib
        if "TCC_HIT" in row and "TCC_MISS" in row and row["TCC_HIT"] + row["TCC_MISS"] > 0:
            row["TCC_miss_fraction"] = row["TCC_MISS"] / (row["TCC_HIT"] + row["TCC_MISS"])
        per_run.append(row)
    write_csv(out / "run_medians.csv", per_run)

    lines = [
        f"Completed profile samples: {len(all_rows)} measured dispatches.",
        "Independent unit: a whole profiler execution (repeat); dispatches within it are repeated observations.",
        "traffic and cache are separate profiler executions of the same randomized workload schedule.",
        "Counters are sums across 32 exposed TCC instances; instance identity and undocumented semantics are not inferred.",
        "Every measured dispatch follows a separate 64 MiB cache-scrub kernel on a disjoint buffer.",
        "R=single-pass contiguous read; H=read with repeated reuse inside a 512 KiB region; W=contiguous store; A=one atomicAdd per distinct element; C=register-heavy compute with one output per block.",
        "For R/H/W/A, logical_bytes is the footprint scanned once. H unique_bytes is at most 512 KiB.",
        "C is a control for non-memory instruction activity, not a duration-matched workload.",
        "TCC_BUSY is reported as a raw summed event count. It is not converted to utilization or a fraction of time.",
        "The scrubber and counter collection may perturb timing; interpret within this fixed protocol and compare whole-run medians.",
    ]
    if warnings:
        lines.append("Profiler permission/context warnings observed:")
        lines.extend("  " + warning for warning in warnings)

    for mode, op, mib in sorted({(r["mode"], r["op"], r["mib"]) for r in per_run}):
        subset = [row for row in per_run if (row["mode"], row["op"], row["mib"]) == (mode, op, mib)]
        lines.append(f"{mode} op={op} working_set_MiB={mib} n_runs={len(subset)}")
        for key in ("hip_event_us", "profiler_dispatch_us", "TCC_READ", "TCC_REQ", "TCC_BUSY", "TCC_HIT", "TCC_MISS"):
            values = [float(row[key]) for row in subset if key in row]
            if values:
                lines.append(f"  {key}: median_run={statistics.median(values):.8g} range=[{min(values):.8g},{max(values):.8g}]")

    # Same-footprint read locality contrasts are paired by independent repeat.
    for mode in sorted({row["mode"] for row in per_run}):
        for mib in (1, 16, 64):
            stream = {row["repeat"]: row for row in per_run
                      if row["mode"] == mode and row["op"] == "R" and row["mib"] == mib}
            hot = {row["repeat"]: row for row in per_run
                   if row["mode"] == mode and row["op"] == "H" and row["mib"] == mib}
            reps = sorted(stream.keys() & hot.keys())
            if not reps:
                continue
            lines.append(f"paired_read_locality mode={mode} MiB={mib} n_runs={len(reps)} (H minus R)")
            for key in ("hip_event_us", "TCC_READ", "TCC_REQ", "TCC_BUSY", "TCC_HIT", "TCC_MISS"):
                if all(key in stream[repeat] and key in hot[repeat] for repeat in reps):
                    delta = [float(hot[r][key]) - float(stream[r][key]) for r in reps]
                    lines.append(f"  {key} median_paired_delta={statistics.median(delta):.8g} positive={sum(x > 0 for x in delta)}/{len(delta)}")
    (out / "analysis.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", type=int, default=0)
    parser.add_argument("--repeats", type=int, default=8,
                        help="independent whole-process repeats; default 8")
    parser.add_argument("--rounds", type=int, default=4,
                        help="randomized repeats of each behavior per process; default 4")
    parser.add_argument("--seed", type=int, default=20261214)
    parser.add_argument("--timeout", type=int, default=600)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--plan-only", action="store_true")
    args = parser.parse_args()
    if args.device < 0 or args.repeats < 2 or args.rounds < 1 or args.timeout < 30:
        parser.error("device >= 0, repeats >= 2, rounds >= 1, timeout >= 30 required")
    if os.name != "posix" and not args.plan_only:
        parser.error("Experiment execution requires the Linux ROCm server; --plan-only is platform-independent")
    total_per_profile = len(CONDITIONS) * args.rounds
    if args.plan_only:
        print(json.dumps({"device": args.device, "repeats": args.repeats,
                          "rounds": args.rounds, "conditions": CONDITIONS,
                          "profile_groups": PROFILE_GROUPS,
                          "profile_executions": args.repeats * len(PROFILE_GROUPS),
                          "measured_dispatches_per_execution": total_per_profile,
                          "total_measured_dispatches_per_group": args.repeats * total_per_profile,
                          "flush_dispatches_per_execution": total_per_profile}, indent=2))
        return 0

    out = args.out.resolve()
    if out == ROOT or ROOT not in out.parents:
        parser.error("--out must be a child of the repository")
    archive = Path(str(out) + ".tar.gz")
    if out.exists() and not args.resume:
        parser.error(f"output exists; choose a new directory or pass --resume: {out}")
    if archive.exists() and not args.resume:
        parser.error(f"archive exists; choose a new output name or pass --resume: {archive}")
    out.mkdir(parents=True, exist_ok=True)
    sources = [ROOT / "src" / "tcc_counter_semantics.cpp", Path(__file__).resolve()]
    config = {"device": args.device, "repeats": args.repeats, "rounds": args.rounds,
              "seed": args.seed, "timeout": args.timeout,
              "source_sha256": {str(path.relative_to(ROOT)): sha256(path) for path in sources},
              "git_commit": git_commit(), "groups": PROFILE_GROUPS}
    config_path = out / "config.json"
    if config_path.exists() and json.loads(config_path.read_text(encoding="utf-8")) != config:
        parser.error("resume config or source hash differs; use a new output path")
    write_json(config_path, config)

    rocm_bin = Path(os.environ.get("ROCM_ROOT", "/opt/rocm")) / "bin"
    hipcc = Path(os.environ.get("HIPCC", str(rocm_bin / "hipcc")))
    profiler = rocm_bin / "rocprofv3"
    binary = out / "tcc_counter_semantics_probe"
    warnings = []
    all_rows = []
    tasks = []
    for repeat in range(1, args.repeats + 1):
        conditions = make_conditions(args.rounds, args.seed, repeat)
        for group, counters in PROFILE_GROUPS:
            tasks.append({"id": f"{group}_r{repeat:02d}", "repeat": repeat,
                          "mode": group, "counters": counters,
                          "conditions": conditions})
    write_json(out / "plan.json", [{key: value for key, value in task.items()} for task in tasks])
    status = 1
    try:
        if not (out / "build_complete.json").exists():
            code = run_logged([hipcc, "-O2", "-std=c++17", sources[0], "-o", binary],
                              ROOT, out / "build.log", args.timeout)
            if code:
                raise RuntimeError(f"hipcc exited {code}; see {out / 'build.log'}")
            write_json(out / "build_complete.json", {"binary_sha256": sha256(binary)})
        if sha256(binary) != json.loads((out / "build_complete.json").read_text(encoding="utf-8"))["binary_sha256"]:
            raise RuntimeError("Built probe binary hash differs from build_complete.json")
        write_json(out / "environment.json", read_environment())

        # Require the three target metrics in one profile set. Cache counters are
        # a second, paired profile of the exact same schedule.
        preflight_conditions = ["R1", "W64", "A64", "C"]
        for group, counters in PROFILE_GROUPS:
            preflight_root = out / "preflight" / group
            if (preflight_root / "complete.json").exists():
                continue
            preflight = preflight_root / f"attempt_{time.time_ns()}"
            try:
                rows = profile(binary, profiler, args.device, preflight_conditions,
                               counters, preflight, args.timeout, 0, group)
                write_json(preflight_root / "complete.json", {"dispatches": len(rows),
                                                               "attempt": preflight.name})
            except Exception as exc:
                write_json(out / "preflight_failed.json", {"group": group, "error": str(exc)})
                raise
        write_json(out / "preflight_complete.json", {"groups": [name for name, _ in PROFILE_GROUPS]})

        for index, task in enumerate(tasks, 1):
            folder = out / task["id"]
            if (folder / "complete.json").exists():
                rows_path = folder / "rows.json"
                if rows_path.exists():
                    all_rows.extend(json.loads(rows_path.read_text(encoding="utf-8")))
                continue
            attempt = folder / f"attempt_{time.time_ns()}"
            print(f"[{index}/{len(tasks)}] {task['id']}: {len(task['conditions'])} target + flush dispatches", flush=True)
            try:
                rows = profile(binary, profiler, args.device, task["conditions"],
                               task["counters"], attempt, args.timeout,
                               task["repeat"], task["mode"])
                save_path = folder / "rows.json"
                folder.mkdir(parents=True, exist_ok=True)
                write_json(save_path, rows)
                warning_text = (attempt / "profile.log").read_text(encoding="utf-8", errors="replace")
                for marker in ("SYS_PERFMON", "not permitted", "permission denied", "lock failed"):
                    if marker.lower() in warning_text.lower():
                        warnings.append(f"{task['id']}: profiler log contains {marker}")
                write_json(folder / "complete.json", {"repeat": task["repeat"], "mode": task["mode"],
                                                       "measured_dispatches": len(rows), "attempt": attempt.name})
                all_rows.extend(rows)
            except Exception as exc:
                folder.mkdir(parents=True, exist_ok=True)
                write_json(folder / "failed.json", {"error": str(exc), "attempt": attempt.name})
                print(f"FAILED {task['id']}: {exc}", flush=True)

        warnings = sorted(set(warnings))
        for profile_log in out.rglob("profile.log"):
            log_text = profile_log.read_text(encoding="utf-8", errors="replace")
            for marker in ("SYS_PERFMON", "not permitted", "permission denied", "lock failed"):
                if marker.lower() in log_text.lower():
                    warnings.append(f"{profile_log.parent.relative_to(out)}: profiler log contains {marker}")
        warnings = sorted(set(warnings))
        write_csv(out / "all_dispatches.csv", all_rows)
        summarize(out, all_rows, warnings)
        failed = [task["id"] for task in tasks if not (out / task["id"] / "complete.json").exists()]
        write_json(out / "failed_tasks.json", failed)
        if not failed:
            write_json(out / "complete.json", {"tasks": len(tasks),
                                                "repeats": args.repeats,
                                                "rounds_per_condition": args.rounds,
                                                "measured_dispatches": args.repeats * total_per_profile * len(PROFILE_GROUPS)})
            status = 0
    except Exception as exc:
        write_json(out / "error.json", {"error": str(exc)})
        print(f"ERROR: {exc}", file=sys.stderr, flush=True)
    finally:
        temporary = Path(str(archive) + ".tmp")
        with tarfile.open(temporary, "w:gz") as stream:
            stream.add(out, arcname=out.name,
                       filter=lambda member: None if member.name.endswith("/tcc_counter_semantics_probe") else member)
        temporary.replace(archive)
    print(f"{'Complete' if status == 0 else 'Partial'}: {out}", flush=True)
    print(f"Archive: {archive}", flush=True)
    return status


if __name__ == "__main__":
    sys.exit(main())
