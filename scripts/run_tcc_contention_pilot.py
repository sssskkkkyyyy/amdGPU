#!/usr/bin/env python3
"""Small MI210 pilot: compare predicted same/different TCC ordinal contention."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import random
import re
import socket
import statistics
import subprocess
import sys
import tarfile
import time
from pathlib import Path

try:
    import fcntl
except ImportError:  # Keep plan-only mode usable from Windows.
    fcntl = None

COUNTERS = ("TCC_READ", "TCC_REQ", "TCC_BUSY")
BITS = (16, 17, 18, 19, 20)
ALLOCATION_BYTES = 4 * 1024 * 1024
SLOTS = 16
SLOT_SECONDS = 0.5
GUARD_SECONDS = 0.05


def write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def pointer_from_log(path: Path, label: str) -> str | None:
    try:
        match = re.search(rf"{re.escape(label)}=(0x[0-9a-fA-F]+)",
                          path.read_text(encoding="utf-8", errors="replace"))
        return match.group(1) if match else None
    except OSError:
        return None


def pointer_aligned_2mib(pointer: str | None) -> bool | None:
    return int(pointer, 16) % (2 * 1024 * 1024) == 0 if pointer else None


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def git_commit(root: Path) -> str:
    try:
        return subprocess.check_output(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            text=True, stderr=subprocess.DEVNULL,
        ).strip()
    except Exception:
        return "unknown"


def make_archive(out_dir: Path) -> Path:
    archive = out_dir.with_suffix(".tar.gz")
    temporary = archive.with_suffix(archive.suffix + ".tmp")
    with tarfile.open(temporary, "w:gz") as tf:
        tf.add(out_dir, arcname=out_dir.name)
    temporary.replace(archive)
    return archive


def read_ordinal_maps(path: Path) -> dict[int, tuple[int, ...]]:
    mappings: dict[int, dict[int, int]] = {}
    with path.open(newline="", encoding="utf-8") as stream:
        for row in csv.DictReader(stream):
            bit = int(row["bit"])
            if bit in BITS:
                mappings.setdefault(bit, {})[int(row["baseline_ordinal"])] = int(
                    row["predicted_flipped_ordinal"]
                )
    result = {}
    for bit in BITS:
        values = mappings.get(bit, {})
        if set(values) != set(range(32)):
            raise ValueError(f"frozen ordinal map is incomplete for bit {bit}")
        result[bit] = tuple(values[index] for index in range(32))
    return result


def apply_mask(ordinal: int, mask: int,
               maps: dict[int, tuple[int, ...]]) -> int:
    value = ordinal
    for index, bit in enumerate(BITS):
        if mask & (1 << index):
            value = maps[bit][value]
    return value


def mask_for_target(source: int, target: int,
                    maps: dict[int, tuple[int, ...]]) -> int:
    matches = [mask for mask in range(32)
               if apply_mask(source, mask, maps) == target]
    if len(matches) != 1:
        raise ValueError(
            f"ordinal {source} reaches target {target} through {len(matches)} masks; "
            "frozen maps do not define the expected unique 32-state action"
        )
    return matches[0]


def address_set(target: int, page: int,
                maps: dict[int, tuple[int, ...]],
                baseline_ordinals: dict[int, int]) -> list[int]:
    offsets: list[int] = []
    for residue_index in range(32):
        residue = residue_index * 256
        source_ordinal = baseline_ordinals[residue_index]
        mask = mask_for_target(source_ordinal, target, maps)
        high = sum(1 << bit for index, bit in enumerate(BITS)
                   if mask & (1 << index))
        # Bit 13 is the validated near-identity control. Use different 8 KiB
        # pages for probe and victim to guarantee they never share cache lines.
        for sector in range(4):
            offsets.append(residue + page * 8192 + sector * 64 + high)
    if len(offsets) != 128 or len(offsets) != len(set(offsets)):
        raise ValueError("address generator did not produce 128 unique cache lines")
    if max(offsets) + 4 > ALLOCATION_BYTES:
        raise ValueError("generated address lies outside the pilot allocation")
    return offsets


def write_offsets(path: Path, values: list[int]) -> None:
    path.write_text("".join(f"{value}\n" for value in values), encoding="utf-8")


def write_calibration_plan(path: Path,
                           groups: dict[str, list[int]], seed: int,
                           repeats: int = 1) -> list[dict]:
    rng = random.Random(seed)
    rows = []
    for name, offsets in groups.items():
        for repeat in range(1, repeats + 1):
            pair = [
                {"group": name, "condition": "read", "offsets": offsets,
                 "repeat": repeat},
                {"group": name, "condition": "control", "offsets": offsets,
                 "repeat": repeat},
            ]
            rng.shuffle(pair)
            rows.extend(pair)
    rng.shuffle(rows)
    for seq, row in enumerate(rows, 1):
        row["seq"] = seq
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(
            stream, fieldnames=("seq", "group", "repeat", "condition", "offsets"),
            lineterminator="\n",
        )
        writer.writeheader()
        for row in rows:
            writer.writerow({
                "seq": row["seq"], "group": row["group"],
                "repeat": row.get("repeat", 1),
                "condition": row["condition"],
                "offsets": ";".join(map(str, row["offsets"])),
            })
    return rows


def parse_counter_json(result_path: Path, planned_rows: list[dict]) -> list[dict]:
    root = json.loads(result_path.read_text(encoding="utf-8"))["rocprofiler-sdk-tool"][0]
    agents = {item["id"]["handle"]: item for item in root.get("agents", [])}
    gpu_handles = {
        handle for handle, item in agents.items()
        if "MI210" in item.get("product_name", "")
        or item.get("name", "").startswith("gfx90a")
    }
    counter_names = {
        (item["agent_id"]["handle"], item["id"]["handle"]): item["name"]
        for item in root.get("counters", [])
        if item.get("agent_id", {}).get("handle") in gpu_handles
    }
    symbols = {item["kernel_id"]: item for item in root.get("kernel_symbols", [])}
    target_ids = {
        kernel_id for kernel_id, item in symbols.items()
        if "tcc_calibration_kernel" in
        (item.get("demangled_kernel_name", "") + item.get("kernel_name", ""))
    }
    callbacks = []
    for callback in root.get("callback_records", {}).get("counter_collection", []):
        dispatch = callback["dispatch_data"]["dispatch_info"]
        if dispatch["kernel_id"] in target_ids:
            callbacks.append((callback, dispatch))
    callbacks.sort(key=lambda pair: pair[1]["dispatch_id"])
    if len(callbacks) != len(planned_rows):
        raise RuntimeError(
            f"profiler returned {len(callbacks)} calibration dispatches; "
            f"expected {len(planned_rows)}"
        )
    if set(counter_names.values()).isdisjoint(COUNTERS):
        raise RuntimeError("none of the requested TCC counters appeared in profiler JSON")
    records = []
    for (callback, dispatch), plan in zip(callbacks, planned_rows):
        values = {name: [None] * 32 for name in COUNTERS}
        counts = {name: 0 for name in COUNTERS}
        for record in callback.get("records", []):
            name = counter_names.get(
                (dispatch["agent_id"]["handle"], record["counter_id"]["handle"])
            )
            if name in values:
                index = counts[name]
                if index >= 32:
                    raise RuntimeError(f"dispatch {plan['seq']} returned >32 {name} values")
                values[name][index] = float(record["value"])
                counts[name] += 1
        if any(counts[name] != 32 for name in COUNTERS):
            raise RuntimeError(
                f"dispatch {plan['seq']} counter dimensions are {counts}; expected 32 each"
            )
        records.append({**plan, "values": values})
    return records


def write_schedule(path: Path, seed: int) -> None:
    rng = random.Random(seed)
    states = [0] * (SLOTS // 2) + [1] * (SLOTS // 2)
    rng.shuffle(states)
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(("begin", "end", "label", "active"))
        for index, active in enumerate(states):
            writer.writerow((f"{index * SLOT_SECONDS:.3f}",
                             f"{(index + 1) * SLOT_SECONDS:.3f}",
                             active, active))


def write_offsets_for_groups(run_dir: Path,
                             maps: dict[int, tuple[int, ...]],
                             baseline_ordinals: dict[int, int],
                             role_reversal: bool = False) -> dict[str, list[int]]:
    if role_reversal:
        groups = {
            "probe_ordinal0": address_set(0, 0, maps, baseline_ordinals),
            "probe_ordinal1": address_set(1, 0, maps, baseline_ordinals),
            "victim_ordinal0": address_set(0, 1, maps, baseline_ordinals),
            "victim_ordinal1": address_set(1, 1, maps, baseline_ordinals),
        }
    else:
        groups = {
            "probe_same": address_set(0, 0, maps, baseline_ordinals),
            "victim_same": address_set(0, 1, maps, baseline_ordinals),
            "victim_different": address_set(1, 1, maps, baseline_ordinals),
        }
    for name, offsets in groups.items():
        write_offsets(run_dir / f"{name}.offsets", offsets)
    return groups


def summarize_counter_profiles(records: list[dict]) -> list[dict]:
    by_group: dict[str, dict[str, list[float]]] = {}
    for row in records:
        name = row["group"]
        if name not in by_group:
            by_group[name] = {condition: [0.0] * 32 for condition in ("read", "control")}
        for counter in COUNTERS:
            if counter != "TCC_READ":
                continue
            for ordinal, value in enumerate(row["values"][counter]):
                by_group[name][row["condition"]][ordinal] += value
    results = []
    for name, pair in by_group.items():
        delta = [max(0.0, read - control)
                 for read, control in zip(pair["read"], pair["control"])]
        total = sum(delta)
        dominant = max(range(32), key=delta.__getitem__)
        share = delta[dominant] / total if total else 0.0
        results.append({
            "group": name, "dominant_ordinal": dominant,
            "dominant_share": share, "positive_delta_total": total,
            "ordinal_profile": delta,
        })
    return results


def write_probe_trial_schedule(trial_dir: Path, seed: int) -> None:
    write_schedule(trial_dir / "schedule.csv", seed)


def launch_role(binary: Path, args: list[str], log_path: Path,
                cwd: Path) -> subprocess.Popen:
    log = log_path.open("w", encoding="utf-8")
    process = subprocess.Popen([str(binary), *args], cwd=cwd,
                               stdout=log, stderr=subprocess.STDOUT)
    process._pilot_log = log  # type: ignore[attr-defined]
    return process


def close_role(process: subprocess.Popen) -> int:
    code = process.wait()
    process._pilot_log.close()  # type: ignore[attr-defined]
    return code


def wait_for_file(path: Path, process: subprocess.Popen, timeout: float = 60) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if path.exists():
            return
        if process.poll() is not None:
            raise RuntimeError(f"process exited {process.returncode} before {path.name}; see its log")
        time.sleep(0.05)
    raise RuntimeError(f"timed out waiting for {path}")


def run_profile(rocprofv3: Path, binary: Path, device: int,
                patterns_path: Path, handle_path: Path,
                profile_dir: Path) -> tuple[list[dict], int]:
    profile_dir.mkdir(parents=True, exist_ok=True)
    command = [str(rocprofv3), "--pmc", ",".join(COUNTERS),
               "--output-format", "json", "--", str(binary),
               "--role", "calibrate", "--device", str(device),
               "--handle-file", str(handle_path),
               "--patterns-file", str(patterns_path)]
    write_json(profile_dir.parent / "profile_command.json", {"argv": command})
    with (profile_dir.parent / "profile.log").open("w", encoding="utf-8") as log:
        result = subprocess.run(command, cwd=profile_dir, stdout=log,
                                stderr=subprocess.STDOUT)
    json_files = sorted(profile_dir.rglob("*_results.json"))
    if result.returncode != 0 or len(json_files) != 1:
        raise RuntimeError(
            f"rocprof exit={result.returncode}, result JSON count={len(json_files)}; "
            f"see {profile_dir.parent / 'profile.log'}"
        )
    with patterns_path.open(newline="", encoding="utf-8") as stream:
        planned = list(csv.DictReader(stream))
    for row in planned:
        row["seq"] = int(row["seq"])
        row["repeat"] = int(row["repeat"])
        row["offsets"] = [int(value) for value in row["offsets"].split(";")]
    records = parse_counter_json(json_files[0], planned)
    return records, result.returncode


def write_rows(path: Path, rows: list[dict], fields: tuple[str, ...]) -> None:
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields, extrasaction="ignore",
                                lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def run_trial(binary: Path, device: int, handle_path: Path, trial_dir: Path,
              probe_offsets: Path, victim_offsets: Path | None,
              mode: str, seed: int,
              victim_handle_path: Path | None = None) -> dict:
    trial_dir.mkdir(parents=True, exist_ok=True)
    schedule_path = trial_dir / "schedule.csv"
    start_path = trial_dir / "start.txt"
    probe_ready = trial_dir / "probe.ready"
    victim_ready = trial_dir / "victim.ready"
    write_probe_trial_schedule(trial_dir, seed)
    for stale in (start_path, probe_ready, victim_ready):
        stale.unlink(missing_ok=True)
    probe_args = [
        "--role", "probe", "--device", str(device),
        "--handle-file", str(handle_path),
        "--offsets-file", str(probe_offsets),
        "--schedule", str(schedule_path), "--ready-file", str(probe_ready),
        "--start-file", str(start_path), "--output", str(trial_dir / "probe.csv"),
        "--seed", str(seed), "--sample-period-ms", "2",
        "--guard-seconds", str(GUARD_SECONDS),
    ]
    victim_args = [
        "--role", "victim", "--device", str(device), "--mode", mode,
        "--handle-file", str(victim_handle_path or handle_path),
        "--schedule", str(schedule_path),
        "--ready-file", str(victim_ready), "--start-file", str(start_path),
        "--output", str(trial_dir / "victim.csv"),
    ]
    if victim_offsets is not None:
        victim_args.extend(["--offsets-file", str(victim_offsets)])
    probe = victim = None
    try:
        probe = launch_role(binary, probe_args, trial_dir / "probe.log", trial_dir)
        victim = launch_role(binary, victim_args, trial_dir / "victim.log", trial_dir)
        wait_for_file(probe_ready, probe)
        wait_for_file(victim_ready, victim)
        start_at = time.time() + 3.0
        temporary = start_path.with_suffix(".tmp")
        temporary.write_text(f"{start_at:.9f}\n", encoding="utf-8")
        temporary.replace(start_path)
        deadline = start_at + SLOTS * SLOT_SECONDS + 45
        while time.time() < deadline:
            if probe.poll() is not None and victim.poll() is not None:
                break
            if (probe.poll() not in (None, 0)) or (victim.poll() not in (None, 0)):
                break
            time.sleep(0.1)
        if probe.poll() is None or victim.poll() is None:
            raise RuntimeError(f"trial {trial_dir.name} exceeded its timeout")
        probe_code = close_role(probe)
        victim_code = close_role(victim)
        host_wall_elapsed_s = time.time() - start_at
        probe = victim = None
        if probe_code != 0 or victim_code != 0:
            raise RuntimeError(
                f"trial {trial_dir.name} failed (probe={probe_code}, victim={victim_code}); "
                "inspect role logs"
            )
        with (trial_dir / "probe.csv").open(newline="", encoding="utf-8") as stream:
            probe_rows = list(csv.DictReader(stream))
        active = [float(row["elapsed_us"]) for row in probe_rows
                  if int(row["active"]) == 1]
        idle = [float(row["elapsed_us"]) for row in probe_rows
                if int(row["active"]) == 0]
        if len(active) < 20 or len(idle) < 20:
            raise RuntimeError(
                f"trial {trial_dir.name} has too few probe samples: "
                f"active={len(active)} idle={len(idle)}"
            )
        result = {
            "condition": trial_dir.name, "mode": mode,
            "active_samples": len(active), "idle_samples": len(idle),
            "active_median_us": statistics.median(active),
            "idle_median_us": statistics.median(idle),
            "delta_active_minus_idle_us": statistics.median(active) - statistics.median(idle),
            "host_wall_elapsed_s": host_wall_elapsed_s,
            "schedule_slots": SLOTS,
            "schedule_seconds": SLOTS * SLOT_SECONDS,
            "probe_device_ptr": pointer_from_log(trial_dir / "probe.log", "probe_device_ptr"),
            "victim_device_ptr": pointer_from_log(trial_dir / "victim.log", "victim_device_ptr"),
        }
        write_json(trial_dir / "complete.json", result)
        return result
    finally:
        for process in (probe, victim):
            if process is not None:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
                try:
                    process._pilot_log.close()  # type: ignore[attr-defined]
                except Exception:
                    pass


def summarize_runs(out_dir: Path, completed: list[dict],
                   role_reversal: bool = False, expected_runs: int = 6) -> None:
    if role_reversal:
        conditions = (
            "forward_same", "forward_different", "forward_compute", "forward_sham",
            "reverse_same", "reverse_different", "reverse_compute", "reverse_sham",
        )
        run_rows = []
        for run_id in sorted({row["run_id"] for row in completed}):
            values = {row["condition"]: row["delta_active_minus_idle_us"]
                      for row in completed if row["run_id"] == run_id}
            if set(values) != set(conditions):
                continue
            run_rows.append({
                "run_id": run_id,
                **{f"delta_{condition}_us": values[condition]
                   for condition in conditions},
                "forward_same_minus_different_us": (
                    values["forward_same"] - values["forward_different"]),
                "reverse_same_minus_different_us": (
                    values["reverse_same"] - values["reverse_different"]),
                "forward_same_minus_compute_us": (
                    values["forward_same"] - values["forward_compute"]),
                "reverse_same_minus_compute_us": (
                    values["reverse_same"] - values["reverse_compute"]),
                "forward_same_minus_sham_us": (
                    values["forward_same"] - values["forward_sham"]),
                "reverse_same_minus_sham_us": (
                    values["reverse_same"] - values["reverse_sham"]),
            })
        fields = ("run_id", *(f"delta_{condition}_us" for condition in conditions),
                  "forward_same_minus_different_us",
                  "reverse_same_minus_different_us",
                  "forward_same_minus_compute_us", "reverse_same_minus_compute_us",
                  "forward_same_minus_sham_us", "reverse_same_minus_sham_us")
        write_rows(out_dir / "run_summary.csv", run_rows, fields)
        forward = [float(row["forward_same_minus_different_us"]) for row in run_rows]
        reverse = [float(row["reverse_same_minus_different_us"]) for row in run_rows]
        f_compute = [float(row["forward_same_minus_compute_us"]) for row in run_rows]
        r_compute = [float(row["reverse_same_minus_compute_us"]) for row in run_rows]
        f_sham = [float(row["forward_same_minus_sham_us"]) for row in run_rows]
        r_sham = [float(row["reverse_same_minus_sham_us"]) for row in run_rows]
        condition_medians = {
            condition: statistics.median(
                float(row[f"delta_{condition}_us"]) for row in run_rows
            ) if run_rows else float("nan")
            for condition in conditions
        }
        screen_pass = (
            len(run_rows) == expected_runs
            and sum(value > 0 for value in forward) >= expected_runs - 1
            and sum(value > 0 for value in reverse) >= expected_runs - 1
            and statistics.median(forward) > 0
            and statistics.median(reverse) > 0
            and statistics.median(f_compute) > 0
            and statistics.median(r_compute) > 0
            and statistics.median(f_sham) > 0
            and statistics.median(r_sham) > 0
        )
        lines = [
            "MI210 TCC ordinal role-reversal contention experiment",
            f"complete_independent_runs={len(run_rows)}",
            "Independent unit: a complete allocation/run; probe windows and timing samples are nested.",
            "Forward: probe ordinal 0, victim same ordinal 0 vs different ordinal 1.",
            "Reverse: probe ordinal 1, victim same ordinal 1 vs different ordinal 0.",
            "Both processes attach to one explicitly shared HIP IPC allocation; this is a mechanism test, not a private-memory channel.",
            "Each delta is median(probe latency during victim-active slots) minus median(during idle slots).",
            "",
            *(f"{condition} median_delta_us={condition_medians[condition]:.4f}"
              for condition in conditions),
            f"forward_same_minus_different median_us={statistics.median(forward) if forward else float('nan'):.4f} positive_runs={sum(value > 0 for value in forward)}/{len(forward)}",
            f"reverse_same_minus_different median_us={statistics.median(reverse) if reverse else float('nan'):.4f} positive_runs={sum(value > 0 for value in reverse)}/{len(reverse)}",
            f"forward_same_minus_compute median_us={statistics.median(f_compute) if f_compute else float('nan'):.4f}",
            f"reverse_same_minus_compute median_us={statistics.median(r_compute) if r_compute else float('nan'):.4f}",
            f"forward_same_minus_sham median_us={statistics.median(f_sham) if f_sham else float('nan'):.4f}",
            f"reverse_same_minus_sham median_us={statistics.median(r_sham) if r_sham else float('nan'):.4f}",
            f"role_reversal_screen={'PASS' if screen_pass else 'NO_CLEAR_SIGNAL'}",
            "",
            "PASS is a predeclared feasibility screen only; it is not a significance test or proof that the ordinal labels identify physical TCC IDs.",
            "A convincing result requires positive same-minus-different contrasts in both directions, with compute and sham controls materially smaller.",
        ]
        (out_dir / "analysis.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
        return

    conditions = ("same", "different", "compute", "sham")
    run_rows = []
    for run_id in sorted({row["run_id"] for row in completed}):
        values = {row["condition"]: row["delta_active_minus_idle_us"]
                  for row in completed if row["run_id"] == run_id}
        if set(values) != set(conditions):
            continue
        run_rows.append({
            "run_id": run_id,
            **{f"delta_{condition}_us": values[condition] for condition in conditions},
            "same_minus_different_us": values["same"] - values["different"],
            "same_minus_compute_us": values["same"] - values["compute"],
            "same_minus_sham_us": values["same"] - values["sham"],
        })
    write_rows(out_dir / "run_summary.csv", run_rows,
               ("run_id", "delta_same_us", "delta_different_us", "delta_compute_us",
                "delta_sham_us", "same_minus_different_us", "same_minus_compute_us",
                "same_minus_sham_us"))
    contrasts = [float(row["same_minus_different_us"]) for row in run_rows]
    same = [float(row["delta_same_us"]) for row in run_rows]
    different = [float(row["delta_different_us"]) for row in run_rows]
    compute = [float(row["delta_compute_us"]) for row in run_rows]
    sham = [float(row["delta_sham_us"]) for row in run_rows]
    contrast_compute = [float(row["same_minus_compute_us"]) for row in run_rows]
    contrast_sham = [float(row["same_minus_sham_us"]) for row in run_rows]
    screen_pass = (
        len(run_rows) == expected_runs
        and sum(value > 0 for value in contrasts) >= expected_runs - 1
        and statistics.median(contrast_compute) > 0
        and statistics.median(contrast_sham) > 0
    )
    lines = [
        "MI210 predicted same/different TCC ordinal contention pilot",
        f"complete_independent_runs={len(run_rows)}",
        "Independent unit: a complete allocation/run; probe windows and timing samples are nested.",
        "The probe and victim are separate processes but attach to one explicitly shared HIP IPC allocation.",
        "This tests whether frozen-map target groups produce localized contention; it is not a private-memory covert channel.",
        "Each delta is median(probe latency during victim-active slots) minus median(during idle slots).",
        "",
        f"same_read median_delta_us={statistics.median(same) if same else float('nan'):.4f}",
        f"different_read median_delta_us={statistics.median(different) if different else float('nan'):.4f}",
        f"compute_control median_delta_us={statistics.median(compute) if compute else float('nan'):.4f}",
        f"sham_control median_delta_us={statistics.median(sham) if sham else float('nan'):.4f}",
        f"same_minus_different median_us={statistics.median(contrasts) if contrasts else float('nan'):.4f} ",
        f"positive_runs={sum(value > 0 for value in contrasts)}/{len(contrasts)}",
        f"mechanism_screen={'PASS' if screen_pass else 'NO_CLEAR_SIGNAL'}",
        "",
        "Pilot interpretation: prioritize another validation only if same-group slowdown exceeds different-group and compute/sham controls consistently across whole runs.",
        "A small pilot is a feasibility screen; it does not establish statistical significance or an end-to-end covert channel.",
    ]
    (out_dir / "analysis.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")


def save_calibration(out_dir: Path, run_id: str, stage: str,
                     records: list[dict]) -> None:
    path = out_dir / "calibration_instances.csv"
    exists = path.exists()
    fields = ("run_id", "stage", "seq", "group", "repeat", "condition",
              "counter", "ordinal", "value")
    with path.open("a", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields, lineterminator="\n")
        if not exists:
            writer.writeheader()
        for record in records:
            for counter, vector in record["values"].items():
                for ordinal, value in enumerate(vector):
                    writer.writerow({
                        "run_id": run_id, "stage": stage,
                        "seq": record["seq"], "group": record["group"],
                        "repeat": record["repeat"],
                        "condition": record["condition"], "counter": counter,
                        "ordinal": ordinal, "value": value,
                    })


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Pilot whether frozen MI210 TCC ordinal groups create localized contention"
    )
    parser.add_argument("--device", type=int, default=0)
    parser.add_argument("--runs", type=int, default=6,
                        help="independent owner allocations; minimum 2")
    parser.add_argument("--seed", type=int, default=20261218)
    parser.add_argument("--min-group-share", type=float, default=0.40,
                        help="minimum calibrated TCC_READ share at the predicted ordinal")
    parser.add_argument("--reference-map", type=Path,
                        default=Path("docs/tcc_address_bits_03_ordinal_map.csv"))
    parser.add_argument("--out", default="results/tcc_contention_pilot_01")
    parser.add_argument("--role-reversal", action="store_true",
                        help="test both probe/victim ordinal orientations with matched controls")
    parser.add_argument("--plan-only", action="store_true")
    args = parser.parse_args()
    if args.device < 0 or args.runs < 2 or not 0 < args.min_group_share <= 1:
        parser.error("device must be nonnegative, runs >=2, and min-group-share in (0,1]")
    if args.role_reversal and args.runs < 8:
        parser.error("--role-reversal requires at least 8 independent runs")

    root = Path(__file__).resolve().parents[1]
    reference = (args.reference_map if args.reference_map.is_absolute()
                 else (root / args.reference_map)).resolve()
    if not reference.is_file():
        parser.error(f"frozen reference map not found: {reference}")
    try:
        maps = read_ordinal_maps(reference)
        for source in range(32):
            reached = [apply_mask(source, mask, maps) for mask in range(32)]
            if set(reached) != set(range(32)) or len(set(reached)) != 32:
                raise ValueError(f"frozen maps do not transitively reach all ordinals from {source}")
    except ValueError as exc:
        parser.error(str(exc))

    out_dir = Path(args.out).resolve()
    if out_dir == root or root not in out_dir.parents:
        parser.error("--out must be a child directory of the repository")
    if out_dir.exists() and not args.plan_only:
        parser.error(f"output already exists; choose a new directory: {out_dir}")
    if args.plan_only:
        synthetic_baselines = {index: index for index in range(32)}
        for target in (0, 1):
            address_set(target, 0, maps, synthetic_baselines)
            address_set(target, 1, maps, synthetic_baselines)
        print(f"runs={args.runs} allocation_bytes={ALLOCATION_BYTES}")
        group_count = 4 if args.role_reversal else 3
        condition_count = 8 if args.role_reversal else 4
        print(f"calibration: 32 baseline residues x 2 read/control repeats, then {group_count} target group profiles")
        dispatches_per_run = 32 * 2 * 2 + group_count * 2
        print(f"profiled_dispatches_per_run={dispatches_per_run} total={args.runs * dispatches_per_run}")
        if args.role_reversal:
            print("timing: forward/reverse same-read, different-read, compute, sham; 16 randomized 0.5s slots per condition")
            print("forward: probe ordinal 0; reverse: probe ordinal 1; victim group follows same/different relation")
        else:
            print("timing: same-read, different-read, compute, sham; 16 randomized 0.5s slots each")
        print(f"timing_seconds={args.runs * condition_count * SLOTS * SLOT_SECONDS:.1f}")
        print("per target role=128 cache lines; target ordinals=0,1")
        print(f"minimum_calibrated_dominant_share={args.min_group_share:.2f}")
        print(f"profile_counters={','.join(COUNTERS)} map={reference}")
        print(f"git_commit={git_commit(root)}")
        return 0
    if fcntl is None:
        print("campaign execution requires Linux/POSIX file locking", file=sys.stderr)
        return 2

    hipcc = Path(os.environ.get("HIPCC", "/opt/rocm/bin/hipcc"))
    rocprofv3 = Path(os.environ.get("ROCPROFV3", "/opt/rocm/bin/rocprofv3"))
    if not hipcc.is_file() or not rocprofv3.is_file():
        print(f"missing HIP compiler or rocprofv3: {hipcc}, {rocprofv3}", file=sys.stderr)
        return 2
    out_dir.mkdir(parents=True, exist_ok=True)
    lock = (out_dir / ".run.lock").open("a", encoding="utf-8")
    try:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print(f"another pilot is using {out_dir}", file=sys.stderr)
        return 2

    commit = git_commit(root)
    config = {
        "experiment": out_dir.name, "device": args.device,
        "runs": args.runs, "seed": args.seed,
        "allocation_bytes": ALLOCATION_BYTES,
        "counter_calibration": "TCC_READ/TCC_REQ/TCC_BUSY read-control vectors",
        "frozen_reference_map": str(reference.relative_to(root)),
        "frozen_reference_sha256": sha256(reference),
        "target_ordinals": [0, 1], "bits_composed": list(BITS),
        "role_reversal": args.role_reversal,
        "baseline_repeats": 2, "min_group_share": args.min_group_share,
        "timing_conditions": (
            ["forward_same", "forward_different", "forward_compute", "forward_sham",
             "reverse_same", "reverse_different", "reverse_compute", "reverse_sham"]
            if args.role_reversal else ["same", "different", "compute", "sham"]
        ),
        "slots_per_condition": SLOTS, "slot_seconds": SLOT_SECONDS,
        "git_commit": commit,
        "interpretation_limit": "explicitly shared HIP IPC allocation; mechanism pilot only",
        "created_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    write_json(out_dir / "plan.json", config)
    source = root / "src" / "tcc_contention_pilot.cpp"
    binary = root / "build" / "tcc_contention_pilot"
    binary.parent.mkdir(parents=True, exist_ok=True)
    build_command = [str(hipcc), "-O2", "-std=c++17", str(source), "-o", str(binary)]
    build = subprocess.run(build_command, cwd=root, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, text=True)
    (out_dir / "build.log").write_text(build.stdout, encoding="utf-8")
    write_json(out_dir / "build.json", {
        "command": build_command, "exit_code": build.returncode,
        "binary_sha256": sha256(binary) if build.returncode == 0 else None,
    })
    if build.returncode != 0:
        print(f"HIP build failed; see {out_dir / 'build.log'}", file=sys.stderr)
        make_archive(out_dir)
        return build.returncode

    version_path = Path(os.environ.get("ROCM_ROOT", "/opt/rocm")) / ".info" / "version"
    write_json(out_dir / "environment.json", {
        "utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "hostname": socket.gethostname(), "device": args.device,
        "rocm_version": version_path.read_text(encoding="utf-8").strip()
        if version_path.is_file() else None,
        "HIP_VISIBLE_DEVICES": os.environ.get("HIP_VISIBLE_DEVICES"),
        "ROCR_VISIBLE_DEVICES": os.environ.get("ROCR_VISIBLE_DEVICES"),
        "git_commit": commit, "binary_sha256": sha256(binary),
    })

    all_trials: list[dict] = []
    failure = None
    for run_number in range(1, args.runs + 1):
        run_id = f"run_{run_number:02d}"
        run_dir = out_dir / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        owner_dir = run_dir / "owner"
        owner_dir.mkdir(exist_ok=True)
        handle_path = owner_dir / "ipc.handle"
        ready_path = owner_dir / "ready"
        release_path = owner_dir / "release"
        owner = None
        try:
            print(f"[{run_number}/{args.runs}] {run_id}: allocating fixed IPC region", flush=True)
            owner = launch_role(binary, [
                "--role", "owner", "--device", str(args.device),
                "--bytes", str(ALLOCATION_BYTES),
                "--handle-file", str(handle_path),
                "--ready-file", str(ready_path),
                "--release-file", str(release_path),
            ], owner_dir / "owner.log", owner_dir)
            wait_for_file(ready_path, owner, timeout=90)
            pointer_views = {
                "owner_device_ptr": pointer_from_log(owner_dir / "owner.log", "owner_device_ptr"),
                "calibration_views": {}, "initialization_view": None,
                "timing_views": [],
                "note": "HIP IPC device pointer values may differ between processes; offsets refer to the same exported backing allocation.",
            }
            write_json(run_dir / "pointer_views.json", pointer_views)

            baseline_groups = {
                f"base_{index:02d}": [index * 256] for index in range(32)
            }
            baseline_plan = run_dir / "baseline_patterns.csv"
            baseline_rows = write_calibration_plan(
                baseline_plan, baseline_groups, args.seed + run_number, repeats=2
            )
            baseline_records, _ = run_profile(
                rocprofv3, binary, args.device, baseline_plan, handle_path,
                run_dir / "baseline_profile" / "profile",
            )
            pointer_views["calibration_views"]["baseline_device_ptr"] = pointer_from_log(
                run_dir / "baseline_profile" / "profile.log", "calibration_device_ptr"
            )
            write_json(run_dir / "pointer_views.json", pointer_views)
            save_calibration(out_dir, run_id, "baseline", baseline_records)
            baseline_summary = summarize_counter_profiles(baseline_records)
            baseline_by_name = {row["group"]: row for row in baseline_summary}
            baseline_ordinals = {
                index: int(baseline_by_name[f"base_{index:02d}"]["dominant_ordinal"])
                for index in range(32)
            }
            weak_baselines = [
                f"{index}:{baseline_by_name[f'base_{index:02d}']['dominant_share']:.3f}"
                for index in range(32)
                if baseline_by_name[f"base_{index:02d}"]["positive_delta_total"] <= 0
                or baseline_by_name[f"base_{index:02d}"]["dominant_share"] < args.min_group_share
            ]
            if weak_baselines:
                raise RuntimeError(
                    "baseline ordinal calibration is too diffuse at residue(s) "
                    + ",".join(weak_baselines)
                )
            baseline_rows_out = [{
                "run_id": run_id, "residue_index": index,
                "residue_bytes": index * 256,
                "dominant_ordinal": baseline_ordinals[index],
                "dominant_share": baseline_by_name[f"base_{index:02d}"]["dominant_share"],
                "positive_delta_total": baseline_by_name[f"base_{index:02d}"]["positive_delta_total"],
            } for index in range(32)]
            write_rows(run_dir / "baseline_ordinals.csv", baseline_rows_out,
                       ("run_id", "residue_index", "residue_bytes",
                        "dominant_ordinal", "dominant_share", "positive_delta_total"))
            if not set(baseline_ordinals.values()).issubset(set(range(32))):
                raise RuntimeError("baseline calibration returned invalid ordinal labels")

            groups = write_offsets_for_groups(
                run_dir, maps, baseline_ordinals,
                role_reversal=args.role_reversal,
            )
            group_plan = run_dir / "group_patterns.csv"
            group_rows = write_calibration_plan(group_plan, groups,
                                                args.seed + 1000 + run_number)
            group_records, _ = run_profile(
                rocprofv3, binary, args.device, group_plan, handle_path,
                run_dir / "group_profile" / "profile",
            )
            pointer_views["calibration_views"]["target_groups_device_ptr"] = pointer_from_log(
                run_dir / "group_profile" / "profile.log", "calibration_device_ptr"
            )
            write_json(run_dir / "pointer_views.json", pointer_views)
            save_calibration(out_dir, run_id, "target_groups", group_records)
            group_summaries = summarize_counter_profiles(group_records)
            expected = (
                {"probe_ordinal0": 0, "probe_ordinal1": 1,
                 "victim_ordinal0": 0, "victim_ordinal1": 1}
                if args.role_reversal else
                {"probe_same": 0, "victim_same": 0, "victim_different": 1}
            )
            calibration_rows = []
            errors = []
            for row in group_summaries:
                target = expected[row["group"]]
                passed = (row["dominant_ordinal"] == target and
                          row["dominant_share"] >= args.min_group_share)
                calibration_rows.append({
                    "run_id": run_id, "group": row["group"],
                    "predicted_ordinal": target,
                    "observed_ordinal": row["dominant_ordinal"],
                    "dominant_share": row["dominant_share"],
                    "positive_delta_total": row["positive_delta_total"],
                    "passed": passed,
                })
                if not passed:
                    errors.append(
                        f"{row['group']} predicted ordinal {target}, observed "
                        f"{row['dominant_ordinal']} share={row['dominant_share']:.3f}"
                    )
            write_rows(run_dir / "group_calibration.csv", calibration_rows,
                       ("run_id", "group", "predicted_ordinal", "observed_ordinal",
                        "dominant_share", "positive_delta_total", "passed"))
            write_json(run_dir / "group_calibration.json", {
                "expected": expected, "groups": calibration_rows,
                "minimum_share": args.min_group_share,
                "all_passed": not errors,
            })
            if errors:
                raise RuntimeError("group calibration failed: " + "; ".join(errors))
            init_values = run_dir / "probe_pointer_ring.csv"
            with init_values.open("w", newline="", encoding="utf-8") as stream:
                writer = csv.writer(stream, lineterminator="\n")
                writer.writerow(("offset", "value"))
                probe_groups = (
                    (groups["probe_ordinal0"], groups["probe_ordinal1"])
                    if args.role_reversal else (groups["probe_same"],)
                )
                all_probe_offsets = [offset for probe_nodes in probe_groups
                                     for offset in probe_nodes]
                if len(all_probe_offsets) != len(set(all_probe_offsets)):
                    raise RuntimeError("probe address groups overlap; cannot initialize separate pointer rings")
                initialized_probe_nodes = 0
                for probe_nodes in probe_groups:
                    for index, offset in enumerate(probe_nodes):
                        writer.writerow((offset, (index + 1) % len(probe_nodes)))
                    initialized_probe_nodes += len(probe_nodes)
            initialize_command = [
                str(binary), "--role", "initialize", "--device", str(args.device),
                "--bytes", str(ALLOCATION_BYTES), "--handle-file", str(handle_path),
                "--values-file", str(init_values),
            ]
            with (run_dir / "initialize.log").open("w", encoding="utf-8") as log:
                initialized = subprocess.run(
                    initialize_command, cwd=run_dir, stdout=log,
                    stderr=subprocess.STDOUT,
                )
            write_json(run_dir / "initialize.json", {
                "argv": initialize_command, "exit_code": initialized.returncode,
                "probe_nodes": initialized_probe_nodes,
            })
            if initialized.returncode != 0:
                raise RuntimeError(f"pointer-ring initialization failed; see {run_dir / 'initialize.log'}")
            pointer_views["initialization_view"] = pointer_from_log(
                run_dir / "initialize.log", "initialize_device_ptr"
            )
            write_json(run_dir / "pointer_views.json", pointer_views)
            timing_condition_count = 8 if args.role_reversal else 4
            print(f"[{run_number}/{args.runs}] {run_id}: address groups calibrated; timing {timing_condition_count} conditions",
                  flush=True)

            if args.role_reversal:
                conditions = [
                    ("forward_same", "read", "probe_ordinal0", "victim_ordinal0"),
                    ("forward_different", "read", "probe_ordinal0", "victim_ordinal1"),
                    ("forward_compute", "compute", "probe_ordinal0", None),
                    ("forward_sham", "sham", "probe_ordinal0", None),
                    ("reverse_same", "read", "probe_ordinal1", "victim_ordinal1"),
                    ("reverse_different", "read", "probe_ordinal1", "victim_ordinal0"),
                    ("reverse_compute", "compute", "probe_ordinal1", None),
                    ("reverse_sham", "sham", "probe_ordinal1", None),
                ]
            else:
                conditions = [
                    ("same", "read", "probe_same", "victim_same"),
                    ("different", "read", "probe_same", "victim_different"),
                    ("compute", "compute", "probe_same", None),
                    ("sham", "sham", "probe_same", None),
                ]
            random.Random(args.seed + run_number * 7919).shuffle(conditions)
            run_results = []
            condition_seeds = {
                condition: args.seed + run_number * 1009 + index
                for index, (condition, *_rest) in enumerate(conditions, 1)
            }
            for condition, mode, probe_group, victim_group in conditions:
                trial_dir = run_dir / "trials" / condition
                print(f"[{run_number}/{args.runs}] {run_id}: {condition} ({mode})", flush=True)
                row = run_trial(
                    binary, args.device, handle_path, trial_dir,
                    run_dir / f"{probe_group}.offsets",
                    run_dir / f"{victim_group}.offsets" if victim_group else None,
                    mode, condition_seeds[condition],
                )
                row["run_id"] = run_id
                run_results.append(row)
                all_trials.append(row)
                pointer_views["timing_views"].append({
                    "condition": condition,
                    "probe_device_ptr": row["probe_device_ptr"],
                    "victim_device_ptr": row["victim_device_ptr"],
                })
            pointer_views["alignment_2mib"] = {
                "owner": pointer_aligned_2mib(pointer_views["owner_device_ptr"]),
                "baseline_calibration": pointer_aligned_2mib(
                    pointer_views["calibration_views"].get("baseline_device_ptr")
                ),
                "group_calibration": pointer_aligned_2mib(
                    pointer_views["calibration_views"].get("target_groups_device_ptr")
                ),
                "initialization": pointer_aligned_2mib(pointer_views["initialization_view"]),
                "timing": [{
                    "condition": row["condition"],
                    "probe": pointer_aligned_2mib(row["probe_device_ptr"]),
                    "victim": pointer_aligned_2mib(row["victim_device_ptr"]),
                } for row in run_results],
            }
            write_json(run_dir / "pointer_views.json", pointer_views)
            write_rows(out_dir / "trial_summary.csv", all_trials,
                       ("run_id", "condition", "mode", "active_samples", "idle_samples",
                        "active_median_us", "idle_median_us",
                        "delta_active_minus_idle_us", "host_wall_elapsed_s",
                        "schedule_slots", "schedule_seconds"))
            write_json(run_dir / "complete.json", {
                "run_id": run_id, "status": "complete",
                "calibrated_groups": calibration_rows,
                "trials": run_results, "git_commit": commit,
            })
            print(f"[{run_number}/{args.runs}] {run_id}: complete", flush=True)
        except Exception as exc:
            failure = f"{run_id}: {exc}"
            write_json(run_dir / "failed.json", {
                "run_id": run_id, "status": "failed", "error": str(exc),
                "git_commit": commit,
            })
            print(f"{run_id} failed: {exc}", file=sys.stderr, flush=True)
        finally:
            release_path.write_text("release\n", encoding="utf-8")
            if owner is not None:
                try:
                    owner_code = close_role(owner)
                    if owner_code != 0 and failure is None:
                        failure = f"{run_id}: owner exited {owner_code}"
                except Exception:
                    pass
        if failure:
            break

    if all_trials:
        write_rows(out_dir / "trial_summary.csv", all_trials,
                   ("run_id", "condition", "mode", "active_samples", "idle_samples",
                    "active_median_us", "idle_median_us",
                    "delta_active_minus_idle_us", "host_wall_elapsed_s",
                    "schedule_slots", "schedule_seconds"))
        summarize_runs(out_dir, all_trials, role_reversal=args.role_reversal,
                       expected_runs=args.runs)
    if failure:
        write_json(out_dir / "failed.json", {"status": "partial", "error": failure})
        archive = make_archive(out_dir)
        print(f"Partial: {out_dir}\nArchive: {archive}", flush=True)
        return 1
    write_json(out_dir / "complete.json", {
        "status": "complete", "runs": args.runs,
        "completed_runs": len(list(out_dir.glob("run_*/complete.json"))),
        "git_commit": commit,
    })
    archive = make_archive(out_dir)
    print(f"Complete: {out_dir}\nArchive: {archive}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
