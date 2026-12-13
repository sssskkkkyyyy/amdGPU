#!/usr/bin/env python3
"""Test whether higher address bits alter the MI210 TCC ordinal mapping."""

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
HIGH_OFFSETS = (0, 1 << 13, 1 << 14, 1 << 15,
                1 << 16, 1 << 17, 1 << 18, 1 << 19)
CHUNKS = tuple(range(32))
CONDITIONS = [f"H{group}_{chunk:02d}" for group in range(len(HIGH_OFFSETS))
              for chunk in CHUNKS]
KERNEL_FOR_OP = {
    "F": "counter_scrub",
    "H": "counter_atomic_address",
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
        info = event["dispatch_info"]
        start_ns = int(event["start_timestamp"])
        end_ns = int(event["end_timestamp"])
        if start_ns <= 0 or end_ns <= start_ns:
            raise ValueError(f"Invalid profiler timestamps at dispatch {index}")
        condition = timing["condition"]
        op = condition[0]
        byte_offset = int(timing["byte_offset"])
        high_group = int(timing["high_group"])
        address_xor_mask = int(timing["address_xor_mask"])
        chunk_index = int(timing["chunk_index"])
        vectors = {}
        row = {
            "repeat": repeat, "mode": mode, "dispatch_index": index,
            "condition": condition, "op": op,
            "high_group": high_group,
            "address_xor_mask": address_xor_mask,
            "chunk_index": chunk_index,
            "byte_offset": byte_offset,
            "word_offset": int(timing["word_offset"]),
            "device_address": int(timing["device_address"]),
            "atomic_operations": int(timing["atomic_operations"]),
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
            row[counter + "_instances"] = values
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
    allocation_log = (folder / "profile.log").read_text(encoding="utf-8", errors="replace")
    import re
    match = re.search(r"atomic_base=0x([0-9a-fA-F]+) anchor=0x([0-9a-fA-F]+) allocation_bytes=(\d+)", allocation_log)
    if not match:
        raise ValueError("Could not read atomic allocation base address from profile.log")
    allocation = {
        "device_base_hex": "0x" + match.group(1),
        "device_base": int(match.group(1), 16),
        "anchor_hex": "0x" + match.group(2),
        "anchor_address": int(match.group(2), 16),
        "allocation_bytes": int(match.group(3)),
    }
    (folder / "allocation.json").write_text(json.dumps(allocation, indent=2) + "\n", encoding="utf-8")
    measured = [row for row in all_rows if not row["flush_dispatch"]]
    for row in measured:
        row["device_base"] = allocation["device_base"]
        row["anchor_address"] = allocation["anchor_address"]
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
        key = (row["mode"], row["repeat"], row["condition"])
        grouped.setdefault(key, []).append(row)
    per_run = []
    vector_rows = []
    for (mode, repeat, condition), samples in sorted(grouped.items()):
        first = samples[0]
        high_group = int(first["high_group"])
        address_xor_mask = int(first["address_xor_mask"])
        chunk_index = int(first["chunk_index"])
        row = {"mode": mode, "repeat": repeat, "condition": condition,
               "high_group": high_group, "address_xor_mask": address_xor_mask,
               "chunk_index": chunk_index, "byte_offset": first["byte_offset"],
               "word_offset": first["word_offset"], "device_base": first["device_base"],
               "anchor_address": first["anchor_address"],
               "device_address": first["device_address"],
               "atomic_operations_per_dispatch": first["atomic_operations"],
               "samples": len(samples)}
        for key in ("profiler_dispatch_us", "TCC_READ", "TCC_REQ", "TCC_BUSY", "TCC_HIT", "TCC_MISS"):
            values = [float(sample[key]) for sample in samples if key in sample]
            if values:
                row[key] = statistics.median(values)
        for counter in ("TCC_READ", "TCC_REQ", "TCC_BUSY", "TCC_HIT", "TCC_MISS"):
            vector_key = counter + "_instances"
            if not all(vector_key in sample for sample in samples):
                continue
            vector = [sum(float(sample[vector_key][i]) for sample in samples) for i in range(32)]
            row[vector_key] = vector
            total = sum(vector)
            dominant = max(range(32), key=lambda i: vector[i])
            winners = [max(range(32), key=lambda i: float(sample[vector_key][i])) for sample in samples]
            stability = max(winners.count(i) for i in set(winners)) / len(winners)
            if counter in ("TCC_REQ", "TCC_HIT", "TCC_MISS", "TCC_BUSY"):
                vector_rows.extend({"mode": mode, "repeat": repeat, "condition": condition,
                                    "high_group": high_group,
                                    "address_xor_mask": address_xor_mask,
                                    "chunk_index": chunk_index,
                                    "byte_offset": first["byte_offset"],
                                    "anchor_address": first["anchor_address"],
                                    "device_base": first["device_base"],
                                    "instance_ordinal": i, "counter": counter,
                                    "value_sum_within_process": vector[i],
                                    "share_of_counter_total": vector[i] / total if total else 0.0,
                                    "dominant_ordinal": dominant,
                                    "winner_stability_within_run": stability}
                                   for i in range(32))
            row[counter + "_dominant_ordinal"] = dominant
            row[counter + "_dominant_share"] = vector[dominant] / total if total else 0.0
            row[counter + "_active_instances"] = sum(value > 0 for value in vector)
        per_run.append(row)
    write_csv(out / "run_summary.csv", [
        {key: value for key, value in row.items() if not isinstance(value, list)}
        for row in per_run])
    write_csv(out / "instance_vectors.csv", vector_rows)
    mapping_rows = []
    for row in per_run:
        counter = "TCC_REQ" if row["mode"] == "traffic" else "TCC_HIT"
        mapping_rows.append({
            "mode": row["mode"], "repeat": row["repeat"],
            "high_group": row["high_group"],
            "address_xor_mask": row["address_xor_mask"],
            "chunk_index": row["chunk_index"],
            "byte_offset": row["byte_offset"], "device_base": row["device_base"],
            "anchor_address": row["anchor_address"],
            "device_address": row["device_address"], "primary_counter": counter,
            "dominant_ordinal": row.get(counter + "_dominant_ordinal"),
            "dominant_share": row.get(counter + "_dominant_share"),
            "counter_total": row.get(counter),
            "active_instances": row.get(counter + "_active_instances"),
        })
    write_csv(out / "highbit_mapping.csv", mapping_rows)

    lines = [
        f"Completed profile samples: {len(all_rows)} measured dispatches.",
        "Independent unit: a whole profiler execution; four dispatches per address are nested observations.",
        "traffic and cache are separate profiler executions of the same randomized address schedule.",
        "Per-instance values are retained by ordinal. The JSON does not give a stable human-readable physical TCC label.",
        "Every measured dispatch follows a separate 64 MiB cache-scrub kernel on a disjoint buffer.",
        "H{0..7}_{00..31} uses a 1 MiB-aligned interior anchor and 32 chunks spaced 256B apart.",
        "H0 is the baseline. H1..H7 XOR exactly one device-address bit (bits 13..19), preserving bits 0..12.",
        "Each address receives 262144 atomicAdd operations per dispatch. Allocation base and device address are recorded.",
        "A dominant ordinal is a result-vector position within one profiler execution, not a proven physical TCC ID.",
        "TCC_BUSY is reported as a raw summed event count. It is not converted to utilization or a fraction of time.",
        "Primary durations use rocprofiler dispatch timestamps. Counter collection and the scrubber may perturb timing; compare whole-run medians.",
    ]
    if warnings:
        lines.append("Profiler permission/context warnings observed:")
        lines.extend("  " + warning for warning in warnings)

    for mode, repeat in sorted({(r["mode"], r["repeat"]) for r in per_run}):
        subset = [row for row in per_run if row["mode"] == mode and row["repeat"] == repeat]
        ordinal_counter = "TCC_REQ" if mode == "traffic" else "TCC_HIT"
        ordinal_key = ordinal_counter + "_dominant_ordinal"
        share_key = ordinal_counter + "_dominant_share"
        by_group = {group: sorted((row for row in subset if row["high_group"] == group),
                                  key=lambda row: row["chunk_index"])
                    for group in range(len(HIGH_OFFSETS))}
        baseline = {row["chunk_index"]: row[ordinal_key] for row in by_group[0]}
        for group, selected in by_group.items():
            if not selected:
                continue
            distinct = len({row[ordinal_key] for row in selected})
            share = statistics.median(row[share_key] for row in selected)
            mapping = ",".join(str(row[ordinal_key]) for row in selected)
            matches = sum(baseline.get(row["chunk_index"]) == row[ordinal_key]
                          for row in selected)
            bit_label = "baseline" if group == 0 else str(12 + group)
            lines.append(f"highbit_map mode={mode} counter={ordinal_counter} repeat={repeat} group=H{group} toggled_bit={bit_label} chunks={len(selected)} distinct_winners={distinct} median_dominant_share={share:.6f} matches_H0={matches}/32")
            lines.append(f"  ordinals_by_chunk={mapping}")

    for mode in sorted({row["mode"] for row in per_run}):
        ordinal_counter = "TCC_REQ" if mode == "traffic" else "TCC_HIT"
        ordinal_key = ordinal_counter + "_dominant_ordinal"
        stable = 0
        compared = 0
        for group in range(len(HIGH_OFFSETS)):
            for chunk in CHUNKS:
                winners = [row[ordinal_key] for row in per_run
                           if row["mode"] == mode and row["high_group"] == group
                           and row["chunk_index"] == chunk]
                if len(winners) == 8:
                    compared += 1
                    if len(set(winners)) == 1:
                        stable += 1
        lines.append(f"cross_process_stability mode={mode} stable_group_chunk_pairs={stable}/{compared}")
    (out / "analysis.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", type=int, default=0)
    parser.add_argument("--repeats", type=int, default=8,
                        help="independent whole-process repeats; default 8")
    parser.add_argument("--rounds", type=int, default=4,
                        help="randomized repeats of each behavior per process; default 4")
    parser.add_argument("--seed", type=int, default=20261220)
    parser.add_argument("--timeout", type=int, default=1200)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--plan-only", action="store_true")
    parser.add_argument("--analyze-only", action="store_true",
                        help="rebuild summaries and archive from completed task rows; do not compile or run HIP")
    args = parser.parse_args()
    if args.device < 0 or args.repeats < 2 or args.rounds < 1 or args.timeout < 30:
        parser.error("device >= 0, repeats >= 2, rounds >= 1, timeout >= 30 required")
    if os.name != "posix" and not args.plan_only and not args.analyze_only:
        parser.error("Experiment execution requires the Linux ROCm server; --plan-only is platform-independent")
    total_per_profile = len(CONDITIONS) * args.rounds
    if args.plan_only:
        print(json.dumps({"device": args.device, "repeats": args.repeats,
                          "rounds": args.rounds, "conditions": CONDITIONS,
                          "profile_groups": PROFILE_GROUPS,
                          "profile_executions": args.repeats * len(PROFILE_GROUPS),
                          "measured_dispatches_per_execution": total_per_profile,
                          "total_measured_dispatches_per_group": args.repeats * total_per_profile,
                          "total_measured_dispatches": args.repeats * total_per_profile * len(PROFILE_GROUPS),
                          "flush_dispatches_per_execution": total_per_profile}, indent=2))
        return 0

    out = args.out.resolve()
    if out == ROOT or ROOT not in out.parents:
        parser.error("--out must be a child of the repository")
    archive = Path(str(out) + ".tar.gz")
    if args.analyze_only:
        if not out.is_dir() or not (out / "plan.json").exists():
            parser.error(f"analysis input must be an existing campaign directory with plan.json: {out}")
        status = 1
        try:
            tasks = json.loads((out / "plan.json").read_text(encoding="utf-8"))
            all_rows = []
            failed = []
            for task in tasks:
                folder = out / task["id"]
                rows_path = folder / "rows.json"
                if not (folder / "complete.json").exists() or not rows_path.exists():
                    failed.append(task["id"])
                    continue
                all_rows.extend(json.loads(rows_path.read_text(encoding="utf-8")))

            warnings = []
            for profile_log in out.rglob("profile.log"):
                log_text = profile_log.read_text(encoding="utf-8", errors="replace")
                for marker in ("SYS_PERFMON", "not permitted", "permission denied", "lock failed"):
                    if marker.lower() in log_text.lower():
                        warnings.append(f"{profile_log.parent.relative_to(out)}: profiler log contains {marker}")
            warnings = sorted(set(warnings))
            write_csv(out / "all_dispatches.csv", all_rows)
            summarize(out, all_rows, warnings)
            write_json(out / "failed_tasks.json", failed)
            if failed:
                (out / "complete.json").unlink(missing_ok=True)
            else:
                config = json.loads((out / "config.json").read_text(encoding="utf-8"))
                write_json(out / "complete.json", {
                    "tasks": len(tasks), "repeats": config["repeats"],
                    "rounds_per_condition": config["rounds"],
                    "measured_dispatches": len(all_rows),
                    "analysis_rebuilt_from_saved_rows": True,
                })
                (out / "error.json").unlink(missing_ok=True)
                status = 0
        except Exception as exc:
            write_json(out / "error.json", {"error": str(exc)})
            print(f"ANALYSIS_ERROR: {exc}", file=sys.stderr, flush=True)
        finally:
            temporary = Path(str(archive) + ".tmp")
            with tarfile.open(temporary, "w:gz") as stream:
                stream.add(out, arcname=out.name,
                           filter=lambda member: None if member.name.endswith("/tcc_offset_highbit_probe") else member)
            temporary.replace(archive)
        print(f"{'Analysis complete' if status == 0 else 'Analysis partial'}: {out}", flush=True)
        print(f"Archive: {archive}", flush=True)
        return status

    if out.exists() and not args.resume:
        parser.error(f"output exists; choose a new directory or pass --resume: {out}")
    if archive.exists() and not args.resume:
        parser.error(f"archive exists; choose a new output name or pass --resume: {archive}")
    out.mkdir(parents=True, exist_ok=True)
    sources = [ROOT / "src" / "tcc_offset_highbit_probe.cpp", Path(__file__).resolve()]
    config = {"device": args.device, "repeats": args.repeats, "rounds": args.rounds,
              "seed": args.seed, "timeout": args.timeout,
              "source_sha256": {str(path.relative_to(ROOT)): sha256(path) for path in sources},
              "git_commit": git_commit(),
              "groups": [[name, counters] for name, counters in PROFILE_GROUPS],
              "conditions": CONDITIONS, "address_xor_masks": list(HIGH_OFFSETS),
              "toggled_address_bits": list(range(13, 20)), "chunks": list(CHUNKS),
              "chunk_stride_bytes": 256, "preserved_low_address_bits": 13,
              "operations_per_dispatch": 1 << 18,
              "flush_buffer_bytes": 64 * 1024 * 1024,
              "allocation_bytes": 64 * 1024 * 1024}
    config_path = out / "config.json"
    if config_path.exists() and json.loads(config_path.read_text(encoding="utf-8")) != config:
        parser.error("resume config or source hash differs; use a new output path")
    write_json(config_path, config)

    rocm_bin = Path(os.environ.get("ROCM_ROOT", "/opt/rocm")) / "bin"
    hipcc = Path(os.environ.get("HIPCC", str(rocm_bin / "hipcc")))
    profiler = rocm_bin / "rocprofv3"
    binary = out / "tcc_offset_highbit_probe"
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
        preflight_conditions = ["H0_00", "H1_00", "H2_00", "H4_00"]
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
            print(f"[{index}/{len(tasks)}] {task['id']}: {len(task['conditions'])} target + {len(task['conditions'])} scrub dispatches", flush=True)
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
                       filter=lambda member: None if member.name.endswith("/tcc_offset_highbit_probe") else member)
        temporary.replace(archive)
    print(f"{'Complete' if status == 0 else 'Partial'}: {out}", flush=True)
    print(f"Archive: {archive}", flush=True)
    return status


if __name__ == "__main__":
    sys.exit(main())
