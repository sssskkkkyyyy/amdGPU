#!/usr/bin/env python3
"""Counter-blind address selection with independent MI210 probe/victim allocations."""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import random
import socket
import statistics
import subprocess
import sys
import time
from pathlib import Path

try:
    import fcntl
except ImportError:  # Keep plan-only mode available on Windows.
    fcntl = None

from run_tcc_contention_pilot import (
    ALLOCATION_BYTES,
    BITS,
    COUNTERS,
    GUARD_SECONDS,
    SLOT_SECONDS,
    SLOTS,
    address_set,
    close_role,
    git_commit,
    launch_role,
    make_archive,
    parse_counter_json,
    pointer_aligned_2mib,
    pointer_from_log,
    read_ordinal_maps,
    run_profile,
    run_trial,
    save_calibration,
    sha256,
    summarize_counter_profiles,
    wait_for_file,
    write_calibration_plan,
    write_json,
    write_offsets,
    write_rows,
)


CONDITIONS = (
    "forward_same", "forward_different", "forward_compute", "forward_sham",
    "reverse_same", "reverse_different", "reverse_compute", "reverse_sham",
)
EXPECTED_GROUPS = {
    "probe_ordinal0": 0,
    "probe_ordinal1": 1,
    "victim_ordinal0": 0,
    "victim_ordinal1": 1,
}
MIN_DOMINANT_SHARE = 0.40


def read_baseline_reference(path: Path) -> dict[int, int]:
    with path.open(newline="", encoding="utf-8") as stream:
        rows = list(csv.DictReader(stream))
    if len(rows) != 32:
        raise ValueError(f"baseline reference has {len(rows)} rows; expected 32")
    result = {int(row["residue_index"]): int(row["dominant_ordinal"])
              for row in rows}
    if set(result) != set(range(32)) or set(result.values()) != set(range(32)):
        raise ValueError("baseline reference must map the 32 residues bijectively to ordinals 0..31")
    if any(int(row["residue_bytes"]) != int(row["residue_index"]) * 256
           for row in rows):
        raise ValueError("baseline reference residues are not spaced by 256 bytes")
    return result


def build_groups(run_dir: Path, maps: dict[int, tuple[int, ...]],
                 baseline: dict[int, int]) -> dict[str, list[int]]:
    groups = {
        "probe_ordinal0": address_set(0, 0, maps, baseline),
        "probe_ordinal1": address_set(1, 0, maps, baseline),
        "victim_ordinal0": address_set(0, 1, maps, baseline),
        "victim_ordinal1": address_set(1, 1, maps, baseline),
    }
    probe_all = groups["probe_ordinal0"] + groups["probe_ordinal1"]
    victim_all = groups["victim_ordinal0"] + groups["victim_ordinal1"]
    if len(probe_all) != len(set(probe_all)):
        raise ValueError("probe address sets overlap")
    if len(victim_all) != len(set(victim_all)):
        raise ValueError("victim address sets overlap")
    for name, offsets in groups.items():
        write_offsets(run_dir / f"{name}.offsets", offsets)
    return groups


def write_probe_initialization(path: Path, groups: dict[str, list[int]]) -> int:
    probe_groups = (groups["probe_ordinal0"], groups["probe_ordinal1"])
    combined = [offset for group in probe_groups for offset in group]
    if len(combined) != len(set(combined)):
        raise ValueError("probe groups overlap; cannot initialize independent pointer rings")
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(("offset", "value"))
        for nodes in probe_groups:
            for index, offset in enumerate(nodes):
                writer.writerow((offset, (index + 1) % len(nodes)))
    return len(combined)


def summarize_private(out_dir: Path, completed: list[dict],
                      posthoc_by_run: dict[str, dict[str, dict]],
                      expected_runs: int) -> None:
    rows_by_run: dict[str, dict[str, dict]] = {}
    for row in completed:
        rows_by_run.setdefault(row["run_id"], {})[row["condition"]] = row

    run_rows = []
    for run_id in sorted(rows_by_run):
        trials = rows_by_run[run_id]
        if set(trials) != set(CONDITIONS):
            continue
        deltas = {condition: float(trials[condition]["delta_active_minus_idle_us"])
                  for condition in CONDITIONS}
        labels = posthoc_by_run.get(run_id, {})
        label_value = {group: labels.get(group, {}).get("observed_ordinal")
                       for group in EXPECTED_GROUPS}
        label_share = {group: labels.get(group, {}).get("dominant_share")
                       for group in EXPECTED_GROUPS}
        row = {
            "run_id": run_id,
            **{f"delta_{condition}_us": deltas[condition]
               for condition in CONDITIONS},
            "forward_predicted_same_minus_different_us": (
                deltas["forward_same"] - deltas["forward_different"]),
            "reverse_predicted_same_minus_different_us": (
                deltas["reverse_same"] - deltas["reverse_different"]),
            "probe_ordinal0_observed": label_value["probe_ordinal0"],
            "probe_ordinal1_observed": label_value["probe_ordinal1"],
            "victim_ordinal0_observed": label_value["victim_ordinal0"],
            "victim_ordinal1_observed": label_value["victim_ordinal1"],
            **{f"{group}_dominant_share": label_share[group]
               for group in EXPECTED_GROUPS},
            "forward_same_is_actually_same": (
                label_value["probe_ordinal0"] is not None
                and label_value["probe_ordinal0"] == label_value["victim_ordinal0"]),
            "forward_different_is_actually_different": (
                label_value["probe_ordinal0"] is not None
                and label_value["victim_ordinal1"] is not None
                and label_value["probe_ordinal0"] != label_value["victim_ordinal1"]),
            "reverse_same_is_actually_same": (
                label_value["probe_ordinal1"] is not None
                and label_value["probe_ordinal1"] == label_value["victim_ordinal1"]),
            "reverse_different_is_actually_different": (
                label_value["probe_ordinal1"] is not None
                and label_value["victim_ordinal0"] is not None
                and label_value["probe_ordinal1"] != label_value["victim_ordinal0"]),
            "minimum_posthoc_dominant_share": (
                min(float(value) for value in label_share.values()
                    if value is not None) if all(value is not None
                                                  for value in label_share.values()) else None),
        }
        run_rows.append(row)

    fields = (
        "run_id", *(f"delta_{condition}_us" for condition in CONDITIONS),
        "forward_predicted_same_minus_different_us",
        "reverse_predicted_same_minus_different_us",
        "probe_ordinal0_observed", "probe_ordinal1_observed",
        "victim_ordinal0_observed", "victim_ordinal1_observed",
        *(f"{group}_dominant_share" for group in EXPECTED_GROUPS),
        "forward_same_is_actually_same", "forward_different_is_actually_different",
        "reverse_same_is_actually_same", "reverse_different_is_actually_different",
        "minimum_posthoc_dominant_share",
    )
    write_rows(out_dir / "run_summary.csv", run_rows, fields)

    forward = [float(row["forward_predicted_same_minus_different_us"])
               for row in run_rows]
    reverse = [float(row["reverse_predicted_same_minus_different_us"])
               for row in run_rows]
    matched_groups = sum(
        row[f"{group}_observed"] == target
        and row[f"{group}_dominant_share"] is not None
        and float(row[f"{group}_dominant_share"]) >= MIN_DOMINANT_SHARE
        for row in run_rows for group, target in EXPECTED_GROUPS.items()
    )
    match_rows = [row for row in run_rows
                  if all(row[f"{group}_observed"] == target
                         and row[f"{group}_dominant_share"] is not None
                         and float(row[f"{group}_dominant_share"])
                         >= MIN_DOMINANT_SHARE
                         for group, target in EXPECTED_GROUPS.items())]
    f_compute = [float(row["delta_forward_same_us"])
                 - float(row["delta_forward_compute_us"]) for row in run_rows]
    r_compute = [float(row["delta_reverse_same_us"])
                 - float(row["delta_reverse_compute_us"]) for row in run_rows]
    f_sham = [float(row["delta_forward_same_us"])
              - float(row["delta_forward_sham_us"]) for row in run_rows]
    r_sham = [float(row["delta_reverse_same_us"])
              - float(row["delta_reverse_sham_us"]) for row in run_rows]
    timing_pass = (
        len(run_rows) == expected_runs
        and sum(value > 0 for value in forward)
        >= math.ceil(0.875 * len(run_rows))
        and sum(value > 0 for value in reverse)
        >= math.ceil(0.875 * len(run_rows))
        and statistics.median(f_compute) > 0
        and statistics.median(r_compute) > 0
        and statistics.median(f_sham) > 0
        and statistics.median(r_sham) > 0
    )
    route_pass = len(match_rows) == len(run_rows) and bool(run_rows)
    full_pass = timing_pass and route_pass
    lines = [
        "MI210 counter-blind independent-allocation contention screen",
        f"complete_independent_pairs={len(run_rows)}/{expected_runs}",
        "Probe and victim use distinct GPU allocations; TCC counters are collected only after all timing trials.",
        "Address sets are selected from the frozen baseline residue map and bit16-20 transforms; counters do not select, tune, or exclude timing trials.",
        "Independent unit: a complete probe/victim allocation pair; samples and slots are nested.",
        "",
        f"posthoc_target_group_match={matched_groups}/{len(run_rows) * len(EXPECTED_GROUPS)} groups (minimum dominant share {MIN_DOMINANT_SHARE:.2f}); all_four_groups_match={len(match_rows)}/{len(run_rows)} allocation_pairs",
        f"forward_predicted_same_minus_different median_us={statistics.median(forward) if forward else float('nan'):.4f} positive_runs={sum(v > 0 for v in forward)}/{len(forward)}",
        f"reverse_predicted_same_minus_different median_us={statistics.median(reverse) if reverse else float('nan'):.4f} positive_runs={sum(v > 0 for v in reverse)}/{len(reverse)}",
        f"forward_same_minus_compute median_us={statistics.median(f_compute) if f_compute else float('nan'):.4f}",
        f"reverse_same_minus_compute median_us={statistics.median(r_compute) if r_compute else float('nan'):.4f}",
        f"forward_same_minus_sham median_us={statistics.median(f_sham) if f_sham else float('nan'):.4f}",
        f"reverse_same_minus_sham median_us={statistics.median(r_sham) if r_sham else float('nan'):.4f}",
        f"timing_screen={'PASS' if timing_pass else 'NO_CLEAR_SIGNAL'}",
        f"counter_blind_route_screen={'PASS' if route_pass else 'NO_CLEAR_SIGNAL'}",
        f"overall_screen={'PASS' if full_pass else 'NO_CLEAR_SIGNAL'}",
        "",
        "A PASS is a feasibility screen, not proof that ordinal labels are physical TCC IDs or that an end-to-end side/covert channel exists.",
        "If posthoc labels do not match frozen predictions, interpret timing contrasts as results for the frozen address patterns, not as verified same/different TCC-group contrasts.",
    ]
    (out_dir / "analysis.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")


def profile_private_groups(rocprofv3: Path, binary: Path, device: int,
                           run_dir: Path, out_dir: Path, run_id: str,
                           role: str, handle_path: Path,
                           groups: dict[str, list[int]]) -> dict[str, dict]:
    role_names = ("probe_ordinal0", "probe_ordinal1") if role == "probe" else (
        "victim_ordinal0", "victim_ordinal1")
    selected = {name: groups[name] for name in role_names}
    pattern_path = run_dir / f"posthoc_{role}_patterns.csv"
    plan_rows = write_calibration_plan(pattern_path, selected,
                                       seed=20261210 + int(run_id[-2:]), repeats=2)
    records, _ = run_profile(
        rocprofv3, binary, device, pattern_path, handle_path,
        run_dir / f"posthoc_{role}_profile" / "profile",
    )
    save_calibration(out_dir, run_id, f"posthoc_{role}", records)
    summaries = summarize_counter_profiles(records)
    expected = {name: EXPECTED_GROUPS[name] for name in role_names}
    rows = []
    result = {}
    for item in summaries:
        name = item["group"]
        row = {
            "run_id": run_id, "role": role, "group": name,
            "predicted_ordinal": expected[name],
            "observed_ordinal": item["dominant_ordinal"],
            "dominant_share": item["dominant_share"],
            "positive_delta_total": item["positive_delta_total"],
            "prediction_matches": item["dominant_ordinal"] == expected[name],
        }
        rows.append(row)
        result[name] = row
    write_rows(run_dir / f"posthoc_{role}_labels.csv", rows,
               ("run_id", "role", "group", "predicted_ordinal",
                "observed_ordinal", "dominant_share", "positive_delta_total",
                "prediction_matches"))
    return result


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Test frozen MI210 TCC address selection on independent allocations without online counters"
    )
    parser.add_argument("--device", type=int, default=0)
    parser.add_argument("--runs", type=int, default=8,
                        help="independent probe/victim allocation pairs; minimum 8")
    parser.add_argument("--seed", type=int, default=20261211)
    parser.add_argument("--reference-map", type=Path,
                        default=Path("docs/tcc_address_bits_03_ordinal_map.csv"))
    parser.add_argument("--baseline-reference", type=Path,
                        default=Path("docs/tcc_role_reversal_01_baseline_reference.csv"))
    parser.add_argument("--out", default="results/tcc_private_counterblind_01")
    parser.add_argument("--plan-only", action="store_true")
    args = parser.parse_args()
    if args.device < 0 or args.runs < 8:
        parser.error("device must be nonnegative and runs >=8")

    root = Path(__file__).resolve().parents[1]
    reference_map = (args.reference_map if args.reference_map.is_absolute()
                     else root / args.reference_map).resolve()
    baseline_reference = (args.baseline_reference
                          if args.baseline_reference.is_absolute()
                          else root / args.baseline_reference).resolve()
    if not reference_map.is_file() or not baseline_reference.is_file():
        parser.error("frozen address-bit map or baseline reference is missing")
    try:
        maps = read_ordinal_maps(reference_map)
        baseline = read_baseline_reference(baseline_reference)
        for source in range(32):
            reached = [source]
            for mask in range(32):
                current = source
                for index, bit in enumerate(BITS):
                    if mask & (1 << index):
                        current = maps[bit][current]
                reached.append(current)
            if set(reached[1:]) != set(range(32)):
                raise ValueError("frozen bit transforms do not reach all 32 ordinals")
    except ValueError as exc:
        parser.error(str(exc))

    out_dir = Path(args.out).resolve()
    if out_dir == root or root not in out_dir.parents:
        parser.error("--out must be a child directory of the repository")
    if out_dir.exists() and not args.plan_only:
        parser.error(f"output already exists; choose a new directory: {out_dir}")

    if args.plan_only:
        groups = {
            "probe_ordinal0": address_set(0, 0, maps, baseline),
            "probe_ordinal1": address_set(1, 0, maps, baseline),
            "victim_ordinal0": address_set(0, 1, maps, baseline),
            "victim_ordinal1": address_set(1, 1, maps, baseline),
        }
        print(f"runs={args.runs} independent_allocation_pairs allocation_bytes_per_role={ALLOCATION_BYTES}")
        print("allocation_lifetime=all owner allocations remain live until campaign end; unique IPC handle SHA256 digests checked")
        print("timing: 8 randomized conditions per pair; 16 randomized 0.5s active/idle slots each")
        print(f"nominal_timing_seconds={args.runs * len(CONDITIONS) * SLOTS * SLOT_SECONDS:.1f}")
        dispatches_per_pair = 2 * 2 * 2 * 2  # roles * groups * repeats * conditions
        print(f"posthoc_profile_dispatches_per_pair={dispatches_per_pair} total={args.runs * dispatches_per_pair}")
        print("counter use: after timing only; never used to choose, tune, or exclude addresses")
        print("predicted_groups=probe0/victim0 -> ordinal 0; probe1/victim1 -> ordinal 1")
        print(f"probe_lines={len(groups['probe_ordinal0'])}+{len(groups['probe_ordinal1'])}; victim_lines={len(groups['victim_ordinal0'])}+{len(groups['victim_ordinal1'])}")
        print(f"baseline_reference={baseline_reference}")
        print(f"frozen_map={reference_map}")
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
        print(f"another campaign is using {out_dir}", file=sys.stderr)
        return 2

    commit = git_commit(root)
    write_json(out_dir / "plan.json", {
        "experiment": out_dir.name, "device": args.device, "runs": args.runs,
        "seed": args.seed, "allocation_bytes_per_role": ALLOCATION_BYTES,
        "frozen_reference_map": str(reference_map.relative_to(root)),
        "frozen_reference_map_sha256": sha256(reference_map),
        "frozen_baseline_reference": str(baseline_reference.relative_to(root)),
        "frozen_baseline_reference_sha256": sha256(baseline_reference),
        "target_ordinals": [0, 1], "bits_composed": list(BITS),
        "conditions": list(CONDITIONS), "slots_per_condition": SLOTS,
        "slot_seconds": SLOT_SECONDS,
        "counter_use": "posthoc labels only; no online selection, tuning, or exclusion",
        "allocation_lifetime": "all probe/victim owner allocations remain live until campaign end; unique IPC handle SHA256 per allocation",
        "interpretation_limit": "separate allocations; mechanism screen, not end-to-end attack",
        "git_commit": commit,
        "created_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    })

    binary = root / "build" / "tcc_contention_pilot"
    source = root / "src" / "tcc_contention_pilot.cpp"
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
        archive = make_archive(out_dir)
        print(f"HIP build failed; see {out_dir / 'build.log'}\nArchive: {archive}", file=sys.stderr)
        return build.returncode

    version_path = Path(os.environ.get("ROCM_ROOT", "/opt/rocm")) / ".info" / "version"
    write_json(out_dir / "environment.json", {
        "utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "hostname": socket.gethostname(), "device": args.device,
        "rocm_version": version_path.read_text(encoding="utf-8").strip()
        if version_path.is_file() else None,
        "git_commit": commit, "binary_sha256": sha256(binary),
        "HIP_VISIBLE_DEVICES": os.environ.get("HIP_VISIBLE_DEVICES"),
        "ROCR_VISIBLE_DEVICES": os.environ.get("ROCR_VISIBLE_DEVICES"),
    })

    all_trials: list[dict] = []
    posthoc_by_run: dict[str, dict[str, dict]] = {}
    posthoc_queue: list[dict] = []
    held_owners: list[dict] = []
    seen_handle_hashes: set[str] = set()
    failure = None
    for run_number in range(1, args.runs + 1):
        run_id = f"run_{run_number:02d}"
        run_dir = out_dir / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        owner_info = {}
        owners = {}
        try:
            print(f"[{run_number}/{args.runs}] {run_id}: allocate separate probe/victim buffers", flush=True)
            groups = build_groups(run_dir, maps, baseline)
            for role in ("probe", "victim"):
                role_dir = run_dir / f"{role}_owner"
                role_dir.mkdir(exist_ok=True)
                handle = role_dir / "ipc.handle"
                ready = role_dir / "ready"
                release = role_dir / "release"
                proc = launch_role(binary, [
                    "--role", "owner", "--device", str(args.device),
                    "--bytes", str(ALLOCATION_BYTES), "--handle-file", str(handle),
                    "--ready-file", str(ready), "--release-file", str(release),
                ], role_dir / "owner.log", role_dir)
                owners[role] = {"process": proc, "release": release,
                                "handle": handle, "dir": role_dir,
                                "role": role}
                wait_for_file(ready, proc, timeout=90)
                handle_hash = sha256(handle)
                if handle_hash in seen_handle_hashes:
                    raise RuntimeError("IPC handle reused; allocation pair is not independent")
                seen_handle_hashes.add(handle_hash)
                owner_info[role] = pointer_from_log(role_dir / "owner.log", "owner_device_ptr")

            probe_handle = owners["probe"]["handle"]
            victim_handle = owners["victim"]["handle"]
            init_values = run_dir / "probe_pointer_ring.csv"
            node_count = write_probe_initialization(init_values, groups)
            initialize_command = [
                str(binary), "--role", "initialize", "--device", str(args.device),
                "--bytes", str(ALLOCATION_BYTES), "--handle-file", str(probe_handle),
                "--values-file", str(init_values),
            ]
            with (run_dir / "initialize.log").open("w", encoding="utf-8") as log:
                initialized = subprocess.run(initialize_command, cwd=run_dir, stdout=log,
                                             stderr=subprocess.STDOUT)
            write_json(run_dir / "initialize.json", {
                "exit_code": initialized.returncode, "probe_nodes": node_count,
                "role_allocation": "probe only",
            })
            if initialized.returncode != 0:
                raise RuntimeError("probe ring initialization failed; see initialize.log")

            pointer_views = {
                "owner_device_ptrs": owner_info,
                "owner_process_pids": {
                    role: info["process"].pid for role, info in owners.items()
                },
                "owner_ipc_handle_sha256": {
                    role: sha256(info["handle"]) for role, info in owners.items()
                },
                "allocation_relation": "probe and victim use distinct HIP allocations; neither timing process can access the other's allocation",
                "allocation_identity_note": "owner device pointers are process-local; distinct allocations are verified by unique IPC handle digests while all prior owners remain alive",
                "selection": "frozen reference model only; no TCC counter profile before or during timing",
                "timing_views": [],
            }
            write_json(run_dir / "pointer_views.json", pointer_views)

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
            random.Random(args.seed + run_number * 7919).shuffle(conditions)
            run_trials = []
            for index, (condition, mode, probe_group, victim_group) in enumerate(conditions, 1):
                print(f"[{run_number}/{args.runs}] {run_id}: timing {condition}; counters remain off", flush=True)
                row = run_trial(
                    binary, args.device, probe_handle, run_dir / "trials" / condition,
                    run_dir / f"{probe_group}.offsets",
                    run_dir / f"{victim_group}.offsets" if victim_group else None,
                    mode, args.seed + run_number * 1009 + index,
                    victim_handle_path=victim_handle,
                )
                row["run_id"] = run_id
                run_trials.append(row)
                all_trials.append(row)
                pointer_views["timing_views"].append({
                    "condition": condition,
                    "probe_device_ptr": row["probe_device_ptr"],
                    "victim_device_ptr": row["victim_device_ptr"],
                })

            print(f"[{run_number}/{args.runs}] {run_id}: timing complete; counters deferred until every timing run finishes", flush=True)
            pointer_views["timing_pointer_alignment_2mib"] = [{
                "condition": row["condition"],
                "probe": pointer_aligned_2mib(row["probe_device_ptr"]),
                "victim": pointer_aligned_2mib(row["victim_device_ptr"]),
            } for row in run_trials]
            pointer_views["owner_pointer_alignment_2mib"] = {
                role: pointer_aligned_2mib(pointer) for role, pointer in owner_info.items()
            }
            write_json(run_dir / "pointer_views.json", pointer_views)
            write_rows(out_dir / "trial_summary.csv", all_trials,
                       ("run_id", "condition", "mode", "active_samples", "idle_samples",
                        "active_median_us", "idle_median_us", "delta_active_minus_idle_us",
                        "host_wall_elapsed_s", "schedule_slots", "schedule_seconds"))
            write_json(run_dir / "timing_complete.json", {
                "run_id": run_id, "status": "timing_complete",
                "timing_trial_count": len(run_trials), "git_commit": commit,
            })
            posthoc_queue.append({
                "run_id": run_id, "run_dir": run_dir, "groups": groups,
                "probe_handle": probe_handle, "victim_handle": victim_handle,
                "pointer_views": pointer_views,
            })
            print(f"[{run_number}/{args.runs}] {run_id}: timing complete; post-hoc profiling pending", flush=True)
        except Exception as exc:
            failure = f"{run_id}: {exc}"
            write_json(run_dir / "failed.json", {
                "run_id": run_id, "status": "failed", "error": str(exc),
                "git_commit": commit,
            })
            print(f"{run_id} failed: {exc}", file=sys.stderr, flush=True)
        finally:
            held_owners.extend(owners.values())
        if failure:
            break

    # No TCC counter profiling occurs until the complete timing phase has stopped.
    for item in posthoc_queue:
        run_id = item["run_id"]
        run_dir = item["run_dir"]
        try:
            print(f"{run_id}: all timing is finished; collect post-hoc counter labels", flush=True)
            run_labels = {}
            for role, handle in (("probe", item["probe_handle"]),
                                 ("victim", item["victim_handle"])):
                run_labels.update(profile_private_groups(
                    rocprofv3, binary, args.device, run_dir, out_dir,
                    run_id, role, handle, item["groups"],
                ))
            posthoc_by_run[run_id] = run_labels
            write_rows(run_dir / "posthoc_group_labels.csv",
                       [{**row} for row in run_labels.values()],
                       ("run_id", "role", "group", "predicted_ordinal",
                        "observed_ordinal", "dominant_share", "positive_delta_total",
                        "prediction_matches"))
            pointer_views = item["pointer_views"]
            pointer_views["calibration_device_ptrs"] = {
                role: pointer_from_log(run_dir / f"posthoc_{role}_profile" / "profile.log",
                                       "calibration_device_ptr")
                for role in ("probe", "victim")
            }
            pointer_views["posthoc_calibration_pointer_alignment_2mib"] = {
                role: pointer_aligned_2mib(pointer)
                for role, pointer in pointer_views["calibration_device_ptrs"].items()
            }
            write_json(run_dir / "pointer_views.json", pointer_views)
            write_json(run_dir / "complete.json", {
                "run_id": run_id, "status": "complete",
                "timing_trial_count": 8,
                "posthoc_group_labels": list(run_labels.values()),
                "git_commit": commit,
            })
            print(f"{run_id}: complete", flush=True)
        except Exception as exc:
            failure = failure or f"{run_id}: post-hoc profiling failed: {exc}"
            write_json(run_dir / "failed.json", {
                "run_id": run_id, "status": "failed", "error": str(exc),
                "git_commit": commit,
            })
            print(f"{run_id} post-hoc profiling failed: {exc}",
                  file=sys.stderr, flush=True)

    # Keep every allocation live through all timing and post-hoc profiling so
    # the device allocator cannot recycle backing memory between allocation pairs.
    for info in held_owners:
        info["release"].write_text("release\n", encoding="utf-8")
    for info in held_owners:
        try:
            owner_code = close_role(info["process"])
            if owner_code != 0 and failure is None:
                failure = f"{info['dir'].parent.name}: {info['role']} owner exited {owner_code}"
        except Exception as exc:
            if failure is None:
                failure = f"{info['dir'].parent.name}: failed to close {info['role']} owner: {exc}"

    if all_trials:
        write_rows(out_dir / "trial_summary.csv", all_trials,
                   ("run_id", "condition", "mode", "active_samples", "idle_samples",
                    "active_median_us", "idle_median_us", "delta_active_minus_idle_us",
                    "host_wall_elapsed_s", "schedule_slots", "schedule_seconds"))
        summarize_private(out_dir, all_trials, posthoc_by_run, args.runs)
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
