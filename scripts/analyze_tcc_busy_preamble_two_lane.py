#!/usr/bin/env python3
"""Analyze public-preamble calibration and held-out two-lane payload slots."""

from __future__ import annotations

import argparse
import csv
import statistics
from pathlib import Path

import analyze_tcc_busy_two_lane as common


def write_rows(path: Path, rows: list[dict]) -> None:
    if not rows:
        return
    fields = list(dict.fromkeys(key for row in rows for key in row))
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields,
                                extrasaction="ignore", lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def decode_runs(rows: list[dict]) -> list[dict]:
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
            "lane0_label": int(row["lane0_label"]),
            "lane1_label": int(row["lane1_label"]),
            "features": {},
        })
        if row["busy_delta_per_s"] is not None:
            item["features"][int(row["counter_position"])] = float(
                row["busy_delta_per_s"])

    output = []
    for (run_id, group), run in sorted(by_run.items()):
        slots = run["slots"]
        fits = {}
        for lane in ("lane0", "lane1"):
            label_key = f"{lane}_label"
            other_key = "lane1_label" if lane == "lane0" else "lane0_label"
            candidates = []
            for position in range(32):
                values = {0: [], 1: []}
                for item in slots.values():
                    if item["phase"] != "preamble" or item[other_key] != 0:
                        continue
                    feature = item["features"].get(position)
                    if feature is not None:
                        values[item[label_key]].append(feature)
                if len(values[0]) < 2 or len(values[1]) < 2:
                    continue
                center0 = statistics.median(values[0])
                center1 = statistics.median(values[1])
                candidates.append((abs(center1 - center0), position,
                                   center0, center1, len(values[0]),
                                   len(values[1])))
            if not candidates:
                fits[lane] = None
            else:
                _, position, center0, center1, n0, n1 = max(
                    candidates, key=lambda item: (item[0], -item[1]))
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

        result = {"run_id": run_id, "group": group,
                  "allocation_base": run["allocation_base"],
                  "preamble_slots": sum(item["phase"] == "preamble"
                                         for item in slots.values()),
                  "payload_slots": sum(item["phase"] == "payload"
                                        for item in slots.values())}
        slot_predictions: dict[int, dict[str, int]] = {}
        for lane in ("lane0", "lane1"):
            fit = fits[lane]
            label_key = f"{lane}_label"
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
                    payload_errors += int(prediction != item[label_key])
                    payload_count += 1
                    slot_predictions.setdefault(slot_index, {})[lane] = prediction
            result.update({
                f"{lane}_position": fit["position"] if fit else "",
                f"{lane}_separation_per_s": fit["separation"] if fit else "",
                f"{lane}_preamble_median_idle": fit["center0"] if fit else "",
                f"{lane}_preamble_median_active": fit["center1"] if fit else "",
                f"{lane}_calibration_n_idle": fit["calibration_n0"] if fit else 0,
                f"{lane}_calibration_n_active": fit["calibration_n1"] if fit else 0,
                f"{lane}_payload_BER": (payload_errors / payload_count
                                        if payload_count else ""),
                f"{lane}_payload_slots": payload_count,
            })

        symbol_errors = symbol_count = 0
        for slot_index, predictions in slot_predictions.items():
            if set(predictions) != {"lane0", "lane1"}:
                continue
            symbol = slots[slot_index]["symbol"]
            decoded = f"{predictions['lane0']}{predictions['lane1']}"
            symbol_errors += int(decoded != symbol)
            symbol_count += 1
        result["payload_symbol_accuracy"] = (
            1.0 - symbol_errors / symbol_count if symbol_count else "")
        result["payload_symbol_slots"] = symbol_count
        output.append(result)
    return output


def split_calibration_decode(rows: list[dict]) -> list[dict]:
    """Fit from preamble slots 0..31 only; hold out the rest of the preamble and payload."""
    by_run: dict[tuple[str, str], dict[int, dict]] = {}
    for row in rows:
        if not row["timing_valid"]:
            continue
        run = by_run.setdefault((row["run_id"], row["group"]), {})
        slot = int(row["slot"])
        item = run.setdefault(slot, {
            "phase": row["phase"], "symbol": row["symbol"],
            "lane0_label": int(row["lane0_label"]),
            "lane1_label": int(row["lane1_label"]), "features": {}})
        if row["busy_delta_per_s"] is not None:
            item["features"][int(row["counter_position"])] = float(
                row["busy_delta_per_s"])

    output = []
    for (run_id, group), slots in sorted(by_run.items()):
        fits = {}
        for lane in ("lane0", "lane1"):
            label_key = f"{lane}_label"
            other_key = "lane1_label" if lane == "lane0" else "lane0_label"
            candidates = []
            for position in range(32):
                values = {0: [], 1: []}
                for slot_index, item in slots.items():
                    if (item["phase"] != "preamble" or slot_index >= 32 or
                            item[other_key] != 0):
                        continue
                    feature = item["features"].get(position)
                    if feature is not None:
                        values[item[label_key]].append(feature)
                if len(values[0]) < 4 or len(values[1]) < 4:
                    continue
                center0 = statistics.median(values[0])
                center1 = statistics.median(values[1])
                candidates.append((abs(center1 - center0), position,
                                   center0, center1))
            if not candidates:
                fits[lane] = None
            else:
                _, position, center0, center1 = max(
                    candidates, key=lambda item: (item[0], -item[1]))
                fits[lane] = {
                    "position": position,
                    "threshold": (center0 + center1) / 2.0,
                    "active_is_higher": center1 > center0,
                    "discovery_separation": abs(center1 - center0),
                }

        result = {"run_id": run_id, "group": group}
        predictions: dict[int, dict[str, int]] = {}
        for lane in ("lane0", "lane1"):
            fit = fits[lane]
            label_key = f"{lane}_label"
            phase_values = {"confirm": [[], 0], "payload": [[], 0]}
            if fit is not None:
                for slot_index, item in slots.items():
                    phase = ("confirm" if item["phase"] == "preamble" and
                             slot_index >= 32 else item["phase"])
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
                        int(predicted != item[label_key]))
                    if phase == "confirm" or phase == "payload":
                        predictions.setdefault(slot_index, {})[lane] = predicted
            result.update({
                f"{lane}_position": fit["position"] if fit else "",
                f"{lane}_discovery_separation_per_s": (
                    fit["discovery_separation"] if fit else ""),
                f"{lane}_confirm_BER": (
                    sum(phase_values["confirm"][0]) / phase_values["confirm"][1]
                    if phase_values["confirm"][1] else ""),
                f"{lane}_confirm_slots": phase_values["confirm"][1],
                f"{lane}_payload_BER": (
                    sum(phase_values["payload"][0]) / phase_values["payload"][1]
                    if phase_values["payload"][1] else ""),
                f"{lane}_payload_slots": phase_values["payload"][1],
            })

        for phase_name, predicate in (
                ("confirm", lambda item, slot: item["phase"] == "preamble" and slot >= 32),
                ("payload", lambda item, slot: item["phase"] == "payload")):
            errors = count = 0
            for slot_index, predicted in predictions.items():
                item = slots[slot_index]
                if not predicate(item, slot_index) or set(predicted) != {"lane0", "lane1"}:
                    continue
                decoded = f"{predicted['lane0']}{predicted['lane1']}"
                errors += int(decoded != item["symbol"])
                count += 1
            result[f"{phase_name}_symbol_accuracy"] = (
                1.0 - errors / count if count else "")
            result[f"{phase_name}_symbol_slots"] = count
        output.append(result)
    return output


def split_report_lines(rows: list[dict]) -> list[str]:
    lines = [
        "# Split-preamble calibration diagnostic",
        "",
        "Counter position and threshold are selected using only preamble slots 0-31. Slots 32-63 are a calibration confirmation set; payload slots 64-127 remain held out. The whole run is the independent unit.",
        "",
    ]
    for group in sorted({row["group"] for row in rows}):
        subset = [row for row in rows if row["group"] == group]
        for metric in ("confirm_symbol_accuracy", "payload_symbol_accuracy",
                       "lane0_confirm_BER", "lane1_confirm_BER",
                       "lane0_payload_BER", "lane1_payload_BER"):
            values = [float(row[metric]) for row in subset
                      if row[metric] != ""]
            lines.append(f"- {group} {metric}: n={len(values)}, "
                         f"median={common.median(values)}")
        for row in subset:
            lines.append(
                f"  - {row['run_id']}: positions={row['lane0_position']}/{row['lane1_position']}, "
                f"confirm BER={row['lane0_confirm_BER']}/{row['lane1_confirm_BER']}, "
                f"payload BER={row['lane0_payload_BER']}/{row['lane1_payload_BER']}, "
                f"exact confirm/payload={row['confirm_symbol_accuracy']}/"
                f"{row['payload_symbol_accuracy']}")
    return lines


def report_lines(rows: list[dict]) -> list[str]:
    lines = [
        "# TCC_BUSY two-lane preamble validation",
        "",
        "The decoder selects one returned counter position per lane and fits thresholds using only the public preamble, with the other lane idle. It decodes payload slots without using payload labels; payload labels are used only for scoring.",
        "The independent unit is a complete victim allocation/run. Counter positions are returned vector slots and are not verified physical TCC IDs.",
        "This is a same-UID, synchronized synthetic workload. It tests calibrated two-lane feasibility, not a fully unsynchronized attack or recovery of an application secret.",
        "",
    ]
    groups = sorted({row["group"] for row in rows})
    for group in groups:
        subset = [row for row in rows if row["group"] == group]
        ber0 = [float(row["lane0_payload_BER"]) for row in subset
                if row["lane0_payload_BER"] != ""]
        ber1 = [float(row["lane1_payload_BER"]) for row in subset
                if row["lane1_payload_BER"] != ""]
        accuracy = [float(row["payload_symbol_accuracy"]) for row in subset
                    if row["payload_symbol_accuracy"] != ""]
        ci0 = common.bootstrap_median_ci(ber0, 20261251 + len(group))
        ci1 = common.bootstrap_median_ci(ber1, 20261252 + len(group))
        cis = common.bootstrap_median_ci(accuracy, 20261253 + len(group))
        pos0: dict[int, int] = {}
        pos1: dict[int, int] = {}
        for row in subset:
            if row["lane0_position"] != "":
                p = int(row["lane0_position"])
                pos0[p] = pos0.get(p, 0) + 1
            if row["lane1_position"] != "":
                p = int(row["lane1_position"])
                pos1[p] = pos1.get(p, 0) + 1
        lines.append(
            f"- {group}: runs={len(subset)}, median payload BER lane0={common.median(ber0)} CI95={ci0}, lane1={common.median(ber1)} CI95={ci1}; median exact two-bit accuracy={common.median(accuracy)} CI95={cis}; selected positions lane0={dict(sorted(pos0.items()))}, lane1={dict(sorted(pos1.items()))}.")
        for row in subset:
            lines.append(
                f"  - {row['run_id']}: positions={row['lane0_position']}/{row['lane1_position']}, BER={row['lane0_payload_BER']}/{row['lane1_payload_BER']}, exact={row['payload_symbol_accuracy']} ({row['payload_symbol_slots']} payload symbols)")
    return lines


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("campaign_dir", type=Path)
    args = parser.parse_args()
    root = args.campaign_dir.resolve()
    if not root.is_dir() or not (root / "plan.json").is_file():
        parser.error(f"campaign directory must contain plan.json: {root}")
    _, quality, counter_rows = common.collect_slots(root)
    decoded = decode_runs(counter_rows)
    split_decoded = split_calibration_decode(counter_rows)
    write_rows(root / "preamble_payload_decoder.csv", decoded)
    (root / "preamble_payload_analysis.txt").write_text(
        "\n".join(report_lines(decoded)) + "\n", encoding="utf-8")
    write_rows(root / "run_quality.csv", quality)
    write_rows(root / "preamble_split_decoder.csv", split_decoded)
    (root / "preamble_split_analysis.txt").write_text(
        "\n".join(split_report_lines(split_decoded)) + "\n",
        encoding="utf-8")
    print(root / "preamble_payload_analysis.txt")
    print(root / "preamble_split_analysis.txt")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
