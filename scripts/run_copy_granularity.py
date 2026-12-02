#!/usr/bin/env python3
"""Separate DMA copy granularity from host-buffer footprint and transfer rate."""
import argparse
import hashlib
import json
from pathlib import Path
import random
import subprocess
import sys
import tarfile
import time
from types import SimpleNamespace

from run_footprint_replication import run_trial, summarize
from run_toggle_campaign import atomic_json, preflight


TARGET_GB_S = 26.4


def make_trials(args):
    conditions = [
        ("same_fp4_16x4", "same_group", args.same_group, 4, "reuse", 4, None),
        ("same_fp64_16x4", "same_group", args.same_group, 64, "spread", 4, None),
        ("same_fp64_1x64_full", "same_group", args.same_group, 64, "spread", 64, None),
        ("same_fp64_1x64_26gb", "same_group", args.same_group, 64, "spread", 64, TARGET_GB_S),
        ("cross_fp64_1x64_full", "cross_group", args.cross_group, 64, "spread", 64, None),
        ("sham", "sham", args.same_group, 64, "spread", 64, None),
    ]
    rng = random.Random(args.seed)
    trials = []
    for repeat in range(1, args.repeats + 1):
        block = [dict(id=f"{name}_r{repeat}", name=name, case=case, peer=peer,
                      footprint_mib=footprint, footprint_layout=layout,
                      copy_mib=copy_mib, target_gb_s=target_gb_s, repeat=repeat,
                      seed=rng.getrandbits(64))
                 for name, case, peer, footprint, layout, copy_mib, target_gb_s in conditions]
        rng.shuffle(block)
        trials.extend(block)
    return trials


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--binary", type=Path, default=Path("build/transfer_bench"))
    p.add_argument("--device", type=int, default=0)
    p.add_argument("--same-group", type=int, default=1)
    p.add_argument("--cross-group", type=int, default=2)
    p.add_argument("--probe-cpu", type=int)
    p.add_argument("--peer-cpu", type=int)
    p.add_argument("--repeats", type=int, default=8)
    p.add_argument("--slots", type=int, default=16)
    p.add_argument("--slot-seconds", type=float, default=3)
    p.add_argument("--guard-seconds", type=float, default=.25)
    p.add_argument("--seed", type=int, default=20261203)
    p.add_argument("--resume", action="store_true")
    p.add_argument("--plan-only", action="store_true")
    a = p.parse_args()
    if (len({a.device, a.same_group, a.cross_group}) != 3 or not 6 <= a.repeats <= 20
            or a.slots < 10 or a.slots % 2 or not 2 <= a.slot_seconds <= 10
            or not .1 <= a.guard_seconds < a.slot_seconds / 2):
        p.error("Need distinct devices, 6..20 repeats, even slots >=10, slot 2..10s, valid guard")

    trials = make_trials(a)
    config = dict(device=a.device, same_group=a.same_group, cross_group=a.cross_group,
                  repeats=a.repeats, slots=a.slots, slot_seconds=a.slot_seconds,
                  guard_seconds=a.guard_seconds, probe_bytes=64*1024**2,
                  probe_copy_mib=64, probe_footprint_mib=64, probe_direction="h2d",
                  peer_direction="h2d", peer_sdma="1", copy_chunk_mib=4,
                  target_rate_gb_s=TARGET_GB_S, conditions=trials)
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
    if any(flag not in help_text for flag in ("--footprint", "--footprint-layout", "--copy-bytes", "--target-gb-s")):
        raise ValueError("Recompile binary with copy-granularity and target-rate support")
    machine = preflight(binary, SimpleNamespace(device=a.device, same_group=a.same_group,
                                                cross_group=a.cross_group,
                                                probe_cpu=a.probe_cpu, peer_cpu=a.peer_cpu))
    digest = hashlib.sha256()
    for path in (binary, Path(__file__).resolve(), Path(__file__).with_name("run_footprint_replication.py"),
                 root/"scripts/run_toggle_campaign.py", root/"scripts/analyze_toggle.py",
                 root/"src/transfer_bench.cpp"):
        digest.update(path.read_bytes())
    config.update(fingerprint=digest.hexdigest(), probe_cpu=machine["probe_cpu"],
                  peer_cpu=machine["peer_cpu"], devices=machine["devices"], topology=machine["topology"])
    config = json.loads(json.dumps(config))
    out = a.out.resolve()
    if a.resume:
        if json.loads((out/"plan.json").read_text()) != config:
            raise ValueError("Resume config, binary, or topology mismatch")
    else:
        out.mkdir(parents=True, exist_ok=False)
        atomic_json(out/"plan.json", config)

    import fcntl
    with (out/"campaign.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        atomic_json(out/"machine.json", machine)
        (out/"devices.txt").write_text(machine["listing"])
        subprocess.run([sys.executable, "scripts/collect_env.py", "--out",
                        str(out/f"environment_{time.time_ns()}.json")], check=True)
        for index, item in enumerate(trials):
            trial_dir = out/item["id"]
            if (trial_dir/"complete.json").exists():
                print(f"skip {item['id']}", flush=True)
                continue
            trial_dir.mkdir(exist_ok=True)
            attempt = trial_dir/f"attempt_{len(list(trial_dir.glob('attempt_*')))+1:03d}"
            attempt.mkdir()
            print(f"[{index+1}/{len(trials)}] {item['id']}", flush=True)
            rows = run_trial(binary, attempt, item, config, machine)
            atomic_json(trial_dir/"complete.json", dict(item, attempt=attempt.name, windows=rows))
            print(summarize(out, trials), flush=True)
            time.sleep(1)
        print(summarize(out, trials), flush=True)
        archive = out.with_name(out.name + ".tar.gz")
        partial = archive.with_name(archive.name + ".partial")
        with tarfile.open(partial, "w:gz") as package:
            package.add(out, arcname=out.name)
        partial.replace(archive)
    print(f"Complete: {out/'analysis.txt'}; {archive}", flush=True)


if __name__ == "__main__":
    main()
