#!/usr/bin/env python3
"""Descriptive randomized-slot analysis with a whole-run train/test split (stdlib)."""
import argparse
import csv
import json
import math
import statistics
from pathlib import Path


def windows(directory, guard):
    """Features use only probe timings; peer timeline supplies evaluation boundaries."""
    directory = Path(directory)
    with (directory / "timeline.csv").open(newline="") as stream:
        slots = list(csv.DictReader(stream))
    result = []
    for slot in slots:
        start, end = float(slot["unix_start"]), float(slot["unix_end"])
        if not math.isfinite(start) or not math.isfinite(end) or end - start <= 2 * guard:
            raise ValueError("Slot too short for guard")
        result.append(dict(slot=int(slot["slot"]), label=int(slot["label"]),
                           active=int(slot["active"]), start=start + guard,
                           end=end - guard, values=[], copies=int(slot["copies"])))
    index = 0
    previous = None
    previous_id = -1
    first = last = None
    with (directory / "probe.csv").open(newline="") as stream:
        for row in csv.DictReader(stream):
            t, latency, sample = float(row["unix_start"]), float(row["elapsed_us"]), int(row["sample"])
            if not math.isfinite(t) or not math.isfinite(latency) or latency <= 0 or sample != previous_id + 1 or (previous is not None and t < previous):
                raise ValueError("Invalid probe sample sequence")
            previous, previous_id = t, sample
            if first is None:
                first = t
            last = t + latency / 1e6
            while index < len(result) and t > result[index]["end"]:
                index += 1
            if index < len(result) and t >= result[index]["start"] and t + latency / 1e6 <= result[index]["end"]:
                result[index]["values"].append(latency)
    if first is None or first > result[0]["start"] or last < result[-1]["end"]:
        raise ValueError("Probe did not cover guarded peer timeline")
    for slot in result:
        values = slot.pop("values")
        if len(values) < 20:
            raise ValueError("Fewer than 20 samples in a slot")
        slot.update(samples=len(values), median_us=statistics.median(values))
        if (slot["active"] and slot["copies"] == 0) or (not slot["active"] and slot["copies"] != 0):
            raise ValueError("Actual activity does not match timeline")
    return result


def score(rows, threshold):
    positive = [r for r in rows if r["label"] == 1]
    negative = [r for r in rows if r["label"] == 0]
    if not positive or not negative:
        raise ValueError("Both labels required")
    tpr = sum(r["median_us"] >= threshold for r in positive) / len(positive)
    fpr = sum(r["median_us"] >= threshold for r in negative) / len(negative)
    return dict(windows=len(rows), positives=len(positive), negatives=len(negative),
                true_positive_rate=tpr, false_positive_rate=fpr,
                balanced_accuracy=(tpr + 1 - fpr) / 2)


def fit_threshold(rows):
    """Higher latency predicts active; direction is specified before viewing data."""
    values = sorted(set(r["median_us"] for r in rows))
    candidates = [values[0] - 1] + [(a + b) / 2 for a, b in zip(values, values[1:])] + [values[-1] + 1]
    middle = statistics.median(values)
    return max(candidates, key=lambda x: (score(rows, x)["balanced_accuracy"], -abs(x - middle)))


def analyze(root):
    root = Path(root)
    plan = json.loads((root / "plan.json").read_text())
    trials = []
    for item in plan["trials"]:
        marker = root / item["id"] / "complete.json"
        if not marker.exists():
            continue
        record = json.loads(marker.read_text())
        rows = record["windows"]
        on = statistics.median(r["median_us"] for r in rows if r["label"])
        off = statistics.median(r["median_us"] for r in rows if not r["label"])
        trials.append(dict(item, windows=rows, on_median_us=on, off_median_us=off,
                           shift_percent=100 * (on / off - 1)))
    summary = dict(completed=len(trials), planned=len(plan["trials"]), trials=trials, detection=[])
    for sdma in ("1", "0"):
        selected = [t for t in trials if t["sdma"] == sdma]
        training = [w for t in selected if t["case"] == "same_group" and t["split"] == "train" for w in t["windows"]]
        required_train = [t for t in plan["trials"] if t["sdma"] == sdma and t["case"] == "same_group" and t["split"] == "train"]
        if not training or sum(t["case"] == "same_group" and t["split"] == "train" for t in selected) != len(required_train):
            continue
        threshold = fit_threshold(training)
        entry = dict(sdma=sdma, threshold_us=threshold, training=score(training, threshold), test={})
        for case in ("same_group", "cross_group", "sham"):
            tests = [t for t in selected if t["case"] == case and t["split"] == "test"]
            if tests:
                entry["test"][case] = dict(pooled=score([w for t in tests for w in t["windows"]], threshold),
                    runs=[dict(id=t["id"], shift_percent=t["shift_percent"], **score(t["windows"], threshold)) for t in tests])
        summary["detection"].append(entry)
    (root / "analysis.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    lines = [f"Completed {len(trials)}/{len(plan['trials'])} runs.",
             "Known slot boundaries; windows are dependent. Independent units are whole runs.",
             "Threshold fitted only on same_group training runs; higher latency predicts active."]
    for entry in summary["detection"]:
        lines.append(f"SDMA={entry['sdma']} threshold_us={entry['threshold_us']:.3f}")
        for case, result in entry["test"].items():
            m = result["pooled"]
            lines.append(f"  {case}: test_BA={m['balanced_accuracy']:.3f} TPR={m['true_positive_rate']:.3f} FPR={m['false_positive_rate']:.3f}")
            for run in result["runs"]:
                lines.append(f"    {run['id']} shift={run['shift_percent']:+.3f}% BA={run['balanced_accuracy']:.3f}")
    (root / "analysis.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return "\n".join(lines)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    print(analyze(parser.parse_args().directory))
