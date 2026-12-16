#!/usr/bin/env python3
"""Map MI210 TCC counter ordinals across address offsets and phases."""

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
PHASES = (0, 64, 128, 192)
CHUNKS = tuple(range(64))
CONDITIONS = [f"P{phase}_{chunk:02d}" for phase in PHASES for chunk in CHUNKS]
KERNEL_FOR_OP = {
    "F": "counter_scrub",
    "P": "counter_atomic_address",
    "A": "counter_atomic_address",
    "B": "counter_atomic_address",
    "C": "counter_atomic_address",
    "S": "counter_atomic_address_pair",
    "D": "counter_atomic_address_pair",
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


def make_conditions(rounds: int, seed: int, repeat: int,
                    conditions: list[str] | None = None) -> list[str]:
    conditions = CONDITIONS if conditions is None else conditions
    rng = random.Random(seed + repeat * 104729)
    result = []
    for _ in range(rounds):
        block = list(conditions)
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
        phase_bytes = int(timing["phase_bytes"])
        chunk_index = int(timing["chunk_index"])
        vectors = {}
        row = {
            "repeat": repeat, "mode": mode, "dispatch_index": index,
            "condition": condition, "op": op,
            "phase_bytes": phase_bytes,
            "chunk_index": chunk_index,
            "byte_offset": byte_offset,
            "byte_offset_b": int(timing.get("byte_offset_b", 0)),
            "word_offset": int(timing["word_offset"]),
            "device_address": int(timing["device_address"]),
            "device_address_b": int(timing.get("device_address_b", 0)),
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
    match = re.search(r"atomic_base=0x([0-9a-fA-F]+) allocation_bytes=(\d+)", allocation_log)
    if not match:
        raise ValueError("Could not read atomic allocation base address from profile.log")
    allocation = {
        "device_base_hex": "0x" + match.group(1),
        "device_base": int(match.group(1), 16),
        "allocation_bytes": int(match.group(2)),
    }
    (folder / "allocation.json").write_text(json.dumps(allocation, indent=2) + "\n", encoding="utf-8")
    measured = [row for row in all_rows if not row["flush_dispatch"]]
    for row in measured:
        row["device_base"] = allocation["device_base"]
    return measured


def write_csv(path: Path, rows: list[dict], fieldnames: list[str] | None = None) -> None:
    if not rows and fieldnames is None:
        return
    fields = fieldnames or list(dict.fromkeys(key for row in rows for key in row))
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def normalized(values: list[float]) -> list[float]:
    total = sum(values)
    return [value / total for value in values] if total > 0 else [0.0] * len(values)


def cosine(left: list[float], right: list[float]) -> float:
    denominator = math.sqrt(sum(value * value for value in left) *
                             sum(value * value for value in right))
    return sum(a * b for a, b in zip(left, right)) / denominator if denominator else 0.0


def summarize_pair_check(out: Path, per_run: list[dict], warnings: list[str],
                         expected_repeats: int) -> None:
    grouped = {(int(row["repeat"]), row["condition"]): row for row in per_run}
    complete_repeats = [repeat for repeat in range(1, expected_repeats + 1)
                        if all((repeat, condition) in grouped for condition in ("A", "B", "C", "S", "D"))]
    pair_rows = []
    condition_set = {"A", "B", "C", "S", "D"}
    counter_specs = ("TCC_REQ", "TCC_BUSY")
    for repeat in range(1, expected_repeats + 1):
        rows = {condition: grouped.get((repeat, condition)) for condition in condition_set}
        for pair_name, pair_condition, control_b in (("same_ordinal", "S", "B"),
                                                      ("different_ordinal", "D", "C")):
            pair = rows[pair_condition]
            left = rows["A"]
            right = rows[control_b]
            if pair is None or left is None or right is None:
                pair_rows.append({"repeat": repeat, "pair_type": pair_name,
                                  "condition": pair_condition, "status": "missing_condition"})
                continue
            for counter in counter_specs:
                vector_key = counter + "_instances"
                actual = [float(value) for value in pair[vector_key]]
                left_vector = [float(value) for value in left[vector_key]]
                right_vector = [float(value) for value in right[vector_key]]
                expected = [a + b for a, b in zip(left_vector, right_vector)]
                actual_total = sum(actual)
                expected_total = sum(expected)
                mapped_reference = {"A": 26, "B": 26, "C": 17}
                mapped_ordinals = sorted({mapped_reference["A"], mapped_reference[control_b]})
                control_winners = sorted({int(left[counter + "_dominant_ordinal"]),
                                          int(right[counter + "_dominant_ordinal"])})
                mapped_target_share = (sum(actual[index] for index in mapped_ordinals) / actual_total
                                       if actual_total else 0.0)
                control_winner_share = (sum(actual[index] for index in control_winners) / actual_total
                                        if actual_total else 0.0)
                winner = max(range(32), key=lambda index: actual[index])
                pair_rows.append({
                    "repeat": repeat, "pair_type": pair_name,
                    "condition": pair_condition, "counter": counter,
                    "status": "complete",
                    "mapped_ordinals_from_previous_address_map": ";".join(map(str, mapped_ordinals)),
                    "single_control_winner_ordinals": ";".join(map(str, control_winners)),
                    "single_A_ordinal": left[counter + "_dominant_ordinal"],
                    "single_B_or_C_ordinal": right[counter + "_dominant_ordinal"],
                    "single_A_matches_previous_map": int(left[counter + "_dominant_ordinal"]) == mapped_reference["A"],
                    "single_B_or_C_matches_previous_map": int(right[counter + "_dominant_ordinal"]) == mapped_reference[control_b],
                    "pair_dominant_ordinal": winner,
                    "pair_dominant_share": actual[winner] / actual_total if actual_total else 0.0,
                    "pair_share_on_previous_map_ordinal_set": mapped_target_share,
                    "pair_share_on_single_control_winner_set": control_winner_share,
                    "single_sum_vector_cosine": cosine(normalized(actual), normalized(expected)),
                    "pair_to_single_sum_total_ratio": actual_total / expected_total if expected_total else 0.0,
                    "pair_active_instances": sum(value > 0 for value in actual),
                    "pair_counter_total": actual_total,
                    "pair_dispatch_us": pair["profiler_dispatch_us"],
                    "single_A_dispatch_us": left["profiler_dispatch_us"],
                    "single_B_or_C_dispatch_us": right["profiler_dispatch_us"],
                    "single_A_winner_stability": left.get(counter + "_winner_stability_within_run"),
                    "single_B_or_C_winner_stability": right.get(counter + "_winner_stability_within_run"),
                })
    write_csv(out / "pair_comparison.csv", pair_rows)
    lines = [
        f"Complete profiler executions found: {len(complete_repeats)}/{expected_repeats}.",
        "Independent unit: one whole profiler execution; eight dispatches per condition are nested observations.",
        "A is offset 0; B is offset 8192 (same mapped ordinal as A); C is offset 256 (different mapped ordinal from A).",
        "S concurrently updates A+B; D concurrently updates A+C. Each pair launch performs 262144 atomics total, split evenly; each single-address control performs 131072 atomics.",
        "The two mapped ordinals are empirical profiler vector positions, not proven physical TCC identifiers.",
        "pair_comparison.csv reports both the previous full-dose address-map ordinals and the current half-dose single-control winners.",
        "The current single-address controls use half as many atomics as the previous address map; BUSY winners can differ at this lower dose, so do not use those winners to relabel the pair targets.",
        "pair_comparison.csv compares each simultaneous pair vector with the sum of its matched single-address vectors.",
    ]
    if warnings:
        lines.append("Profiler permission/context warnings observed:")
        lines.extend("  " + warning for warning in warnings)
    for pair_name in ("same_ordinal", "different_ordinal"):
        for counter in counter_specs:
            rows = [row for row in pair_rows if row.get("pair_type") == pair_name
                    and row.get("counter") == counter and row.get("status") == "complete"]
            if not rows:
                lines.append(f"{pair_name} {counter}: no complete runs")
                continue
            cosine_values = [float(row["single_sum_vector_cosine"]) for row in rows]
            target_values = [float(row["pair_share_on_previous_map_ordinal_set"]) for row in rows]
            control_values = [float(row["pair_share_on_single_control_winner_set"]) for row in rows]
            ratio_values = [float(row["pair_to_single_sum_total_ratio"]) for row in rows]
            lines.append(f"{pair_name} {counter}: n_runs={len(rows)} median_previous_map_target_share={statistics.median(target_values):.4f} median_current_control_winner_share={statistics.median(control_values):.4f} median_vector_cosine_to_single_sum={statistics.median(cosine_values):.4f} median_pair_to_single_sum_total_ratio={statistics.median(ratio_values):.4f}")
    for counter in counter_specs:
        for condition, mapped_ordinal in (("A", 26), ("B", 26), ("C", 17)):
            matched = sum(int(grouped[(repeat, condition)][counter + "_dominant_ordinal"]) == mapped_ordinal
                          for repeat in range(1, expected_repeats + 1)
                          if (repeat, condition) in grouped)
            lines.append(f"single_control_map_match counter={counter} condition={condition} mapped_ordinal={mapped_ordinal} matches={matched}/{expected_repeats}")
    same_times = {int(row["repeat"]): float(row["profiler_dispatch_us"])
                  for row in per_run if row["condition"] == "S"}
    diff_times = {int(row["repeat"]): float(row["profiler_dispatch_us"])
                  for row in per_run if row["condition"] == "D"}
    shared_repeats = sorted(set(same_times) & set(diff_times))
    deltas = [same_times[repeat] - diff_times[repeat] for repeat in shared_repeats]
    if deltas:
        lines.append(f"pair_latency_us same_ordinal_median={statistics.median([same_times[r] for r in shared_repeats]):.3f} different_ordinal_median={statistics.median([diff_times[r] for r in shared_repeats]):.3f} paired_delta_median={statistics.median(deltas):.3f} same_slower_runs={sum(delta > 0 for delta in deltas)}/{len(deltas)}")
    (out / "analysis.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")


def summarize(out: Path, all_rows: list[dict], warnings: list[str],
              candidate_map: bool = False, pair_check: bool = False,
              expected_repeats: int = 8) -> None:
    grouped: dict[tuple, list[dict]] = {}
    for row in all_rows:
        key = (row["mode"], row["repeat"], row["condition"])
        grouped.setdefault(key, []).append(row)
    per_run = []
    vector_rows = []
    for (mode, repeat, condition), samples in sorted(grouped.items()):
        first = samples[0]
        op = first["op"]
        phase_bytes = int(first["phase_bytes"])
        chunk_index = int(first["chunk_index"])
        row = {"mode": mode, "repeat": repeat, "condition": condition,
               "region": "phase_sweep", "phase_bytes": phase_bytes,
               "chunk_index": chunk_index, "byte_offset": first["byte_offset"],
               "word_offset": first["word_offset"], "device_base": first["device_base"],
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
                                    "region": row["region"], "phase_bytes": phase_bytes,
                                    "chunk_index": chunk_index,
                                    "byte_offset": first["byte_offset"],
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
            row[counter + "_winner_stability_within_run"] = stability
        per_run.append(row)
    write_csv(out / "run_summary.csv", [
        {key: value for key, value in row.items() if not isinstance(value, list)}
        for row in per_run])
    write_csv(out / "instance_vectors.csv", vector_rows)
    if pair_check:
        summarize_pair_check(out, per_run, warnings, expected_repeats)
        return
    mapping_rows = []
    for row in per_run:
        counter = ("TCC_BUSY" if candidate_map else
                   ("TCC_REQ" if row["mode"] == "traffic" else "TCC_HIT"))
        mapping_rows.append({
            "mode": row["mode"], "repeat": row["repeat"],
            "phase_bytes": row["phase_bytes"], "chunk_index": row["chunk_index"],
            "byte_offset": row["byte_offset"], "device_base": row["device_base"],
            "device_address": row["device_address"], "primary_counter": counter,
            "dominant_ordinal": row.get(counter + "_dominant_ordinal"),
            "dominant_share": row.get(counter + "_dominant_share"),
            "counter_total": row.get(counter),
            "active_instances": row.get(counter + "_active_instances"),
        })
    write_csv(out / "phase_mapping.csv", mapping_rows)

    lines = [
        f"Completed profile samples: {len(all_rows)} measured dispatches.",
        f"Independent unit: a whole profiler execution; {statistics.median([row['samples'] for row in per_run]) if per_run else 0:g} dispatches per address are nested observations.",
        ("This campaign profiles TCC_BUSY, TCC_REQ, and TCC_READ together in one traffic group."
         if candidate_map else "traffic and cache are separate profiler executions of the same randomized address schedule."),
        "Per-instance values are retained by ordinal. The JSON does not give a stable human-readable physical TCC label.",
        "Every measured dispatch follows a separate 64 MiB cache-scrub kernel on a disjoint buffer.",
        ("P0_{00..63} scans 64 candidate addresses separated by 256B (16KiB window)."
         if candidate_map else "P{0,64,128,192}_{00..63} scans four 64B phases across 64 chunks separated by 256B (16KiB window)."),
        "Each address receives 262144 atomicAdd operations per dispatch. Allocation base and device address are recorded.",
        "A dominant ordinal is a result-vector position within one profiler execution, not a proven physical TCC ID.",
        "TCC_BUSY is reported as a raw summed event count. It is not converted to utilization or a fraction of time.",
        "Primary durations use rocprofiler dispatch timestamps. Counter collection and the scrubber may perturb timing; compare whole-run medians.",
    ]
    if warnings:
        lines.append("Profiler permission/context warnings observed:")
        lines.extend("  " + warning for warning in warnings)

    observed_phases = sorted({int(row["phase_bytes"]) for row in per_run})
    for mode, repeat in sorted({(r["mode"], r["repeat"]) for r in per_run}):
        subset = [row for row in per_run if row["mode"] == mode and row["repeat"] == repeat]
        ordinal_counter = ("TCC_BUSY" if candidate_map else
                           ("TCC_REQ" if mode == "traffic" else "TCC_HIT"))
        ordinal_key = ordinal_counter + "_dominant_ordinal"
        share_key = ordinal_counter + "_dominant_share"
        by_phase = {phase: sorted((row for row in subset if row["phase_bytes"] == phase),
                                  key=lambda row: row["chunk_index"])
                    for phase in observed_phases}
        for phase, selected in by_phase.items():
            if selected:
                distinct = len({row[ordinal_key] for row in selected})
                share = statistics.median(row[share_key] for row in selected)
                mapping = ",".join(str(row[ordinal_key]) for row in selected)
                lines.append(f"phase_map mode={mode} counter={ordinal_counter} repeat={repeat} phase_bytes={phase} chunks={len(selected)} distinct_winners={distinct} median_dominant_share={share:.6f}")
                lines.append(f"  ordinals_by_chunk={mapping}")
        if 0 in by_phase:
            base = {row["chunk_index"]: row[ordinal_key] for row in by_phase[0]}
            expected_chunks = sorted(base)
            for phase in observed_phases:
                if phase == 0:
                    continue
                compare = {row["chunk_index"]: row[ordinal_key] for row in by_phase[phase]}
                shared = sum(base.get(chunk) == compare.get(chunk) for chunk in expected_chunks)
                lines.append(f"phase_match mode={mode} repeat={repeat} phase={phase}B matches_phase0={shared}/{len(expected_chunks)}")

    for mode in sorted({row["mode"] for row in per_run}):
        ordinal_counter = ("TCC_BUSY" if candidate_map else
                           ("TCC_REQ" if mode == "traffic" else "TCC_HIT"))
        ordinal_key = ordinal_counter + "_dominant_ordinal"
        stable = 0
        for phase in observed_phases:
            chunks = sorted({row["chunk_index"] for row in per_run
                             if row["mode"] == mode and row["phase_bytes"] == phase})
            for chunk in chunks:
                winners = [row[ordinal_key] for row in per_run
                           if row["mode"] == mode and row["phase_bytes"] == phase
                           and row["chunk_index"] == chunk]
                if len(winners) == expected_repeats and len(set(winners)) == 1:
                    stable += 1
        expected_pairs = sum(len({row["chunk_index"] for row in per_run
                                  if row["mode"] == mode and row["phase_bytes"] == phase})
                             for phase in observed_phases)
        lines.append(f"cross_run_stability mode={mode} stable_phase_chunk_pairs={stable}/{expected_pairs}")

    if candidate_map:
        # Treat each complete profiler execution as the independent unit. Select
        # one relative offset per stable BUSY ordinal; do not call the ordinal a
        # physical TCC number because ROCprofiler exposes only vector positions.
        by_offset: dict[tuple[int, int], list[dict]] = {}
        for row in per_run:
            if row["mode"] == "traffic":
                by_offset.setdefault((int(row["phase_bytes"]), int(row["chunk_index"])), []).append(row)
        candidate_rows = []
        stable_by_ordinal: dict[int, list[dict]] = {ordinal: [] for ordinal in range(32)}
        for (phase, chunk), samples in sorted(by_offset.items()):
            winners = [int(sample["TCC_BUSY_dominant_ordinal"]) for sample in samples]
            req_winners = [int(sample["TCC_REQ_dominant_ordinal"]) for sample in samples]
            winner_counts = {ordinal: winners.count(ordinal) for ordinal in set(winners)}
            stable_ordinal = next(iter(winner_counts)) if (
                len(samples) == expected_repeats and len(winner_counts) == 1
                and all(float(sample.get("TCC_BUSY", 0.0)) > 0 for sample in samples)) else None
            shares = [float(sample.get("TCC_BUSY_dominant_share", 0.0)) for sample in samples]
            totals = [float(sample.get("TCC_BUSY", 0.0)) for sample in samples]
            nested_stability = [float(sample.get("TCC_BUSY_winner_stability_within_run", 0.0))
                                for sample in samples]
            candidate = {
                "phase_bytes": phase, "chunk_index": chunk,
                "byte_offset": phase + chunk * 256,
                "device_address_by_repeat": ";".join(
                    f"r{int(sample['repeat']):02d}:0x{int(sample['device_address']):x}"
                    for sample in sorted(samples, key=lambda item: int(item["repeat"]))),
                "complete_repeats": len(samples), "expected_repeats": expected_repeats,
                "winner_ordinals_by_repeat": ";".join(str(value) for value in winners),
                "REQ_winner_ordinals_by_repeat": ";".join(str(value) for value in req_winners),
                "BUSY_REQ_winner_matches": sum(busy == req for busy, req in zip(winners, req_winners)),
                "stable_ordinal_all_repeats": stable_ordinal if stable_ordinal is not None else "",
                "median_BUSY_share": statistics.median(shares) if shares else 0.0,
                "min_BUSY_share": min(shares) if shares else 0.0,
                "median_BUSY_total": statistics.median(totals) if totals else 0.0,
                "median_REQ_share": statistics.median(
                    [float(sample.get("TCC_REQ_dominant_share", 0.0)) for sample in samples]) if samples else 0.0,
                "median_nested_winner_stability": statistics.median(nested_stability) if nested_stability else 0.0,
            }
            candidate_rows.append(candidate)
            if stable_ordinal is not None:
                stable_by_ordinal[stable_ordinal].append(candidate)
        write_csv(out / "busy_address_candidates.csv", candidate_rows)
        selected_rows = []
        for ordinal, choices in stable_by_ordinal.items():
            choices.sort(key=lambda item: (-float(item["median_BUSY_share"]),
                                           -float(item["median_BUSY_total"]),
                                           int(item["byte_offset"])))
            if choices:
                selected = choices[0]
                selected_rows.append({"instance_ordinal": ordinal,
                                      "byte_offset": selected["byte_offset"],
                                      "phase_bytes": selected["phase_bytes"],
                                      "chunk_index": selected["chunk_index"],
                                      "device_address_by_repeat": selected["device_address_by_repeat"],
                                      "winner_repeats": selected["complete_repeats"],
                                      "median_BUSY_share": selected["median_BUSY_share"],
                                      "min_BUSY_share": selected["min_BUSY_share"],
                                      "median_BUSY_total": selected["median_BUSY_total"],
                                      "median_nested_winner_stability": selected["median_nested_winner_stability"],
                                      "alternative_stable_offsets": len(choices)})
        write_csv(out / "busy_address_map.csv", selected_rows, [
            "instance_ordinal", "byte_offset", "phase_bytes", "chunk_index",
            "device_address_by_repeat", "winner_repeats", "median_BUSY_share",
            "min_BUSY_share", "median_BUSY_total", "median_nested_winner_stability",
            "alternative_stable_offsets"])
        lines.append(f"TCC_BUSY address-map candidates: stable ordinal coverage={len(selected_rows)}/32 across {expected_repeats} whole profiler executions.")
        lines.append("busy_address_candidates.csv lists every tested relative offset and compares BUSY winners with REQ winners; busy_address_map.csv selects the strongest stable BUSY offset for each observed ordinal.")
        lines.append("Offsets are relative to each HIP allocation base. The output-vector ordinal is provisional and is not proof of a physical TCC identity.")
    (out / "analysis.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", type=int, default=0)
    parser.add_argument("--repeats", type=int, default=8,
                        help="independent whole-process repeats; default 8")
    parser.add_argument("--rounds", type=int, default=4,
                        help="randomized repeats of each behavior per process; default 4")
    parser.add_argument("--seed", type=int, default=20261218)
    parser.add_argument("--timeout", type=int, default=600)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--plan-only", action="store_true")
    parser.add_argument("--analyze-only", action="store_true",
                        help="rebuild summaries and archive from completed task rows; do not compile or run HIP")
    parser.add_argument("--busy-address-map", action="store_true",
                        help="scan 64 offsets at 256B stride, profile TCC_BUSY per instance, and select stable relative-offset candidates")
    parser.add_argument("--busy-pair-check", action="store_true",
                        help="compare concurrent accesses to address pairs with the same or different mapped BUSY ordinal")
    args = parser.parse_args()
    if args.device < 0 or args.repeats < 2 or args.rounds < 1 or args.timeout < 30:
        parser.error("device >= 0, repeats >= 2, rounds >= 1, timeout >= 30 required")
    if os.name != "posix" and not args.plan_only and not args.analyze_only:
        parser.error("Experiment execution requires the Linux ROCm server; --plan-only is platform-independent")
    candidate_map = args.busy_address_map
    pair_check = args.busy_pair_check
    if candidate_map and pair_check:
        parser.error("--busy-address-map and --busy-pair-check are separate campaigns")
    conditions = (["A", "B", "C", "S", "D"] if pair_check else
                  ([f"P0_{chunk:02d}" for chunk in range(64)] if candidate_map else CONDITIONS))
    profile_groups = ([("traffic", ["TCC_READ", "TCC_REQ", "TCC_BUSY"])]
                      if candidate_map or pair_check else PROFILE_GROUPS)
    total_per_profile = len(conditions) * args.rounds
    if args.plan_only:
        print(json.dumps({"device": args.device, "repeats": args.repeats,
                          "campaign": ("busy_pair_check" if pair_check else
                                       ("busy_address_map" if candidate_map else "offset_phase_scan")),
                          "rounds": args.rounds, "conditions": conditions,
                          "profile_groups": profile_groups,
                          "profile_executions": args.repeats * len(profile_groups),
                          "measured_dispatches_per_execution": total_per_profile,
                          "total_measured_dispatches_per_group": args.repeats * total_per_profile,
                          "total_measured_dispatches": args.repeats * total_per_profile * len(profile_groups),
                          "flush_dispatches_per_execution": total_per_profile,
                          "pair_address_offsets": ({"A": 0, "B": 8192, "C": 256,
                                                    "same_ordinal_pair": [0, 8192],
                                                    "different_ordinal_pair": [0, 256]}
                                                   if pair_check else None)}, indent=2))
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
            config = json.loads((out / "config.json").read_text(encoding="utf-8"))
            summarize(out, all_rows, warnings,
                      candidate_map=config.get("campaign") == "busy_address_map",
                      pair_check=config.get("campaign") == "busy_pair_check",
                      expected_repeats=int(config.get("repeats", 8)))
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
                           filter=lambda member: None if member.name.endswith("/tcc_offset_phase_probe") else member)
            temporary.replace(archive)
        print(f"{'Analysis complete' if status == 0 else 'Analysis partial'}: {out}", flush=True)
        print(f"Archive: {archive}", flush=True)
        return status

    if out.exists() and not args.resume:
        parser.error(f"output exists; choose a new directory or pass --resume: {out}")
    if archive.exists() and not args.resume:
        parser.error(f"archive exists; choose a new output name or pass --resume: {archive}")
    out.mkdir(parents=True, exist_ok=True)
    sources = [ROOT / "src" / "tcc_offset_phase_probe.cpp", Path(__file__).resolve()]
    config = {"device": args.device, "repeats": args.repeats, "rounds": args.rounds,
              "seed": args.seed, "timeout": args.timeout,
              "source_sha256": {str(path.relative_to(ROOT)): sha256(path) for path in sources},
              "git_commit": git_commit(),
              "campaign": ("busy_pair_check" if pair_check else
                           ("busy_address_map" if candidate_map else "offset_phase_scan")),
              "groups": [[name, counters] for name, counters in profile_groups],
              "conditions": conditions,
              "phases": [0] if candidate_map or pair_check else list(PHASES),
              "chunks": list(range(64)) if candidate_map else ([0] if pair_check else list(CHUNKS)),
              "chunk_stride_bytes": 256, "window_bytes": 16 * 1024,
              "operations_per_dispatch": 1 << 18,
              "pair_probe": ({"address_A_offset": 0, "address_B_offset": 8192,
                              "address_C_offset": 256,
                              "single_accesses": 1 << 17,
                              "pair_accesses_total": 1 << 18,
                              "mapped_ordinals_from_busy_address_map": {"A": 26, "B": 26, "C": 17}}
                             if pair_check else None),
              "flush_buffer_bytes": 64 * 1024 * 1024,
              "allocation_bytes": 64 * 1024 * 1024}
    config_path = out / "config.json"
    if config_path.exists() and json.loads(config_path.read_text(encoding="utf-8")) != config:
        parser.error("resume config or source hash differs; use a new output path")
    write_json(config_path, config)

    rocm_bin = Path(os.environ.get("ROCM_ROOT", "/opt/rocm")) / "bin"
    hipcc = Path(os.environ.get("HIPCC", str(rocm_bin / "hipcc")))
    profiler = rocm_bin / "rocprofv3"
    binary = out / "tcc_offset_phase_probe"
    warnings = []
    all_rows = []
    tasks = []
    for repeat in range(1, args.repeats + 1):
        scheduled_conditions = make_conditions(args.rounds, args.seed, repeat, conditions)
        for group, counters in profile_groups:
            tasks.append({"id": f"{group}_r{repeat:02d}", "repeat": repeat,
                          "mode": group, "counters": counters,
                          "conditions": scheduled_conditions})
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
        preflight_conditions = conditions if pair_check else conditions[:4]
        for group, counters in profile_groups:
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
        write_json(out / "preflight_complete.json", {"groups": [name for name, _ in profile_groups]})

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
        summarize(out, all_rows, warnings, candidate_map=candidate_map,
                      pair_check=pair_check,
                      expected_repeats=args.repeats)
        failed = [task["id"] for task in tasks if not (out / task["id"] / "complete.json").exists()]
        write_json(out / "failed_tasks.json", failed)
        if not failed:
            write_json(out / "complete.json", {"tasks": len(tasks),
                                                "repeats": args.repeats,
                                                "rounds_per_condition": args.rounds,
                                                "measured_dispatches": args.repeats * total_per_profile * len(profile_groups)})
            status = 0
    except Exception as exc:
        write_json(out / "error.json", {"error": str(exc)})
        print(f"ERROR: {exc}", file=sys.stderr, flush=True)
    finally:
        temporary = Path(str(archive) + ".tmp")
        with tarfile.open(temporary, "w:gz") as stream:
            stream.add(out, arcname=out.name,
                       filter=lambda member: None if member.name.endswith("/tcc_offset_phase_probe") else member)
        temporary.replace(archive)
    print(f"{'Complete' if status == 0 else 'Partial'}: {out}", flush=True)
    print(f"Archive: {archive}", flush=True)
    return status


if __name__ == "__main__":
    sys.exit(main())
