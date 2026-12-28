#!/usr/bin/env python3
"""Analyze per-run public-preamble calibration and held-out multi-lane TCC_BUSY payload."""

from __future__ import annotations

import argparse
import json
import statistics
from pathlib import Path

import analyze_tcc_busy_two_lane as common


def infer_lanes(plan: dict) -> int:
    if "lanes" in plan:
        return int(plan["lanes"])
    offsets = plan.get("address_offsets_bytes", {})
    if isinstance(offsets, dict) and offsets:
        return len(offsets)
    raise ValueError("plan has neither lanes nor address_offsets_bytes")


def lane_names(lanes: int) -> list[str]:
    return [f"lane{lane}" for lane in range(lanes)]


def write_rows(path: Path, rows: list[dict]) -> None:
    if rows:
        common.write_csv(path, rows)


def collect_rows(root: Path, plan: dict,
                 lanes: int) -> tuple[list[dict], list[dict]]:
    rows: list[dict] = []
    quality: list[dict] = []
    timing_tolerance_us = float(
        plan.get("max_slot_jitter_us", plan.get("max_slot_lateness_us", 5000.0)))
    for run_dir in sorted(path for path in root.iterdir() if path.is_dir()):
        complete_path = run_dir / "complete.json"
        if not complete_path.is_file():
            continue
        metadata = json.loads(complete_path.read_text(encoding="utf-8"))
        if metadata.get("status") != "complete":
            continue
        schedule = common.read_csv(run_dir / "schedule.csv")
        vectors, aggregate_records, partial = common.read_vectors(
            run_dir / "samples.csv")
        allocation_base = common.read_allocation_base(run_dir / "victim.log")
        vector_timestamps = {
            position: [record[1] for record in records]
            for position, records in vectors.items()
        }
        monitor_log = run_dir / "monitor.log"
        profiler_permission_warning = (
            monitor_log.is_file() and
            common.PROFILER_PERMISSION_WARNING in monitor_log.read_text(
                encoding="utf-8", errors="replace"))
        start_ns = int(float(metadata["start_epoch"]) * 1e9)
        victim_rows = common.read_csv(run_dir / "victim.csv")
        if len(victim_rows) != len(schedule):
            raise ValueError(
                f"{run_dir.name}: victim logged {len(victim_rows)}/{len(schedule)} slots")
        begin_drifts_us = []
        lateness_us = []
        for index, victim_row in enumerate(victim_rows):
            duration_ns = int(float(schedule[index]["seconds"]) * 1e9)
            expected_begin_ns = start_ns + index * duration_ns
            begin_drifts_us.append(
                (int(victim_row["begin_epoch_ns"]) - expected_begin_ns) / 1000.0)
            lateness_us.append(float(victim_row["slot_lateness_us"]))
        max_abs_begin_drift_us = max(
            (abs(value) for value in begin_drifts_us), default=float("inf"))
        max_slot_lateness_us = max(lateness_us, default=float("inf"))
        # Begin drift is recorded for diagnosis; only an end-of-slot
        # overrun invalidates timing in the shared-clock protocol.
        timing_valid = max_slot_lateness_us <= timing_tolerance_us
        reset_count = 0
        valid_slots = 0
        for index, slot in enumerate(schedule):
            duration_ns = int(float(slot["seconds"]) * 1e9)
            phase = slot.get("phase", "all")
            symbol = slot["symbol"]
            if len(symbol) != lanes:
                raise ValueError(
                    f"{run_dir.name}: symbol {symbol!r} does not have {lanes} lanes")
            begin_ns = start_ns + index * duration_ns
            lower_ns = begin_ns + duration_ns // 5
            upper_ns = begin_ns + 4 * duration_ns // 5
            any_feature = False
            for position in range(32):
                feature, count, span, resets = common.slot_rate(
                    vectors.get(position, []), lower_ns, upper_ns,
                    vector_timestamps.get(position, []))
                reset_count += resets
                any_feature = any_feature or feature is not None
                row = {
                    "run_id": run_dir.name,
                    "group": metadata["group"],
                    "allocation_base": allocation_base,
                    "lanes": lanes,
                    "slot": index,
                    "phase": phase,
                    "symbol": symbol,
                    "active_address_count": symbol.count("1"),
                    "counter_position": position,
                    "busy_delta_per_s": feature,
                    "intervals": count,
                    "timing_valid": timing_valid,
                }
                for lane in range(lanes):
                    row[f"lane{lane}_label"] = int(symbol[lane])
                rows.append(row)
            valid_slots += int(any_feature)
        quality.append({
            "run_id": run_dir.name,
            "group": metadata["group"],
            "allocation_base": allocation_base,
            "sample_vectors": len({sample for values in vectors.values()
                                    for sample, _, _ in values}),
            "complete_32_record_samples": len(aggregate_records),
            "partial_vectors": partial,
            "target_vector_slots_present": all(
                bool(vectors.get(position)) for position in range(32)),
            "counter_negative_resets": reset_count,
            "profiler_permission_warning": profiler_permission_warning,
            "max_abs_slot_begin_drift_us": max_abs_begin_drift_us,
            "max_slot_lateness_us": max_slot_lateness_us,
            "timing_tolerance_us": timing_tolerance_us,
            "timing_valid": timing_valid,
            "valid_slots": valid_slots,
        })
    return rows, quality


def by_run_slots(rows: list[dict], lanes: int) -> dict[tuple[str, str], dict]:
    by_run: dict[tuple[str, str], dict] = {}
    for row in rows:
        if not row["timing_valid"]:
            continue
        run = by_run.setdefault((row["run_id"], row["group"]), {
            "allocation_base": row["allocation_base"], "slots": {}})
        slot = int(row["slot"])
        item = run["slots"].setdefault(slot, {
            "phase": row.get("phase", "all"),
            "symbol": row["symbol"],
            "labels": [int(row[f"lane{lane}_label"]) for lane in range(lanes)],
            "features": {},
        })
        if row["busy_delta_per_s"] is not None:
            item["features"][int(row["counter_position"])] = float(
                row["busy_delta_per_s"])
    return by_run


def candidates_for_lane(slots: dict[int, dict], lanes: int, lane: int,
                        slot_limit: int | None = None,
                        minimum_per_class: int = 2
                        ) -> tuple[int, float, float, int, int] | None:
    values_by_position: list[tuple[float, int, float, float, int, int]] = []
    for position in range(32):
        values = {0: [], 1: []}
        for slot_index, item in slots.items():
            if item["phase"] != "preamble":
                continue
            if slot_limit is not None and slot_index >= slot_limit:
                continue
            if any(item["labels"][other] != 0
                   for other in range(lanes) if other != lane):
                continue
            feature = item["features"].get(position)
            if feature is not None:
                values[item["labels"][lane]].append(feature)
        if (len(values[0]) < minimum_per_class or
                len(values[1]) < minimum_per_class):
            continue
        center0 = statistics.median(values[0])
        center1 = statistics.median(values[1])
        values_by_position.append(
            (abs(center1 - center0), position, center0, center1,
             len(values[0]), len(values[1])))
    if not values_by_position:
        return None
    _, position, center0, center1, n0, n1 = max(
        values_by_position, key=lambda item: (item[0], -item[1]))
    return position, center0, center1, n0, n1


def decode_runs(rows: list[dict], lanes: int) -> list[dict]:
    output = []
    by_run = by_run_slots(rows, lanes)
    for (run_id, group), run in sorted(by_run.items()):
        slots = run["slots"]
        fits = {}
        for lane in range(lanes):
            candidate = candidates_for_lane(slots, lanes, lane, None, 2)
            if candidate is None:
                fits[lane] = None
                continue
            position, center0, center1, n0, n1 = candidate
            fits[lane] = {
                "position": position,
                "center0": center0,
                "center1": center1,
                "threshold": (center0 + center1) / 2.0,
                "active_is_higher": center1 > center0,
                "separation": abs(center1 - center0),
                "calibration_n0": n0,
                "calibration_n1": n1,
            }
        result = {
            "run_id": run_id, "group": group,
            "allocation_base": run["allocation_base"], "lanes": lanes,
            "preamble_slots": sum(item["phase"] == "preamble"
                                    for item in slots.values()),
            "payload_slots": sum(item["phase"] == "payload"
                                  for item in slots.values()),
        }
        selected_positions = [fits[lane]["position"] if fits[lane] else None
                              for lane in range(lanes)]
        result["selected_positions_bijective"] = (
            all(position is not None for position in selected_positions) and
            len(set(selected_positions)) == lanes)
        slot_predictions: dict[int, dict[int, int]] = {}
        for lane in range(lanes):
            fit = fits[lane]
            payload_errors = payload_count = 0
            if fit is not None:
                for slot_index, item in slots.items():
                    if item["phase"] != "payload":
                        continue
                    value = item["features"].get(fit["position"])
                    if value is None:
                        continue
                    prediction = int(value > fit["threshold"] if fit[
                        "active_is_higher"] else value < fit["threshold"])
                    payload_errors += int(prediction != item["labels"][lane])
                    payload_count += 1
                    slot_predictions.setdefault(slot_index, {})[lane] = prediction
            result.update({
                f"lane{lane}_position": fit["position"] if fit else "",
                f"lane{lane}_separation_per_s": fit["separation"] if fit else "",
                f"lane{lane}_preamble_median_idle": fit["center0"] if fit else "",
                f"lane{lane}_preamble_median_active": fit["center1"] if fit else "",
                f"lane{lane}_calibration_n_idle": fit["calibration_n0"] if fit else 0,
                f"lane{lane}_calibration_n_active": fit["calibration_n1"] if fit else 0,
                f"lane{lane}_payload_errors": payload_errors,
                f"lane{lane}_payload_BER": (payload_errors / payload_count
                                             if payload_count else ""),
                f"lane{lane}_payload_slots": payload_count,
            })
        symbol_errors = symbol_count = 0
        for slot_index, predictions in slot_predictions.items():
            if len(predictions) != lanes:
                continue
            decoded = "".join(str(predictions[lane]) for lane in range(lanes))
            symbol_errors += int(decoded != slots[slot_index]["symbol"])
            symbol_count += 1
        result["payload_symbol_errors"] = symbol_errors
        result["payload_symbol_accuracy"] = (
            1.0 - symbol_errors / symbol_count if symbol_count else "")
        result["payload_symbol_slots"] = symbol_count
        output.append(result)
    return output


def split_calibration_decode(rows: list[dict], lanes: int,
                              preamble_slots: int) -> list[dict]:
    discovery_slots = preamble_slots // 2
    by_run = by_run_slots(rows, lanes)
    output = []
    for (run_id, group), run in sorted(by_run.items()):
        slots = run["slots"]
        fits = {}
        for lane in range(lanes):
            candidate = candidates_for_lane(
                slots, lanes, lane, discovery_slots, 4)
            if candidate is None:
                fits[lane] = None
                continue
            position, center0, center1, _, _ = candidate
            fits[lane] = {
                "position": position,
                "threshold": (center0 + center1) / 2.0,
                "active_is_higher": center1 > center0,
                "discovery_separation": abs(center1 - center0),
            }
        result = {"run_id": run_id, "group": group, "lanes": lanes,
                  "discovery_slots": discovery_slots,
                  "confirmation_slots": preamble_slots - discovery_slots}
        selected_positions = [fits[lane]["position"] if fits[lane] else None
                              for lane in range(lanes)]
        result["selected_positions_bijective"] = (
            all(position is not None for position in selected_positions) and
            len(set(selected_positions)) == lanes)
        predictions: dict[int, dict[int, int]] = {}
        for lane in range(lanes):
            fit = fits[lane]
            phase_values = {"confirm": [[], 0], "payload": [[], 0]}
            if fit is not None:
                for slot_index, item in slots.items():
                    if item["phase"] == "preamble":
                        if slot_index < discovery_slots:
                            continue
                        phase = "confirm"
                    else:
                        phase = item["phase"]
                    if phase not in phase_values:
                        continue
                    value = item["features"].get(fit["position"])
                    if value is None:
                        continue
                    predicted = int(
                        value > fit["threshold"] if fit["active_is_higher"]
                        else value < fit["threshold"])
                    phase_values[phase][1] += 1
                    phase_values[phase][0].append(
                        int(predicted != item["labels"][lane]))
                    if phase in ("confirm", "payload"):
                        predictions.setdefault(slot_index, {})[lane] = predicted
            result.update({
                f"lane{lane}_position": fit["position"] if fit else "",
                f"lane{lane}_discovery_separation_per_s": (
                    fit["discovery_separation"] if fit else ""),
                f"lane{lane}_confirm_BER": (
                    sum(phase_values["confirm"][0]) / phase_values["confirm"][1]
                    if phase_values["confirm"][1] else ""),
                f"lane{lane}_confirm_slots": phase_values["confirm"][1],
                f"lane{lane}_payload_BER": (
                    sum(phase_values["payload"][0]) / phase_values["payload"][1]
                    if phase_values["payload"][1] else ""),
                f"lane{lane}_payload_slots": phase_values["payload"][1],
            })
        for phase_name in ("confirm", "payload"):
            errors = count = 0
            for slot_index, predicted in predictions.items():
                item = slots[slot_index]
                if phase_name == "confirm":
                    is_phase = (item["phase"] == "preamble" and
                                 slot_index >= discovery_slots)
                else:
                    is_phase = item["phase"] == "payload"
                if not is_phase or len(predicted) != lanes:
                    continue
                decoded = "".join(str(predicted[lane]) for lane in range(lanes))
                errors += int(decoded != item["symbol"])
                count += 1
            result[f"{phase_name}_symbol_accuracy"] = (
                1.0 - errors / count if count else "")
            result[f"{phase_name}_symbol_slots"] = count
        output.append(result)
    return output


def report_lines(rows: list[dict], lanes: int) -> list[str]:
    chance = 1.0 / (2 ** lanes)
    lines = [
        f"# TCC_BUSY {lanes}-lane preamble validation",
        "",
        "The decoder selects one returned counter position per lane and fits thresholds using only the public preamble, with all other lanes idle. It decodes payload slots without using payload labels; payload labels are used only for scoring.",
        f"The independent unit is a complete victim allocation/run. Counter positions are returned vector slots and are not verified physical TCC IDs. Exact-chance baseline for a {lanes}-bit symbol is {chance}.",
        "This is a same-UID, synchronized synthetic workload. It tests calibrated multi-lane feasibility, not a fully unsynchronized attack or recovery of an application secret.",
        "",
    ]
    for group in sorted({row["group"] for row in rows}):
        subset = [row for row in rows if row["group"] == group]
        ber_values = {}
        ci_values = {}
        for lane in range(lanes):
            values = [float(row[f"lane{lane}_payload_BER"]) for row in subset
                      if row[f"lane{lane}_payload_BER"] != ""]
            ber_values[lane] = values
            ci_values[lane] = common.bootstrap_median_ci(
                values, 20261251 + lanes * 100 + len(group) + lane)
        accuracy = [float(row["payload_symbol_accuracy"]) for row in subset
                    if row["payload_symbol_accuracy"] != ""]
        ci_accuracy = common.bootstrap_median_ci(
            accuracy, 20261253 + lanes * 100 + len(group))
        positions = []
        for lane in range(lanes):
            counts: dict[int, int] = {}
            for row in subset:
                if row[f"lane{lane}_position"] != "":
                    position = int(row[f"lane{lane}_position"])
                    counts[position] = counts.get(position, 0) + 1
            positions.append(dict(sorted(counts.items())))
        lane_text = "; ".join(
            f"lane{lane}={common.median(ber_values[lane])} CI95={ci_values[lane]}"
            for lane in range(lanes))
        bijective = sum(bool(row.get("selected_positions_bijective"))
                         for row in subset)
        lines.append(
            f"- {group}: runs={len(subset)}, positions_bijective={bijective}/{len(subset)}, "
            f"median payload BER {lane_text}; "
            f"median exact {lanes}-bit accuracy={common.median(accuracy)} "
            f"CI95={ci_accuracy}; selected positions " +
            ", ".join(f"lane{lane}={positions[lane]}" for lane in range(lanes)) + ".")
        for row in subset:
            ber_text = "/".join(str(row[f"lane{lane}_payload_BER"])
                                for lane in range(lanes))
            position_text = "/".join(str(row[f"lane{lane}_position"])
                                     for lane in range(lanes))
            lines.append(
                f"  - {row['run_id']}: positions={position_text}, BER={ber_text}, "
                f"exact={row['payload_symbol_accuracy']} "
                f"({row['payload_symbol_slots']} payload symbols)")
    return lines


def split_report_lines(rows: list[dict], lanes: int,
                        preamble_slots: int) -> list[str]:
    discovery = preamble_slots // 2
    chance = 1.0 / (2 ** lanes)
    lines = [
        f"# Split-preamble calibration diagnostic ({lanes} lanes)",
        "",
        f"Counter position and threshold are selected using only preamble slots 0-{discovery - 1}. "
        f"Slots {discovery}-{preamble_slots - 1} are a calibration confirmation set; payload slots remain held out. "
        f"The whole run is the independent unit; exact-chance baseline is {chance}.",
        "",
    ]
    for group in sorted({row["group"] for row in rows}):
        subset = [row for row in rows if row["group"] == group]
        metrics = ["confirm_symbol_accuracy", "payload_symbol_accuracy"]
        for lane in range(lanes):
            metrics.extend([f"lane{lane}_confirm_BER", f"lane{lane}_payload_BER"])
        for metric in metrics:
            values = [float(row[metric]) for row in subset if row[metric] != ""]
            lines.append(f"- {group} {metric}: n={len(values)}, "
                         f"median={common.median(values)}")
        for row in subset:
            position_text = "/".join(str(row[f"lane{lane}_position"])
                                     for lane in range(lanes))
            confirm_text = "/".join(str(row[f"lane{lane}_confirm_BER"])
                                    for lane in range(lanes))
            payload_text = "/".join(str(row[f"lane{lane}_payload_BER"])
                                    for lane in range(lanes))
            lines.append(
                f"  - {row['run_id']}: positions={position_text}, "
                f"confirm BER={confirm_text}, payload BER={payload_text}, "
                f"exact confirm/payload={row['confirm_symbol_accuracy']}/"
                f"{row['payload_symbol_accuracy']}")
    return lines


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("campaign_dir", type=Path)
    args = parser.parse_args()
    root = args.campaign_dir.resolve()
    if not root.is_dir() or not (root / "plan.json").is_file():
        parser.error(f"campaign directory must contain plan.json: {root}")
    plan = json.loads((root / "plan.json").read_text(encoding="utf-8"))
    try:
        lanes = infer_lanes(plan)
    except ValueError as exc:
        parser.error(str(exc))
    if lanes < 1 or lanes > 32:
        parser.error("this analyzer supports 1..32 lanes")
    preamble_slots = int(plan["preamble_slots"])
    if preamble_slots < 2:
        parser.error("preamble_slots must be at least 2")
    rows, quality = collect_rows(root, plan, lanes)
    decoded = decode_runs(rows, lanes)
    split_decoded = split_calibration_decode(rows, lanes, preamble_slots)
    write_rows(root / "preamble_payload_decoder.csv", decoded)
    (root / "preamble_payload_analysis.txt").write_text(
        "\n".join(report_lines(decoded, lanes)) + "\n", encoding="utf-8")
    write_rows(root / "run_quality.csv", quality)
    write_rows(root / "preamble_split_decoder.csv", split_decoded)
    (root / "preamble_split_analysis.txt").write_text(
        "\n".join(split_report_lines(split_decoded, lanes, preamble_slots)) + "\n",
        encoding="utf-8")
    print(root / "preamble_payload_analysis.txt")
    print(root / "preamble_split_analysis.txt")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
