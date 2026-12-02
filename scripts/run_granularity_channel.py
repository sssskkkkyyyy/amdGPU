#!/usr/bin/env python3
"""Blind held-out decoding of a transfer-granularity timing channel."""
import argparse
import csv
import hashlib
import json
import os
from pathlib import Path
import random
import statistics
import subprocess
import sys
import tarfile
import threading
import time
from types import SimpleNamespace

from run_toggle_campaign import atomic_json, monitor, preflight, sensors


BYTES_MIB = 64
SMALL_CHUNK_MIB = 4
LARGE_CHUNK_MIB = 16
TARGET_GB_S = 26.4


def balanced_bits(seed, slots):
    bits = [0, 1] * (slots // 2)
    random.Random(seed).shuffle(bits)
    return bits


def make_trials(args):
    rng = random.Random(args.seed)
    conditions = [("same_group", "same_group", args.same_group),
                  ("cross_group", "cross_group", args.cross_group),
                  ("sham", "sham", args.same_group)]
    trials = []
    for repeat in range(1, args.repeats + 1):
        block = []
        for name, case, peer in conditions:
            bit_seed = rng.getrandbits(64)
            split = "train" if case == "same_group" and repeat % 2 == 1 else "test"
            block.append(dict(id=f"{name}_r{repeat}", name=name, case=case, peer=peer,
                              repeat=repeat, split=split, bit_seed=bit_seed))
        rng.shuffle(block)
        trials.extend(block)
    return trials


def write_schedule(out, attempt, item, config):
    bits = balanced_bits(item["bit_seed"], config["slots"])
    active = int(item["case"] != "sham")
    gt_dir = out / "ground_truth" / "schedules"
    gt_dir.mkdir(parents=True, exist_ok=True)
    schedule = gt_dir / f"{item['id']}.csv"
    rows = []
    for slot, bit in enumerate(bits):
        copy_mib = LARGE_CHUNK_MIB if bit else SMALL_CHUNK_MIB
        begin = slot * config["slot_seconds"]
        end = (slot + 1) * config["slot_seconds"]
        rows.append((slot, bit, copy_mib, active, begin, end))
    with schedule.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(("begin", "end", "label", "active", "copy_bytes"))
        for _, bit, copy_mib, is_active, begin, end in rows:
            writer.writerow((f"{begin:.6f}", f"{end:.6f}", bit, is_active, copy_mib * 1024**2))
    truth = out / "ground_truth" / f"{item['id']}.csv"
    with truth.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(("slot", "bit", "peer_active", "copy_mib"))
        for slot, bit, copy_mib, is_active, _, _ in rows:
            writer.writerow((slot, bit, is_active, copy_mib))
    return schedule, truth, bits


def run_trial(binary, out, attempt, item, config, machine):
    schedule, truth, bits = write_schedule(out, attempt, item, config)
    duration = config["slots"] * config["slot_seconds"]
    start = time.time() + 15
    env = os.environ.copy()
    env["HSA_ENABLE_SDMA"] = "1"
    stop = threading.Event()
    watcher = threading.Thread(target=monitor,
                               args=(sensors(machine["topology"]), attempt / "telemetry.jsonl", stop),
                               daemon=True)
    watcher.start()
    commands, processes, streams = [], [], []
    metadata = dict(id=item["id"], name=item["name"], case=item["case"], peer=item["peer"],
                    repeat=item["repeat"], split=item["split"], start_at=start,
                    slots=config["slots"], slot_seconds=config["slot_seconds"],
                    guard_seconds=config["guard_seconds"], exit_codes=[], commands=[], timeline=[],
                    probe_cpu=machine["probe_cpu"], peer_cpu=machine["peer_cpu"],
                    peer_target_gb_s=TARGET_GB_S)
    roles = (("probe", config["device"], machine["probe_cpu"], 64, 64, 64, "spread", None),
             ("peer", item["peer"], machine["peer_cpu"], 64, 64, 16, "spread", TARGET_GB_S))
    try:
        for role, device, cpu, total_mib, footprint_mib, base_chunk_mib, layout, target in roles:
            command = [str(binary), "--device", str(device), "--cpu", str(cpu),
                       "--direction", "h2d", "--memory", "pinned",
                       "--bytes", str(total_mib * 1024**2),
                       "--copy-bytes", str(base_chunk_mib * 1024**2),
                       "--footprint", str(footprint_mib * 1024**2),
                       "--footprint-layout", layout, "--seconds", str(duration),
                       "--start-at", str(start), "--placement", str(attempt / f"{role}_placement.txt")]
            if target is not None:
                command += ["--target-gb-s", str(target)]
            if role == "peer":
                command += ["--schedule", str(schedule), "--timeline", str(attempt / "timeline.csv")]
            commands.append(command)
            stdout = (attempt / f"{role}.csv").open("w", encoding="utf-8")
            stderr = (attempt / f"{role}.log").open("w", encoding="utf-8")
            streams.extend((stdout, stderr))
            processes.append(subprocess.Popen(command, stdout=stdout, stderr=stderr, env=env))
        deadline = time.monotonic() + duration + 135
        while True:
            codes = [proc.poll() for proc in processes]
            if any(code is not None and code != 0 for code in codes):
                raise RuntimeError(f"Role process failed in {attempt}")
            if all(code is not None for code in codes):
                break
            if time.monotonic() > deadline:
                raise TimeoutError(str(attempt))
            time.sleep(.2)
    finally:
        for proc in processes:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
        metadata["exit_codes"] = [proc.returncode for proc in processes]
        metadata["commands"] = commands
        for stream in streams:
            stream.close()
        stop.set()
        watcher.join(timeout=5)
        timeline_path = attempt / "timeline.csv"
        if timeline_path.exists():
            with timeline_path.open(newline="", encoding="utf-8") as stream:
                metadata["timeline"] = list(csv.DictReader(stream))
        atomic_json(attempt / "run.json", metadata)
    if metadata["exit_codes"] != [0, 0]:
        raise RuntimeError(f"Nonzero role exit in {attempt}: {metadata['exit_codes']}")
    if len(metadata["timeline"]) != config["slots"]:
        raise ValueError(f"Missing peer timeline rows in {attempt}")
    for slot, row in enumerate(metadata["timeline"]):
        expected_active = int(item["case"] != "sham")
        expected_start = start + slot * config["slot_seconds"]
        if (int(row["label"]) != bits[slot] or int(row["active"]) != expected_active
                or abs(float(row["unix_start"]) - expected_start) > .25
                or (expected_active and int(row["copies"]) == 0)
                or (not expected_active and int(row["copies"]) != 0)):
            raise ValueError(f"Schedule/timeline mismatch at slot {slot} in {attempt}")
    return metadata, truth


def load_truth(path):
    with path.open(newline="", encoding="utf-8") as stream:
        return [int(row["bit"]) for row in csv.DictReader(stream)]


def extract_features(probe_csv, start_at, config):
    samples = []
    with probe_csv.open(newline="", encoding="utf-8") as stream:
        for row in csv.DictReader(stream):
            samples.append((float(row["unix_start"]), float(row["elapsed_us"])))
    features = []
    first_usable = start_at + config["guard_seconds"]
    for slot in range(config["slots"]):
        slot_start = start_at + slot * config["slot_seconds"]
        lo = slot_start + config["guard_seconds"]
        hi = slot_start + config["slot_seconds"] - config["guard_seconds"]
        values = [latency for timestamp, latency in samples if lo <= timestamp < hi]
        if len(values) < config["min_samples_per_slot"]:
            raise ValueError(f"Slot {slot} has only {len(values)} probe samples; expected at least "
                             f"{config['min_samples_per_slot']} (first usable at {first_usable})")
        features.append(dict(slot=slot, probe_median_us=statistics.median(values), samples=len(values)))
    return features


def percentile(values, q):
    values = sorted(values)
    pos = (len(values) - 1) * q
    low = int(pos)
    high = min(low + 1, len(values) - 1)
    return values[low] + (values[high] - values[low]) * (pos - low)


def bootstrap_mean_ci(values, seed, iterations=20000):
    rng = random.Random(seed)
    means = []
    for _ in range(iterations):
        means.append(statistics.mean(values[rng.randrange(len(values))] for _ in values))
    return [percentile(means, .025), percentile(means, .975)]


def analyze_campaign(out, trials, config):
    completed = []
    for item in trials:
        marker = out / item["id"] / "complete.json"
        if not marker.exists():
            continue
        complete = json.loads(marker.read_text(encoding="utf-8"))
        # Do not open run.json here: it contains the peer timeline and secret labels.
        # Predictor input is only probe.csv, attempt path, and the public start time.
        features = extract_features(out / item["id"] / complete["attempt"] / "probe.csv",
                                    complete["start_at"], config)
        completed.append(dict(id=item["id"], attempt=complete["attempt"],
                              condition=item["name"], case=item["case"], repeat=item["repeat"],
                              split=item["split"], start_at=complete["start_at"], features=features))
    if len(completed) != len(trials):
        raise ValueError(f"Only {len(completed)}/{len(trials)} trials are complete")

    by_id = {r["id"]: r for r in completed}
    training = [item for item in trials if item["case"] == "same_group" and item["split"] == "train"]
    class_features = {0: [], 1: []}
    per_train_run = []
    for item in training:
        run = by_id[item["id"]]
        labels = load_truth(out / "ground_truth" / f"{item['id']}.csv")
        class_medians = {}
        for bit in (0, 1):
            class_medians[bit] = statistics.median(
                feature["probe_median_us"] for feature, label in zip(run["features"], labels) if label == bit)
            class_features[bit].append(class_medians[bit])
        per_train_run.append(dict(id=item["id"], bit0_median_us=class_medians[0],
                                  bit1_median_us=class_medians[1]))
    train_bit0 = statistics.median(class_features[0])
    train_bit1 = statistics.median(class_features[1])
    if train_bit1 <= train_bit0:
        raise ValueError("Training runs do not show the expected higher latency for the 16 MiB symbol")
    threshold = (train_bit0 + train_bit1) / 2

    # This phase deliberately does not read any held-out labels or schedules.
    predictions = {}
    feature_record = {}
    for item in trials:
        run = by_id[item["id"]]
        if item["case"] == "same_group" and item["split"] != "test":
            continue
        predicted = [int(f["probe_median_us"] > threshold) for f in run["features"]]
        predictions[item["id"]] = predicted
        feature_record[item["id"]] = run["features"]
    atomic_json(out / "blind_predictions.json", dict(threshold_us=threshold, predictions=predictions,
                                                       features=feature_record,
                                                       predictor_inputs="probe.csv timing features only; no held-out labels or peer logs"))

    # Score only after predictions are fixed and serialized.
    by_condition = {}
    for item in trials:
        if item["case"] == "same_group" and item["split"] != "test":
            continue
        true_bits = load_truth(out / "ground_truth" / f"{item['id']}.csv")
        predicted = predictions[item["id"]]
        correct = sum(a == b for a, b in zip(true_bits, predicted))
        peer_csv = out / item["id"] / by_id[item["id"]]["attempt"] / "peer.csv"
        rates = {0: [], 1: []}
        with peer_csv.open(newline="", encoding="utf-8") as stream:
            for row in csv.DictReader(stream):
                chunk_mib = int(row["copy_bytes"]) // (1024**2)
                bit = 0 if chunk_mib == SMALL_CHUNK_MIB else 1 if chunk_mib == LARGE_CHUNK_MIB else None
                rate = row.get("paced_gb_s") or row.get("gb_s")
                if bit is not None and rate:
                    rates[bit].append(float(rate))
        per_run = dict(id=item["id"], condition=item["name"], repeat=item["repeat"],
                       split=item["split"], bits=len(true_bits), correct=correct,
                       accuracy=correct / len(true_bits), ber=1 - correct / len(true_bits),
                       peer_bit0_median_GB_s=statistics.median(rates[0]) if rates[0] else None,
                       peer_bit1_median_GB_s=statistics.median(rates[1]) if rates[1] else None,
                       bit0_median_us=statistics.median(f["probe_median_us"] for f, bit in zip(by_id[item["id"]]["features"], true_bits) if bit == 0),
                       bit1_median_us=statistics.median(f["probe_median_us"] for f, bit in zip(by_id[item["id"]]["features"], true_bits) if bit == 1))
        by_condition.setdefault(item["name"], []).append(per_run)

    conditions = []
    for name, runs in by_condition.items():
        accuracies = [r["accuracy"] for r in runs]
        conditions.append(dict(condition=name, runs=len(runs),
                               mean_run_accuracy=statistics.mean(accuracies),
                               mean_run_ber=statistics.mean(r["ber"] for r in runs),
                               bootstrap_95pct_ci_accuracy=bootstrap_mean_ci(accuracies, 20261204 + len(name)),
                               median_peer_bit0_GB_s=statistics.median([r["peer_bit0_median_GB_s"] for r in runs if r["peer_bit0_median_GB_s"] is not None]) if any(r["peer_bit0_median_GB_s"] is not None for r in runs) else None,
                               median_peer_bit1_GB_s=statistics.median([r["peer_bit1_median_GB_s"] for r in runs if r["peer_bit1_median_GB_s"] is not None]) if any(r["peer_bit1_median_GB_s"] is not None for r in runs) else None,
                               per_run=runs))
    result = dict(completed=len(completed), planned=len(trials), slots=config["slots"],
                  slot_seconds=config["slot_seconds"], symbol_encoding={"0": "16 x 4 MiB H2D", "1": "4 x 16 MiB H2D"},
                  total_bytes_per_symbol="64 MiB", host_footprint_mib=64,
                  target_peer_gb_s=TARGET_GB_S, train_repeats=[r["repeat"] for r in training],
                  train_bit0_median_us=train_bit0, train_bit1_median_us=train_bit1,
                  threshold_us=threshold, training_per_run=per_train_run, conditions=conditions,
                  independent_unit="one complete run; slot bits are within-run observations")
    atomic_json(out / "analysis.json", result)
    lines = [f"Completed {len(completed)}/{len(trials)} runs.",
             "Blind symbol decoding; 0=16x4MiB, 1=4x16MiB; both send 64MiB across the same 64MiB host span.",
             f"Training repeats={result['train_repeats']} bit0_median_us={train_bit0:.3f} bit1_median_us={train_bit1:.3f} threshold_us={threshold:.3f}",
             "Test prediction uses probe timing features only; test labels are loaded after predictions are saved."]
    for condition in conditions:
        ci = condition["bootstrap_95pct_ci_accuracy"]
        lines.append(f"{condition['condition']}: n_runs={condition['runs']} mean_accuracy={condition['mean_run_accuracy']:.3f} "
                     f"mean_BER={condition['mean_run_ber']:.3f} run_bootstrap_CI95=[{ci[0]:.3f},{ci[1]:.3f}] "
                     f"peer_GB_s_bit0={condition['median_peer_bit0_GB_s']} peer_GB_s_bit1={condition['median_peer_bit1_GB_s']}")
        for run in condition["per_run"]:
            lines.append(f"  {run['id']}: accuracy={run['accuracy']:.3f} BER={run['ber']:.3f} "
                         f"bit0_us={run['bit0_median_us']:.3f} bit1_us={run['bit1_median_us']:.3f} "
                         f"peer_GB_s_0={run['peer_bit0_median_GB_s']} peer_GB_s_1={run['peer_bit1_median_GB_s']}")
    (out / "analysis.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return "\n".join(lines)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--binary", type=Path, default=Path("build/transfer_bench"))
    p.add_argument("--device", type=int, default=0)
    p.add_argument("--same-group", type=int, default=1)
    p.add_argument("--cross-group", type=int, default=2)
    p.add_argument("--probe-cpu", type=int)
    p.add_argument("--peer-cpu", type=int)
    p.add_argument("--repeats", type=int, default=16)
    p.add_argument("--slots", type=int, default=32)
    p.add_argument("--slot-seconds", type=float, default=.5)
    p.add_argument("--guard-seconds", type=float, default=.05)
    p.add_argument("--min-samples-per-slot", type=int, default=20)
    p.add_argument("--seed", type=int, default=20261205)
    p.add_argument("--resume", action="store_true")
    p.add_argument("--plan-only", action="store_true")
    a = p.parse_args()
    if (len({a.device, a.same_group, a.cross_group}) != 3 or a.repeats < 8 or a.repeats > 24 or a.repeats % 2
            or a.slots < 16 or a.slots % 2 or not .25 <= a.slot_seconds <= 5
            or not .02 <= a.guard_seconds < a.slot_seconds / 4 or a.min_samples_per_slot < 10):
        p.error("Need distinct GPUs, even 8..24 repeats, even slots >=16, slot .25..5s, valid guards")

    trials = make_trials(a)
    public_conditions = [dict(id=t["id"], name=t["name"], case=t["case"], peer=t["peer"],
                              repeat=t["repeat"], split=t["split"]) for t in trials]
    config = dict(device=a.device, same_group=a.same_group, cross_group=a.cross_group,
                  repeats=a.repeats, slots=a.slots, slot_seconds=a.slot_seconds,
                  guard_seconds=a.guard_seconds, min_samples_per_slot=a.min_samples_per_slot,
                  seed=a.seed,
                  total_bytes_mib=BYTES_MIB, footprint_mib=64, bit0_copy_mib=SMALL_CHUNK_MIB,
                  bit1_copy_mib=LARGE_CHUNK_MIB, target_peer_gb_s=TARGET_GB_S,
                  training_rule="odd same-group repeats; even same-group repeats are held out",
                  controls="cross-group bits and sham pseudo-bits", conditions=public_conditions)
    print(f"{len(trials)} runs; approximately {len(trials)*(a.slots*a.slot_seconds+18)/60:.0f} minutes", flush=True)
    if a.plan_only:
        print(json.dumps(config, indent=2))
        return
    if not sys.platform.startswith("linux"):
        p.error("Run on Linux ROCm server")
    root = Path(__file__).resolve().parent.parent
    if Path.cwd().resolve() != root:
        p.error("Run from repository root")
    binary = a.binary.resolve(strict=True)
    help_text = subprocess.check_output([str(binary), "--help"], text=True)
    if any(flag not in help_text for flag in ("--schedule", "--copy-bytes", "--target-gb-s", "active[,copy_bytes]")):
        raise ValueError("Recompile transfer_bench with variable-copy schedule and pacing support")
    machine = preflight(binary, SimpleNamespace(device=a.device, same_group=a.same_group,
                                                cross_group=a.cross_group,
                                                probe_cpu=a.probe_cpu, peer_cpu=a.peer_cpu))
    digest = hashlib.sha256()
    for path in (binary, Path(__file__).resolve(), root/"scripts/run_toggle_campaign.py",
                 root/"src/transfer_bench.cpp"):
        digest.update(path.read_bytes())
    config.update(fingerprint=digest.hexdigest(), probe_cpu=machine["probe_cpu"],
                  peer_cpu=machine["peer_cpu"], devices=machine["devices"], topology=machine["topology"])
    config = json.loads(json.dumps(config))
    out = a.out.resolve()
    if a.resume:
        if json.loads((out / "plan.json").read_text(encoding="utf-8")) != config:
            raise ValueError("Resume config, binary, or topology mismatch")
    else:
        out.mkdir(parents=True, exist_ok=False)
        atomic_json(out / "plan.json", config)

    import fcntl
    with (out / "campaign.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        atomic_json(out / "machine.json", machine)
        (out / "devices.txt").write_text(machine["listing"], encoding="utf-8")
        subprocess.run([sys.executable, "scripts/collect_env.py", "--out",
                        str(out / f"environment_{time.time_ns()}.json")], check=True)
        for index, item in enumerate(trials):
            trial_dir = out / item["id"]
            if (trial_dir / "complete.json").exists():
                print(f"skip {item['id']}", flush=True)
                continue
            trial_dir.mkdir(exist_ok=True)
            attempt = trial_dir / f"attempt_{len(list(trial_dir.glob('attempt_*'))) + 1:03d}"
            attempt.mkdir()
            print(f"[{index+1}/{len(trials)}] {item['id']}", flush=True)
            metadata, _ = run_trial(binary, out, attempt, item, config, machine)
            atomic_json(trial_dir / "complete.json", dict(id=item["id"], name=item["name"],
                                                            case=item["case"], peer=item["peer"],
                                                            repeat=item["repeat"], split=item["split"],
                                                            attempt=attempt.name, start_at=metadata["start_at"],
                                                            exit_codes=metadata["exit_codes"]))
        analysis_trials = [dict(id=item["id"], name=item["name"], case=item["case"],
                                peer=item["peer"], repeat=item["repeat"], split=item["split"])
                           for item in trials]
        analysis_config = {key: config[key] for key in
                           ("slots", "slot_seconds", "guard_seconds", "min_samples_per_slot")}
        print(analyze_campaign(out, analysis_trials, analysis_config), flush=True)
        archive = out.with_name(out.name + ".tar.gz")
        partial = archive.with_name(archive.name + ".partial")
        with tarfile.open(partial, "w:gz") as package:
            package.add(out, arcname=out.name)
        partial.replace(archive)
    print(f"Complete: {out/'analysis.txt'}; {archive}", flush=True)


if __name__ == "__main__":
    main()
