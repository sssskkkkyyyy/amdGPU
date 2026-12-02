#!/usr/bin/env python3
"""Measure held-out bit-error rate versus timing-channel symbol rate."""
import argparse
import csv
import hashlib
import json
from pathlib import Path
import random
import statistics
import subprocess
import sys
import tarfile
import time
from types import SimpleNamespace

from run_granularity_channel import (LARGE_CHUNK_MIB, SMALL_CHUNK_MIB, TARGET_GB_S,
                                     atomic_json, bootstrap_mean_ci, extract_features,
                                     load_truth, preflight, run_trial)
from run_toggle_campaign import monitor, sensors


DEFAULT_RATES_BPS = (2.0, 4.0, 8.0, 10.0)


def rate_name(rate):
    return f"{rate:g}bps"


def make_trials(args):
    rng = random.Random(args.seed)
    controls = set(range(1, args.repeats // 2 + 1, 2))
    controls.update(range(args.repeats // 2 + 2, args.repeats + 1, 2))
    blocks = []
    for rate in args.rates_bps:
        slot_seconds = 1.0 / rate
        for repeat in range(1, args.repeats + 1):
            specs = [("same_group", "same_group", args.same_group,
                      "train" if repeat % 2 else "test")]
            if repeat in controls:
                specs.extend([("cross_group", "cross_group", args.cross_group, "control"),
                              ("sham", "sham", args.same_group, "control")])
            block = []
            for name, case, peer, split in specs:
                bit_seed = rng.getrandbits(64)
                block.append(dict(id=f"{name}_{rate_name(rate)}_r{repeat:02d}",
                                  name=name, case=case, peer=peer, repeat=repeat,
                                  split=split, rate_bps=rate, slot_seconds=slot_seconds,
                                  bit_seed=bit_seed))
            rng.shuffle(block)
            blocks.append(block)
    rng.shuffle(blocks)
    return [item for block in blocks for item in block]


def analyze_rate_sweep(out, trials, config):
    by_id = {}
    # Blind feature extraction: do not open peer logs, timelines, schedules, or labels.
    for item in trials:
        marker = out / item["id"] / "complete.json"
        complete = json.loads(marker.read_text(encoding="utf-8"))
        public_config = dict(slots=config["slots"], slot_seconds=item["slot_seconds"],
                             guard_seconds=config["guard_seconds"],
                             min_samples_per_slot=config["min_samples_per_slot"])
        features = extract_features(out / item["id"] / complete["attempt"] / "probe.csv",
                                    complete["start_at"], public_config)
        by_id[item["id"]] = dict(attempt=complete["attempt"], start_at=complete["start_at"],
                                  features=features)

    models = {}
    for rate in config["rates_bps"]:
        train = [item for item in trials if item["rate_bps"] == rate
                 and item["case"] == "same_group" and item["split"] == "train"]
        values = {0: [], 1: []}
        training_runs = []
        for item in train:
            labels = load_truth(out / "ground_truth" / f"{item['id']}.csv")
            feats = by_id[item["id"]]["features"]
            run_medians = {}
            for bit in (0, 1):
                run_medians[bit] = statistics.median(
                    f["probe_median_us"] for f, label in zip(feats, labels) if label == bit)
                values[bit].append(run_medians[bit])
            training_runs.append(dict(id=item["id"], bit0_median_us=run_medians[0],
                                      bit1_median_us=run_medians[1]))
        bit0 = statistics.median(values[0])
        bit1 = statistics.median(values[1])
        threshold = (bit0 + bit1) / 2
        models[rate] = dict(bit0_median_us=bit0, bit1_median_us=bit1,
                            threshold_us=threshold,
                            observed_direction="bit1_higher" if bit1 > bit0 else "bit1_not_higher",
                            training_runs=training_runs)

    # Fixed per-rate thresholds are applied to held-out same-group runs and controls.
    # The predictor sees only probe features; all test labels remain unread here.
    predictions, prediction_features = {}, {}
    for item in trials:
        if item["case"] == "same_group" and item["split"] == "train":
            continue
        threshold = models[item["rate_bps"]]["threshold_us"]
        features = by_id[item["id"]]["features"]
        predictions[item["id"]] = [int(f["probe_median_us"] > threshold) for f in features]
        prediction_features[item["id"]] = features
    atomic_json(out / "blind_predictions.json", dict(
        models={rate_name(rate): model for rate, model in models.items()},
        predictions=predictions, features=prediction_features,
        predictor_inputs="probe timing features, public slot clock, and per-rate training thresholds only"))

    # Score after predictions are serialized; load held-out labels and peer rates now.
    by_condition = {}
    for item in trials:
        if item["case"] == "same_group" and item["split"] == "train":
            continue
        labels = load_truth(out / "ground_truth" / f"{item['id']}.csv")
        predicted = predictions[item["id"]]
        correct = sum(a == b for a, b in zip(labels, predicted))
        peer_csv = out / item["id"] / by_id[item["id"]]["attempt"] / "peer.csv"
        peer_rates = {0: [], 1: []}
        with peer_csv.open(newline="", encoding="utf-8") as stream:
            for row in csv.DictReader(stream):
                chunk_mib = int(row["copy_bytes"]) // (1024**2)
                bit = 0 if chunk_mib == SMALL_CHUNK_MIB else 1 if chunk_mib == LARGE_CHUNK_MIB else None
                rate = row.get("paced_gb_s") or row.get("gb_s")
                if bit is not None and rate:
                    peer_rates[bit].append(float(rate))
        record = dict(id=item["id"], condition=item["name"], rate_bps=item["rate_bps"],
                      slot_seconds=item["slot_seconds"], repeat=item["repeat"], split=item["split"],
                      bits=len(labels), correct=correct, accuracy=correct / len(labels),
                      ber=1 - correct / len(labels),
                      bit0_median_us=statistics.median(
                          f["probe_median_us"] for f, bit in zip(by_id[item["id"]]["features"], labels) if bit == 0),
                      bit1_median_us=statistics.median(
                          f["probe_median_us"] for f, bit in zip(by_id[item["id"]]["features"], labels) if bit == 1),
                      peer_bit0_GB_s=statistics.median(peer_rates[0]) if peer_rates[0] else None,
                      peer_bit1_GB_s=statistics.median(peer_rates[1]) if peer_rates[1] else None)
        by_condition.setdefault((item["rate_bps"], item["name"]), []).append(record)

    results = []
    for rate in config["rates_bps"]:
        for name in ("same_group", "cross_group", "sham"):
            runs = by_condition.get((rate, name), [])
            accuracies = [r["accuracy"] for r in runs]
            ci = bootstrap_mean_ci(accuracies, 20261206 + int(rate * 10) + len(name))
            ber_ci = [1 - ci[1], 1 - ci[0]]
            results.append(dict(rate_bps=rate, slot_seconds=1.0 / rate,
                                condition=name, runs=len(runs),
                                mean_run_accuracy=statistics.mean(accuracies),
                                mean_run_ber=statistics.mean(r["ber"] for r in runs),
                                bootstrap_95pct_ci_accuracy=ci,
                                bootstrap_95pct_ci_ber=ber_ci,
                                median_peer_bit0_GB_s=statistics.median(
                                    [r["peer_bit0_GB_s"] for r in runs if r["peer_bit0_GB_s"] is not None])
                                    if any(r["peer_bit0_GB_s"] is not None for r in runs) else None,
                                median_peer_bit1_GB_s=statistics.median(
                                    [r["peer_bit1_GB_s"] for r in runs if r["peer_bit1_GB_s"] is not None])
                                    if any(r["peer_bit1_GB_s"] is not None for r in runs) else None,
                                per_run=runs))

    analysis = dict(completed=len(by_id), planned=len(trials), rates_bps=config["rates_bps"],
                    slots=config["slots"], bit_encoding={"0": "16 x 4 MiB", "1": "4 x 16 MiB"},
                    total_bytes_per_symbol="64 MiB", host_footprint_mib=64,
                    target_peer_GB_s=TARGET_GB_S,
                    independent_unit="one complete run; symbol BER is summarized per run",
                    models={rate_name(rate): model for rate, model in models.items()}, results=results)
    atomic_json(out / "analysis.json", analysis)
    with (out / "ber_curve.csv").open("w", newline="", encoding="utf-8") as stream:
        fields = ("rate_bps", "slot_seconds", "condition", "runs", "mean_run_accuracy",
                  "mean_run_ber", "ci95_accuracy_low", "ci95_accuracy_high",
                  "ci95_ber_low", "ci95_ber_high",
                  "median_peer_bit0_GB_s", "median_peer_bit1_GB_s")
        writer = csv.DictWriter(stream, fieldnames=fields, lineterminator="\n")
        writer.writeheader()
        for row in results:
            ci = row["bootstrap_95pct_ci_accuracy"]
            writer.writerow(dict(rate_bps=row["rate_bps"], slot_seconds=row["slot_seconds"],
                                 condition=row["condition"], runs=row["runs"],
                                 mean_run_accuracy=row["mean_run_accuracy"], mean_run_ber=row["mean_run_ber"],
                                 ci95_accuracy_low=ci[0], ci95_accuracy_high=ci[1],
                                 ci95_ber_low=1 - ci[1], ci95_ber_high=1 - ci[0],
                                 median_peer_bit0_GB_s=row["median_peer_bit0_GB_s"],
                                 median_peer_bit1_GB_s=row["median_peer_bit1_GB_s"]))
    lines = [f"Completed {len(by_id)}/{len(trials)} runs.",
             "Bit 0=16x4MiB; bit 1=4x16MiB; each symbol transfers 64MiB over the same 64MiB host span.",
             "Rate-specific thresholds train only on odd same-group runs; predictions use probe data only.",
             "Test labels are scored after blind_predictions.json has been written."]
    for rate in config["rates_bps"]:
        model = models[rate]
        lines.append(f"rate={rate:g}bps slot={1/rate:.3f}s train_bit0_us={model['bit0_median_us']:.3f} "
                     f"train_bit1_us={model['bit1_median_us']:.3f} threshold_us={model['threshold_us']:.3f} "
                     f"direction={model['observed_direction']}")
        for row in (x for x in results if x["rate_bps"] == rate):
            ci = row["bootstrap_95pct_ci_accuracy"]
            ber_ci = row["bootstrap_95pct_ci_ber"]
            lines.append(f"  {row['condition']}: n_runs={row['runs']} mean_accuracy={row['mean_run_accuracy']:.3f} "
                         f"mean_BER={row['mean_run_ber']:.3f} BER_CI95=[{ber_ci[0]:.3f},{ber_ci[1]:.3f}] "
                         f"accuracy_CI95=[{ci[0]:.3f},{ci[1]:.3f}] "
                         f"peer_GB_s_0={row['median_peer_bit0_GB_s']} peer_GB_s_1={row['median_peer_bit1_GB_s']}")
            for run in row["per_run"]:
                lines.append(f"    {run['id']}: accuracy={run['accuracy']:.3f} BER={run['ber']:.3f} "
                             f"bit0_us={run['bit0_median_us']:.3f} bit1_us={run['bit1_median_us']:.3f}")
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
    p.add_argument("--guard-seconds", type=float, default=.01)
    p.add_argument("--min-samples-per-slot", type=int, default=20)
    p.add_argument("--rates-bps", type=float, nargs="+", default=list(DEFAULT_RATES_BPS))
    p.add_argument("--seed", type=int, default=20261206)
    p.add_argument("--resume", action="store_true")
    p.add_argument("--plan-only", action="store_true")
    a = p.parse_args()
    if (len({a.device, a.same_group, a.cross_group}) != 3 or a.repeats < 8 or a.repeats > 24 or a.repeats % 2
            or a.slots < 16 or a.slots % 2 or a.min_samples_per_slot < 10
            or len(set(a.rates_bps)) != len(a.rates_bps)
            or any(rate < 2 or rate > 10 for rate in a.rates_bps)):
        p.error("Need distinct GPUs, even 8..24 repeats, even slots >=16, and distinct rates from 2..10 bps")
    if any(a.guard_seconds < .005 or a.guard_seconds >= (1/rate)/4 for rate in a.rates_bps):
        p.error("Guard must be >=5ms and less than one quarter of the shortest slot")

    trials = make_trials(a)
    public_conditions = [dict(id=t["id"], name=t["name"], case=t["case"], peer=t["peer"],
                              repeat=t["repeat"], split=t["split"], rate_bps=t["rate_bps"],
                              slot_seconds=t["slot_seconds"]) for t in trials]
    config = dict(device=a.device, same_group=a.same_group, cross_group=a.cross_group,
                  repeats=a.repeats, rates_bps=a.rates_bps, slots=a.slots,
                  guard_seconds=a.guard_seconds, min_samples_per_slot=a.min_samples_per_slot,
                  seed=a.seed, total_bytes_mib=64, footprint_mib=64,
                  bit0_copy_mib=SMALL_CHUNK_MIB, bit1_copy_mib=LARGE_CHUNK_MIB,
                  target_peer_gb_s=TARGET_GB_S,
                  threshold_training="odd same-group runs per rate; even same-group runs held out",
                  control_repeats="8 per rate, distributed across campaign order",
                  conditions=public_conditions)
    estimated_minutes = sum(a.slots * item["slot_seconds"] + 18 for item in trials) / 60
    print(f"{len(trials)} runs; approximately {estimated_minutes:.0f} minutes", flush=True)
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
    for path in (binary, Path(__file__).resolve(), Path(__file__).with_name("run_granularity_channel.py"),
                 root / "scripts/run_toggle_campaign.py", root / "src/transfer_bench.cpp"):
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
            trial_config = dict(slots=a.slots, slot_seconds=item["slot_seconds"],
                                guard_seconds=a.guard_seconds,
                                min_samples_per_slot=a.min_samples_per_slot,
                                device=a.device)
            metadata, _ = run_trial(binary, out, attempt, item, trial_config, machine)
            atomic_json(trial_dir / "complete.json", dict(id=item["id"], name=item["name"],
                                                            case=item["case"], peer=item["peer"],
                                                            repeat=item["repeat"], split=item["split"],
                                                            rate_bps=item["rate_bps"],
                                                            slot_seconds=item["slot_seconds"],
                                                            attempt=attempt.name, start_at=metadata["start_at"],
                                                            exit_codes=metadata["exit_codes"]))
        analysis_trials = [dict(id=i["id"], name=i["name"], case=i["case"], peer=i["peer"],
                                repeat=i["repeat"], split=i["split"], rate_bps=i["rate_bps"],
                                slot_seconds=i["slot_seconds"]) for i in trials]
        analysis_config = dict(slots=a.slots, guard_seconds=a.guard_seconds,
                               min_samples_per_slot=a.min_samples_per_slot,
                               rates_bps=a.rates_bps)
        print(analyze_rate_sweep(out, analysis_trials, analysis_config), flush=True)
        archive = out.with_name(out.name + ".tar.gz")
        partial = archive.with_name(archive.name + ".partial")
        with tarfile.open(partial, "w:gz") as package:
            package.add(out, arcname=out.name)
        partial.replace(archive)
    print(f"Complete: {out/'analysis.txt'}; {archive}", flush=True)


if __name__ == "__main__":
    main()
