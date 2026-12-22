#!/usr/bin/env python3
"""Calibrate 32 addresses in one 8 KiB MI210 allocation and test a 32-bit TCC channel.

The per-instance counter is selected with --counter (TCC_REQ or TCC_BUSY).
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import random
import socket
import statistics
import subprocess
import sys
import time
from pathlib import Path

from run_tcc_counter_visibility import (
    archive,
    process_access_metadata,
    terminate,
    wait_ready,
    write_json,
)


ROOT = Path(__file__).resolve().parents[1]
LANES = 32


def git_commit() -> str | None:
    try:
        result = subprocess.run(
            ["git", "-C", str(ROOT), "rev-parse", "HEAD"],
            check=True, capture_output=True, text=True)
        return result.stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None


def write_csv(path: Path, rows: list[dict], fields: list[str] | None = None) -> None:
    if not rows and fields is None:
        return
    fieldnames = fields or list(dict.fromkeys(key for row in rows for key in row))
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=fieldnames,
                                extrasaction="ignore", lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def read_csv(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as stream:
        return list(csv.DictReader(stream))


def build(out_dir: Path) -> tuple[Path, Path]:
    hipcc = Path(os.environ.get("HIPCC", "/opt/rocm/bin/hipcc"))
    build_dir = ROOT / "build"
    build_dir.mkdir(exist_ok=True)
    monitor = build_dir / "tcc_device_counter_probe"
    victim = build_dir / "tcc_req_32lane_victim"
    commands = [
        [str(hipcc), "-O2", "-std=c++17",
         str(ROOT / "src" / "tcc_device_counter_probe.cpp"),
         "-lrocprofiler-sdk", "-lhsa-runtime64", "-o", str(monitor)],
        [str(hipcc), "-O2", "-std=c++17",
         str(ROOT / "src" / "tcc_req_32lane_victim.cpp"), "-o", str(victim)],
    ]
    with (out_dir / "build.log").open("w", encoding="utf-8") as log:
        for command in commands:
            log.write("$ " + " ".join(command) + "\n")
            log.flush()
            result = subprocess.run(command, cwd=ROOT, stdout=log,
                                    stderr=subprocess.STDOUT, text=True)
            if result.returncode:
                raise RuntimeError(
                    f"hipcc exited {result.returncode}; inspect {out_dir / 'build.log'}")
    return monitor, victim


def make_schedule(path: Path, seed: int, calibration_repeats: int,
                  payload_slots: int, slot_seconds: float) -> list[dict]:
    rng = random.Random(seed)
    calibration: list[dict] = []
    for lane in range(LANES):
        for replicate in range(calibration_repeats):
            pair = ["active", "idle"]
            rng.shuffle(pair)
            for symbol in pair:
                calibration.append({
                    "phase": "calibration", "lane": lane,
                    "replicate": replicate, "symbol": symbol,
                    "seconds": slot_seconds,
                })
    rng.shuffle(calibration)

    if payload_slots < 16 or payload_slots % 2:
        raise ValueError("payload slots must be even and at least 16")
    lane_bits: list[list[str]] = []
    for lane in range(LANES):
        bits = ["0"] * (payload_slots // 2) + ["1"] * (payload_slots // 2)
        random.Random(seed ^ (0x32A5 + lane * 7919)).shuffle(bits)
        lane_bits.append(bits)
    payload_symbols = [
        "".join(lane_bits[lane][slot] for lane in range(LANES))
        for slot in range(payload_slots)
    ]
    rng.shuffle(payload_symbols)
    payload = [{
        "phase": "payload", "lane": -1, "replicate": -1,
        "symbol": symbol, "seconds": slot_seconds,
    } for symbol in payload_symbols]

    slots = calibration + payload
    for index, slot in enumerate(slots):
        slot["slot"] = index
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(
            stream,
            fieldnames=["slot", "phase", "lane", "replicate", "symbol", "seconds"],
            lineterminator="\n")
        writer.writeheader()
        for slot in slots:
            writer.writerow({**slot, "seconds": f"{slot_seconds:.6f}"})
    return slots


def vector_position(row: dict[str, str]) -> int | None:
    dimensions = row.get("dimensions", "")
    for part in dimensions.split(";"):
        if part.startswith("VECTOR_SLOT="):
            try:
                return int(part.split("=", 1)[1])
            except ValueError:
                return None
    try:
        return int(row["record_index"])
    except (KeyError, ValueError):
        return None


def read_vectors(path: Path, counter: str) -> tuple[dict[int, list[tuple[int, float]]], int, int]:
    samples: dict[int, dict[int, tuple[int, float]]] = {}
    with path.open(newline="", encoding="utf-8") as stream:
        for row in csv.DictReader(stream):
            if row.get("counter") != counter:
                continue
            try:
                sample = int(row["sample"])
                epoch_ns = int(row["epoch_ns"])
                position = vector_position(row)
                value = float(row["value"])
            except (KeyError, TypeError, ValueError):
                continue
            if position is None or position < 0 or position >= LANES:
                continue
            samples.setdefault(sample, {})[position] = (epoch_ns, value)

    complete = {sample: values for sample, values in samples.items()
                if set(values) == set(range(LANES))}
    vectors: dict[int, list[tuple[int, float]]] = {lane: [] for lane in range(LANES)}
    for values in complete.values():
        for lane, (epoch_ns, value) in values.items():
            vectors[lane].append((epoch_ns, value))
    for records in vectors.values():
        records.sort()
    return vectors, len(complete), len(samples) - len(complete)


def slot_rate(records: list[tuple[int, float]], begin_ns: int,
              end_ns: int) -> float | None:
    lower = begin_ns + int((end_ns - begin_ns) * 0.20)
    upper = begin_ns + int((end_ns - begin_ns) * 0.80)
    selected = [record for record in records if lower <= record[0] <= upper]
    if len(selected) < 3:
        return None
    total_delta = 0.0
    total_seconds = 0.0
    for (previous_ns, previous_value), (current_ns, current_value) in zip(
            selected, selected[1:]):
        if current_ns <= previous_ns:
            continue
        delta = current_value - previous_value
        if delta < 0:
            continue
        total_delta += delta
        total_seconds += (current_ns - previous_ns) / 1e9
    if total_seconds <= 0:
        return None
    return total_delta / total_seconds


def median_or_none(values: list[float]) -> float | None:
    return statistics.median(values) if values else None


def bootstrap_median_ci(values: list[float], seed: int) -> tuple[float | None, float | None]:
    if not values:
        return None, None
    rng = random.Random(seed)
    estimates = sorted(statistics.median(rng.choices(values, k=len(values)))
                       for _ in range(4000))
    return estimates[int(0.025 * (len(estimates) - 1))], estimates[int(0.975 * (len(estimates) - 1))]


def analyze_run(run_dir: Path, group: str, slot_seconds: float,
                payload_slots: int, calibration_repeats: int,
                allocation_base: str, counter: str) -> tuple[list[dict], list[dict], dict, list[dict]]:
    schedule = read_csv(run_dir / "schedule.csv")
    victim_rows = read_csv(run_dir / "victim.csv")
    vectors, complete_samples, partial_samples = read_vectors(
        run_dir / "samples.csv", counter)
    if len(victim_rows) != len(schedule):
        raise RuntimeError(f"{run_dir.name}: victim/sample schedule row count mismatch")
    slot_vectors: list[dict[int, float | None]] = []
    for index, (scheduled, actual) in enumerate(zip(schedule, victim_rows)):
        begin_ns = int(actual["begin_epoch_ns"])
        end_ns = int(actual["end_epoch_ns"])
        slot_vectors.append({
            ordinal: slot_rate(vectors[ordinal], begin_ns, end_ns)
            for ordinal in range(LANES)
        })

    calibration_rows = [
        (index, row) for index, row in enumerate(schedule)
        if row["phase"] == "calibration"
    ]
    mapping_rows: list[dict] = []
    mapping: dict[int, int] = {}
    thresholds: dict[int, float] = {}
    calibration_active_medians: dict[int, float | None] = {}
    calibration_idle_medians: dict[int, float | None] = {}

    for address_lane in range(LANES):
        active_indices = [index for index, row in calibration_rows
                          if int(row["lane"]) == address_lane and row["symbol"] == "active"]
        idle_indices = [index for index, row in calibration_rows
                        if int(row["lane"]) == address_lane and row["symbol"] == "idle"]
        response: list[float | None] = []
        active_by_ordinal: list[float | None] = []
        idle_by_ordinal: list[float | None] = []
        for ordinal in range(LANES):
            active_values = [float(slot_vectors[index][ordinal]) for index in active_indices
                             if slot_vectors[index][ordinal] is not None]
            idle_values = [float(slot_vectors[index][ordinal]) for index in idle_indices
                           if slot_vectors[index][ordinal] is not None]
            active_median = median_or_none(active_values)
            idle_median = median_or_none(idle_values)
            active_by_ordinal.append(active_median)
            idle_by_ordinal.append(idle_median)
            response.append(active_median - idle_median
                            if active_median is not None and idle_median is not None else None)
        ranked = sorted(
            ((float(value), ordinal) for ordinal, value in enumerate(response)
             if value is not None), reverse=True)
        if not ranked:
            mapping_rows.append({
                "run_id": run_dir.name, "group": group,
                "address_lane": address_lane, "address_offset_bytes": address_lane * 256,
                "mapped_vector_slot": "", "top_delta_per_s": "",
                "second_delta_per_s": "", "mapping_margin_per_s": "",
                "calibration_winner_stability": 0.0,
                "active_median_per_s": "", "idle_median_per_s": "",
                "decision_threshold_per_s": "", "calibration_valid": 0,
            })
            continue
        top_delta, top_ordinal = ranked[0]
        second_delta = ranked[1][0] if len(ranked) > 1 else 0.0
        idle_median = idle_by_ordinal[top_ordinal]
        active_median = active_by_ordinal[top_ordinal]
        threshold = ((float(idle_median) + float(active_median)) / 2.0
                     if idle_median is not None and active_median is not None else None)
        replicate_winners = []
        for index in active_indices:
            differences = []
            for ordinal in range(LANES):
                active_value = slot_vectors[index][ordinal]
                idle_values = [slot_vectors[idle_index][ordinal] for idle_index in idle_indices
                               if slot_vectors[idle_index][ordinal] is not None]
                if active_value is not None and idle_values:
                    differences.append((float(active_value) - statistics.median(idle_values), ordinal))
            if differences:
                replicate_winners.append(max(differences)[1])
        stability = (sum(winner == top_ordinal for winner in replicate_winners) /
                     len(replicate_winners) if replicate_winners else 0.0)
        calibration_valid = int(
            top_delta > 0 and top_delta > second_delta and
            stability >= 0.75 and threshold is not None)
        mapping[address_lane] = top_ordinal
        if threshold is not None:
            thresholds[address_lane] = threshold
        calibration_active_medians[address_lane] = active_median
        calibration_idle_medians[address_lane] = idle_median
        mapping_rows.append({
            "run_id": run_dir.name, "group": group,
            "address_lane": address_lane, "address_offset_bytes": address_lane * 256,
            "mapped_vector_slot": top_ordinal,
            "top_delta_per_s": top_delta,
            "second_delta_per_s": second_delta,
            "mapping_margin_per_s": top_delta - second_delta,
            "calibration_winner_stability": stability,
            "active_median_per_s": active_median,
            "idle_median_per_s": idle_median,
            "decision_threshold_per_s": threshold if threshold is not None else "",
            "calibration_valid": calibration_valid,
        })

    bijective = (
        len(mapping) == LANES and len(set(mapping.values())) == LANES and
        len(mapping_rows) == LANES and
        all(int(row["calibration_valid"]) == 1 for row in mapping_rows))
    payload_rows: list[dict] = []
    slot_correct: dict[int, list[int]] = {}
    for index, scheduled in enumerate(schedule):
        if scheduled["phase"] != "payload":
            continue
        symbol = scheduled["symbol"]
        for lane in range(LANES):
            ordinal = mapping.get(lane) if bijective else None
            feature = slot_vectors[index].get(ordinal) if ordinal is not None else None
            threshold = thresholds.get(lane)
            predicted = int(float(feature) > threshold) if feature is not None and threshold is not None else None
            expected = int(symbol[lane])
            error = int(predicted != expected) if predicted is not None else None
            if predicted is not None:
                slot_correct.setdefault(index, []).append(error)
            payload_rows.append({
                "run_id": run_dir.name, "group": group, "slot": index,
                "address_lane": lane, "address_offset_bytes": lane * 256,
                "counter_vector_slot": ordinal if ordinal is not None else "",
                "expected_bit": expected,
                "counter_rate_per_s": feature if feature is not None else "",
                "threshold_per_s": threshold if threshold is not None else "",
                "predicted_bit": predicted if predicted is not None else "",
                "bit_error": error if error is not None else "",
                "mapping_bijective": int(bijective),
            })

    decoded = [row for row in payload_rows if row["predicted_bit"] != ""]
    errors = sum(int(row["bit_error"]) for row in decoded)
    ber = errors / len(decoded) if decoded else None
    valid_words = [errors_for_slot for errors_for_slot in slot_correct.values()
                   if len(errors_for_slot) == LANES]
    word_accuracy = (sum(all(error == 0 for error in errors_for_slot)
                         for errors_for_slot in valid_words) / len(valid_words)
                     if valid_words else None)
    schedule_seconds = sum(float(row["seconds"]) for row in schedule)
    payload_seconds = slot_seconds * payload_slots
    correct_bits = len(decoded) - errors
    summary = {
        "run_id": run_dir.name, "group": group, "counter": counter,
        "status": "complete", "allocation_base": allocation_base,
        "addresses": LANES, "allocation_bytes": 8192,
        "requested_allocation_bytes": 24576,
        "address_stride_bytes": 256,
        "mapping_bijective": int(bijective),
        "mapped_address_count": len(mapping),
        "unique_counter_positions": len(set(mapping.values())),
        "calibration_valid_address_count": sum(
            int(row["calibration_valid"]) for row in mapping_rows),
        "calibration_slots_per_address": calibration_repeats * 2,
        "payload_slots": payload_slots,
        "decoded_bits": len(decoded), "bit_errors": errors,
        "ber": ber, "bit_accuracy": (1.0 - ber if ber is not None else None),
        "word_accuracy": word_accuracy,
        "nominal_offered_bps": LANES / slot_seconds,
        "payload_goodput_correct_bps": correct_bits / payload_seconds if payload_seconds else 0,
        "amortized_correct_bps_including_calibration": (
            correct_bits / schedule_seconds if schedule_seconds else 0),
        "complete_counter_samples": complete_samples,
        "partial_counter_samples": partial_samples,
        "min_mapping_margin_per_s": min(
            (float(row["mapping_margin_per_s"]) for row in mapping_rows
             if row["mapping_margin_per_s"] != ""), default=None),
        "median_calibration_winner_stability": statistics.median(
            [float(row["calibration_winner_stability"]) for row in mapping_rows]
            ) if mapping_rows else 0.0,
    }
    lane_rows = []
    for lane in range(LANES):
        rows = [row for row in decoded if int(row["address_lane"]) == lane]
        lane_errors = sum(int(row["bit_error"]) for row in rows)
        lane_rows.append({
            "run_id": run_dir.name, "group": group, "counter": counter,
            "address_lane": lane,
            "address_offset_bytes": lane * 256,
            "counter_vector_slot": mapping.get(lane, ""),
            "calibration_delta_per_s": mapping_rows[lane].get("top_delta_per_s", ""),
            "calibration_winner_stability": mapping_rows[lane]["calibration_winner_stability"],
            "decoded_bits": len(rows), "bit_errors": lane_errors,
            "ber": lane_errors / len(rows) if rows else None,
        })
    return mapping_rows, payload_rows, summary, lane_rows


def analyze_campaign(out_dir: Path, slot_seconds: float, payload_slots: int,
                     calibration_repeats: int, seed: int, counter: str) -> None:
    all_mappings: list[dict] = []
    all_payload: list[dict] = []
    summaries: list[dict] = []
    all_lanes: list[dict] = []
    for run_dir in sorted(path for path in out_dir.iterdir() if path.is_dir()):
        complete_path = run_dir / "complete.json"
        if not complete_path.is_file():
            continue
        metadata = json.loads(complete_path.read_text(encoding="utf-8"))
        allocation_base = metadata.get("allocation_base", "")
        mappings, payload, summary, lanes = analyze_run(
            run_dir, metadata["group"], slot_seconds, payload_slots,
            calibration_repeats, allocation_base, counter)
        all_mappings.extend(mappings)
        all_payload.extend(payload)
        summaries.append(summary)
        all_lanes.extend(lanes)
        write_json(run_dir / "analysis.json", summary)
    write_csv(out_dir / "address_counter_map.csv", all_mappings)
    write_csv(out_dir / "payload_decode.csv", all_payload)
    write_csv(out_dir / "run_summary.csv", summaries)
    write_csv(out_dir / "lane_run_summary.csv", all_lanes)

    lines = [
        f"# 32-lane {counter} channel feasibility",
        "",
        "Each complete run requested 24 KiB and used an 8 KiB aligned window with 32 addresses at offsets 0, 256, ..., 7936 bytes. The same window was used for address calibration and payload transmission.",
        f"The monitor was a separate process sampling all 32 {counter} VECTOR_SLOT records. Per-run mapping uses the strongest repeated active-minus-idle response; it is never reused across allocations.",
        f"Counter under test: {counter}. Payload symbols are 32 balanced bits sent in parallel by one wavefront. The sham victim executes the same dispatch schedule with all memory-load masks cleared.",
        "A VECTOR_SLOT is a profiler record position. This experiment does not establish physical TCC identity. The profiler exclusivity/permission warning is recorded in logs but is not used as an automatic run rejection rule.",
        "",
    ]
    for group in ("target", "sham"):
        rows = [row for row in summaries if row["group"] == group]
        valid = [row for row in rows if row["ber"] is not None]
        bers = [float(row["ber"]) for row in valid]
        ci_low, ci_high = bootstrap_median_ci(bers, seed ^ (0x5432 if group == "target" else 0x9876))
        median_ber = statistics.median(bers) if bers else None
        median_words = statistics.median(
            [float(row["word_accuracy"]) for row in valid
             if row["word_accuracy"] is not None]) if any(
                 row["word_accuracy"] is not None for row in valid) else None
        median_goodput = statistics.median(
            [float(row["payload_goodput_correct_bps"]) for row in valid]) if valid else None
        bijective = sum(int(row["mapping_bijective"]) for row in rows)
        lines.append(
            f"{group}: runs={len(rows)}, decoded_runs={len(valid)}, "
            f"bijective_maps={bijective}/{len(rows)}, "
            f"median_run_BER={median_ber}, run_bootstrap_CI95=[{ci_low}, {ci_high}], "
            f"median_32bit_word_accuracy={median_words}, "
            f"median_payload_goodput_correct_bps={median_goodput}.")
    lines.extend([
        "",
        f"Nominal offered rate at {slot_seconds * 1000:.1f} ms/slot: {LANES / slot_seconds:.1f} bit/s while the calibrated channel is running.",
        "Amortized throughput including the per-allocation mapping preamble is reported separately in run_summary.csv.",
        "Independent statistical unit: a complete run/allocation. Payload slots and 32 lanes within a run are repeated observations, not independent runs.",
        "",
        "Key interpretation: successful 32-way decoding requires (1) a bijective 32-address to 32-vector-position calibration within the run, (2) low held-out payload BER, and (3) near-chance sham BER. A good aggregate rate without stable per-lane decoding does not establish 32 independent lanes.",
    ])
    (out_dir / "analysis.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", type=int, default=0)
    parser.add_argument("--runs-per-group", type=int, default=8,
                        help="whole independent target and sham runs per group; default 8")
    parser.add_argument("--payload-slots", type=int, default=128,
                        help="32-bit payload vectors per run; even and balanced per lane")
    parser.add_argument("--calibration-repeats", type=int, default=4,
                        help="active and idle repetitions for each of 32 addresses")
    parser.add_argument("--slot-ms", type=int, default=50)
    parser.add_argument("--period-us", type=int, default=1000)
    parser.add_argument("--loads-per-lane-dispatch", type=int, default=128)
    parser.add_argument("--dispatches-per-slot", type=int, default=64)
    parser.add_argument("--max-lateness-us", type=float, default=5000.0,
                        help="absolute slot start/end timing tolerance; values above 5000 are exploratory and weaken the timing gate")
    parser.add_argument("--seed", type=int, default=20261223)
    parser.add_argument("--counter", choices=("TCC_REQ", "TCC_BUSY"),
                        default="TCC_REQ",
                        help="per-instance TCC counter to sample")
    parser.add_argument("--out", default=None)
    parser.add_argument("--plan-only", action="store_true")
    parser.add_argument("--build-only", action="store_true")
    parser.add_argument("--sampler-smoke-only", action="store_true",
                        help="build and run the selected TCC sampler for 5 seconds without a victim")
    args = parser.parse_args()
    if args.out is None:
        args.out = f"results/{args.counter.lower()}_32lane_01"

    if sum((args.plan_only, args.build_only, args.sampler_smoke_only)) > 1:
        parser.error("--plan-only, --build-only, and --sampler-smoke-only are mutually exclusive")

    if args.device < 0 or args.runs_per_group < 2:
        parser.error("--device must be nonnegative and --runs-per-group >= 2")
    if args.payload_slots < 16 or args.payload_slots % 2:
        parser.error("--payload-slots must be even and >= 16")
    if args.calibration_repeats < 2:
        parser.error("--calibration-repeats must be >= 2")
    if args.slot_ms < 20 or args.period_us < 100:
        parser.error("--slot-ms must be >= 20 and --period-us >= 100")
    if not (1 <= args.loads_per_lane_dispatch <= 4096):
        parser.error("--loads-per-lane-dispatch must be in 1..4096")
    if not (1 <= args.dispatches_per_slot <= 10000):
        parser.error("--dispatches-per-slot must be in 1..10000")
    if not (0 < args.max_lateness_us <= 25000):
        parser.error("--max-lateness-us must be in (0, 25000]")

    root = ROOT
    out_dir = Path(args.out).resolve()
    if out_dir == root or root not in out_dir.parents:
        parser.error("--out must be a child directory of the repository")
    calibration_slots = LANES * args.calibration_repeats * 2
    slot_seconds = args.slot_ms / 1000.0
    slots_per_run = calibration_slots + args.payload_slots
    seconds_per_run = slots_per_run * slot_seconds
    plan = {
        "experiment": out_dir.name,
        "device": args.device,
        "allocation_bytes": 8192,
        "address_count": LANES,
        "address_offsets_bytes": [lane * 256 for lane in range(LANES)],
        "counter": args.counter,
        "requested_allocation_bytes": 24576,
        "mapping": f"Each address is probed alone in the same allocation used later for payload; map each address to the {args.counter} VECTOR_SLOT with the largest repeated active-minus-idle rate. Require a bijection before claiming 32 lanes.",
        "payload": "Each payload slot is one 32-bit vector; one 64-thread gfx90a wave loads the selected 32 addresses concurrently using explicit flat_load_dword glc instructions.",
        "observer": f"separate process; device-wide {args.counter} sampler receives no schedule or payload labels",
        "controls": "sham performs identical fixed-count kernel dispatches with all load masks cleared",
        "runs_per_group": args.runs_per_group,
        "groups": ["target", "sham"],
        "calibration_repeats_per_address": args.calibration_repeats,
        "payload_slots_per_run": args.payload_slots,
        "slot_ms": args.slot_ms,
        "counter_period_us": args.period_us,
        "loads_per_active_lane_per_dispatch": args.loads_per_lane_dispatch,
        "fixed_dispatches_per_slot": args.dispatches_per_slot,
        "max_lateness_us": args.max_lateness_us,
        "nominal_offered_bps": LANES / slot_seconds,
        "scheduled_seconds_all_runs": seconds_per_run * args.runs_per_group * 2,
        "independent_unit": "a complete run/allocation; slots and lanes within a run are repeated observations",
        "physical_mapping_claim": "none; profiler vector position is not asserted to be a physical TCC identifier",
        "profiler_permission_warning": "logged as context; not automatically treated as invalid data",
        "git_commit": git_commit(),
    }
    if args.plan_only:
        print(json.dumps(plan, indent=2))
        print("Build check:")
        print(f"  python3 scripts/run_tcc_req_32lane.py --counter {args.counter} --build-only --device 0 --out results/{args.counter.lower()}_32lane_buildcheck")
        print("Experiment:")
        print(f"  python3 scripts/run_tcc_req_32lane.py --counter {args.counter} --device 0 --runs-per-group 8 --payload-slots 128 --calibration-repeats 4 --slot-ms 50 --period-us 1000 --loads-per-lane-dispatch 128 --dispatches-per-slot 64 --seed 20261223 --out results/{args.counter.lower()}_32lane_01")
        return 0
    if os.name != "posix":
        print("campaign execution requires Linux; use --plan-only on this host", file=sys.stderr)
        return 2
    if out_dir.exists():
        print(f"output already exists; choose a new directory: {out_dir}", file=sys.stderr)
        return 2
    out_dir.mkdir(parents=True)
    write_json(out_dir / "plan.json", plan)
    write_json(out_dir / "environment.json", {
        "utc_epoch": time.time(), "hostname": socket.gethostname(),
        "platform": sys.platform, **process_access_metadata(),
        "HIP_VISIBLE_DEVICES": os.environ.get("HIP_VISIBLE_DEVICES"),
        "ROCR_VISIBLE_DEVICES": os.environ.get("ROCR_VISIBLE_DEVICES"),
        "git_commit": git_commit(),
    })
    try:
        monitor_bin, victim_bin = build(out_dir)
    except Exception as exc:
        write_json(out_dir / "failed.json", {"status": "build_failed", "error": str(exc)})
        archive_path = archive(out_dir)
        print(f"BUILD_FAILED: {exc}\nArchive: {archive_path}", file=sys.stderr)
        return 1
    if args.build_only:
        write_json(out_dir / "build_complete.json", {
            "status": "build_complete", "git_commit": git_commit()})
        print(f"BUILD_COMPLETE: {out_dir / 'build.log'}")
        return 0
    if args.sampler_smoke_only:
        smoke_seconds = 5.0
        ready_path = out_dir / "sampler.ready"
        start_path = out_dir / "start_at.txt"
        sample_path = out_dir / "samples.csv"
        monitor_cmd = [
            str(monitor_bin), "--device", str(args.device),
            "--seconds", f"{smoke_seconds:.3f}",
            "--period-us", str(args.period_us),
            "--counters", args.counter, "--fast-instances",
            "--out", str(sample_path),
            "--ready-file", str(ready_path),
            "--start-file", str(start_path),
        ]
        write_json(out_dir / "sampler_smoke_command.json", {
            "command": monitor_cmd, "victim_started": False,
            "duration_seconds": smoke_seconds,
            "counter": args.counter, "git_commit": git_commit(),
        })
        start_path.write_text(f"{time.time() + 2.0:.9f}\n", encoding="utf-8")
        monitor_env = os.environ.copy()
        monitor_env["TCC_COUNTERS"] = args.counter
        try:
            with (out_dir / "sampler_smoke.log").open("w", encoding="utf-8") as log:
                result = subprocess.run(monitor_cmd, cwd=out_dir, stdout=log,
                                        stderr=subprocess.STDOUT,
                                        env=monitor_env, timeout=30)
            if result.returncode != 0:
                raise RuntimeError(f"sampler exited {result.returncode}")
            sample_rows = read_csv(sample_path) if sample_path.exists() else []
            if len(sample_rows) == 0:
                raise RuntimeError("sampler exited successfully but produced no samples")
            write_json(out_dir / "complete.json", {
                "status": "sampler_smoke_complete", "samples": len(sample_rows),
                "victim_started": False, "git_commit": git_commit(),
            })
            archive_path = archive(out_dir)
            print(f"SAMPLER_SMOKE_COMPLETE: samples={len(sample_rows)}\nArchive: {archive_path}")
            return 0
        except Exception as exc:
            write_json(out_dir / "partial.json", {
                "status": "sampler_smoke_failed", "error": str(exc),
                "victim_started": False, "git_commit": git_commit(),
            })
            archive_path = archive(out_dir)
            print(f"SAMPLER_SMOKE_FAILED: {exc}\nArchive: {archive_path}", file=sys.stderr)
            return 1

    conditions = [("target", repeat) for repeat in range(1, args.runs_per_group + 1)]
    conditions += [("sham", repeat) for repeat in range(1, args.runs_per_group + 1)]
    order = list(conditions)
    random.Random(args.seed ^ 0x32C011).shuffle(order)
    write_json(out_dir / "run_order.json", {"run_order": [f"{g}_r{r:02d}" for g, r in order]})
    completed = []
    try:
        for run_index, (group, repetition) in enumerate(order, start=1):
            run_id = f"{group}_r{repetition:02d}"
            run_dir = out_dir / run_id
            run_dir.mkdir()
            schedule = make_schedule(
                run_dir / "schedule.csv",
                args.seed + run_index * 100003 + repetition,
                args.calibration_repeats, args.payload_slots, slot_seconds)
            scheduled_seconds = len(schedule) * slot_seconds
            monitor_seconds = scheduled_seconds + 3.0
            monitor_ready = run_dir / "monitor.ready"
            victim_ready = run_dir / "victim.ready"
            start_path = run_dir / "start_at.txt"
            monitor_cmd = [
                str(monitor_bin), "--device", str(args.device),
                "--seconds", f"{monitor_seconds:.6f}",
                "--period-us", str(args.period_us),
                "--counters", args.counter, "--fast-instances",
                "--out", str(run_dir / "samples.csv"),
                "--ready-file", str(monitor_ready),
                "--start-file", str(start_path),
            ]
            victim_cmd = [
                str(victim_bin), str(args.device), group,
                str(run_dir / "schedule.csv"), str(start_path),
                str(victim_ready), str(run_dir / "victim.csv"),
                str(args.loads_per_lane_dispatch),
                str(args.dispatches_per_slot), f"{args.max_lateness_us:.3f}",
            ]
            write_json(run_dir / "commands.json", {
                "monitor": monitor_cmd, "victim": victim_cmd,
                "monitor_receives_schedule_or_labels": False,
                "target_payload_uses_32_bit_masks": group == "target",
                "sham_payload_load_mask": 0 if group == "sham" else None,
            })
            print(f"[{run_index}/{len(order)}] {run_id}: 32-address calibration + {args.payload_slots} parallel payload vectors",
                  flush=True)
            monitor = victim = None
            try:
                with (run_dir / "monitor.log").open("w", encoding="utf-8") as monitor_log, \
                     (run_dir / "victim.log").open("w", encoding="utf-8") as victim_log:
                    monitor_env = os.environ.copy()
                    monitor_env["TCC_COUNTERS"] = args.counter
                    monitor = subprocess.Popen(
                        monitor_cmd, cwd=run_dir, stdout=monitor_log,
                        stderr=subprocess.STDOUT, env=monitor_env)
                    wait_ready(monitor_ready, monitor, 120, f"{args.counter} sampler")
                    victim = subprocess.Popen(
                        victim_cmd, cwd=run_dir, stdout=victim_log,
                        stderr=subprocess.STDOUT)
                    wait_ready(victim_ready, victim, 120, "32-lane victim")
                    start_epoch = time.time() + 3.0
                    start_path.write_text(f"{start_epoch:.9f}\n", encoding="utf-8")
                    timeout = monitor_seconds + 180.0
                    monitor_code = monitor.wait(timeout=timeout)
                    victim_code = victim.wait(timeout=timeout)
                    if monitor_code or victim_code:
                        raise RuntimeError(
                            f"sampler_exit={monitor_code}, victim_exit={victim_code}")
                victim_rows = read_csv(run_dir / "victim.csv")
                if len(victim_rows) != len(schedule):
                    raise RuntimeError(f"{run_id}: victim logged {len(victim_rows)}/{len(schedule)} slots")
                for scheduled, actual in zip(schedule, victim_rows):
                    if (actual["phase"] != scheduled["phase"] or
                            int(actual["lane"]) != int(scheduled["lane"]) or
                            int(actual["replicate"]) != int(scheduled["replicate"]) or
                            actual["symbol"] != scheduled["symbol"] or
                            int(actual["dispatches"]) != args.dispatches_per_slot):
                        raise RuntimeError(f"{run_id}: victim schedule/dose mismatch at slot {scheduled['slot']}")
                    if float(actual["slot_lateness_us"]) > args.max_lateness_us:
                        raise RuntimeError(f"{run_id}: slot {scheduled['slot']} timing overrun")
                allocation_base = ""
                for token in (run_dir / "victim.log").read_text(
                        encoding="utf-8", errors="replace").split():
                    if token.startswith("allocation_base="):
                        allocation_base = token.split("=", 1)[1]
                        break
                if not allocation_base:
                    raise RuntimeError(f"{run_id}: allocation base missing from victim.log")
                begin_drifts_us = [
                    abs(int(row["begin_epoch_ns"]) -
                        int((start_epoch + index * slot_seconds) * 1e9)) / 1000.0
                    for index, row in enumerate(victim_rows)
                ]
                max_begin_drift_us = max(begin_drifts_us, default=0.0)
                if max_begin_drift_us > args.max_lateness_us:
                    raise RuntimeError(
                        f"{run_id}: slot start drift {max_begin_drift_us:.1f} us exceeds limit")
                result = {
                    "run_id": run_id, "group": group, "counter": args.counter, "status": "complete",
                    "start_epoch": start_epoch, "allocation_base": allocation_base,
                    "allocation_bytes": 8192,
                    "addresses": LANES, "address_stride_bytes": 256,
                    "requested_allocation_bytes": 24576,
                    "calibration_repeats": args.calibration_repeats,
                    "payload_slots": args.payload_slots,
                    "slot_seconds": slot_seconds,
                    "scheduled_seconds": scheduled_seconds,
                    "max_abs_slot_begin_drift_us": max_begin_drift_us,
                    "max_slot_lateness_us": max(
                        float(row["slot_lateness_us"]) for row in victim_rows),
                    "git_commit": git_commit(),
                }
                write_json(run_dir / "complete.json", result)
                completed.append(result)
                print(f"[{run_index}/{len(order)}] {run_id}: complete; allocation {allocation_base}", flush=True)
            finally:
                terminate(victim)
                terminate(monitor)
    except Exception as exc:
        write_json(out_dir / "partial.json", {
            "status": "partial", "completed_runs": len(completed),
            "expected_runs": len(order), "error": str(exc),
        })
        archive_path = archive(out_dir)
        print(f"PARTIAL: {out_dir}\nERROR: {exc}\nArchive: {archive_path}", file=sys.stderr)
        return 1

    try:
        analyze_campaign(out_dir, slot_seconds, args.payload_slots,
                         args.calibration_repeats, args.seed, args.counter)
    except Exception as exc:
        write_json(out_dir / "analysis_failed.json", {"error": str(exc)})
        archive_path = archive(out_dir)
        print(f"RUNS_COMPLETE_ANALYSIS_FAILED: {exc}\nArchive: {archive_path}", file=sys.stderr)
        return 1
    write_json(out_dir / "complete.json", {
        "status": "complete", "completed_runs": len(completed),
        "expected_runs": len(order), "groups": ["target", "sham"],
        "counter": args.counter,
        "git_commit": git_commit(),
    })
    archive_path = archive(out_dir)
    print(f"Complete: {out_dir}\nAnalysis: {out_dir / 'analysis.txt'}\nArchive: {archive_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
