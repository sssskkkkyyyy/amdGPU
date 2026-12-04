#!/usr/bin/env python3
"""Screen MI210 TCC/L2 address-offset contention across separate processes."""
import argparse
import csv
import hashlib
import json
import os
from pathlib import Path
import random
import re
import subprocess
import sys
import tarfile
import time

from analyze_tcc_probe import analyze


CHANNEL_CANDIDATES = 32
CANDIDATE_SPACING = 256
DEFAULT_BYTES = 64 * 1024 * 1024


def atomic_json(path, value):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, indent=2), encoding="utf-8")
    temporary.replace(path)


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def make_trials(repeats, sham_repeats, seed):
    rng = random.Random(seed)
    trials = []
    for repeat in range(1, repeats + 1):
        for offset in range(CHANNEL_CANDIDATES):
            trials.append(dict(
                id=f"victim_o{offset:02d}_r{repeat:02d}", condition="victim_read",
                victim_offset_index=offset, repeat=repeat,
                schedule_seed=rng.getrandbits(32), probe_seed=rng.getrandbits(20)))
    for repeat in range(1, sham_repeats + 1):
        trials.append(dict(
            id=f"sham_r{repeat:02d}", condition="sham",
            victim_offset_index=None, repeat=repeat,
            schedule_seed=rng.getrandbits(32), probe_seed=rng.getrandbits(20)))
    rng.shuffle(trials)
    return trials


def device_info(binary, device):
    listing = subprocess.check_output([str(binary), "--list"], text=True, timeout=60)
    devices = {int(index): {"bdf": bdf, "name": name, "arch": arch}
               for index, bdf, name, arch in re.findall(
                   r"device=(\d+) bdf=([\da-fA-F:.]+) name=(.*?) arch=(\S+)", listing)}
    if device not in devices:
        raise ValueError(f"HIP device {device} is missing; binary reported:\n{listing}")
    info = devices[device]
    if "MI210" not in info["name"] and not info["arch"].startswith("gfx90a"):
        raise ValueError(f"Selected HIP device is not an MI210/CDNA2 gfx90a: {info}")
    sysfs = Path("/sys/bus/pci/devices") / info["bdf"]
    if sysfs.exists():
        info["sysfs_path"] = str(sysfs.resolve())
        for key in ("numa_node", "local_cpulist", "current_link_speed", "current_link_width"):
            try:
                info[key] = (sysfs / key).read_text(encoding="utf-8").strip()
            except OSError:
                info[key] = None
    return {"device": device, "selected": info, "all_devices": devices, "listing": listing}


def make_schedule(path, slots, slot_seconds, condition, seed):
    labels = [0, 1] * (slots // 2)
    random.Random(seed).shuffle(labels)
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(("begin", "end", "label", "active"))
        for index, label in enumerate(labels):
            active = label if condition == "victim_read" else 0
            writer.writerow((f"{index * slot_seconds:.6f}",
                             f"{(index + 1) * slot_seconds:.6f}", label, active))


def csv_rows(path):
    with path.open(newline="", encoding="utf-8") as stream:
        return sum(1 for _ in csv.DictReader(stream))


def csv_sum(path, field):
    with path.open(newline="", encoding="utf-8") as stream:
        return sum(int(row[field]) for row in csv.DictReader(stream))


def run_trial(binary, output, item, config, machine, env):
    trial_dir = output / item["id"]
    trial_dir.mkdir(exist_ok=True)
    previous = sorted(trial_dir.glob("attempt_*"))
    attempt = trial_dir / f"attempt_{len(previous) + 1:03d}"
    attempt.mkdir()
    schedule = attempt / "schedule.csv"
    make_schedule(schedule, config["slots"], config["slot_seconds"],
                  item["condition"], item["schedule_seed"])
    start_file = attempt / "shared_start.txt"
    ready_probe = attempt / "probe.ready"
    ready_victim = attempt / "victim.ready"
    mode = "read" if item["condition"] == "victim_read" else "sham"
    offset = item["victim_offset_index"] if item["victim_offset_index"] is not None else 0
    common = ["--device", str(config["device"]), "--schedule", str(schedule),
              "--start-file", str(start_file), "--bytes", str(config["bytes"]),
              "--sample-period-ms", str(config["sample_period_ms"]),
              "--guard-seconds", str(config["guard_seconds"])]
    probe_command = [str(binary), "--role", "probe", "--mode", "read", *common,
                     "--ready-file", str(ready_probe), "--output", str(attempt / "probe.csv"),
                     "--seed", str(item["probe_seed"])]
    victim_command = [str(binary), "--role", "victim", "--mode", mode, *common,
                      "--ready-file", str(ready_victim), "--output", str(attempt / "victim.csv"),
                      "--victim-offset", str(offset), "--seed", str(item["probe_seed"])]
    commands = [probe_command, victim_command]
    log_streams = [(attempt / "probe.log").open("w", encoding="utf-8"),
                   (attempt / "victim.log").open("w", encoding="utf-8")]
    stdout_streams = [(attempt / "probe.csv").open("w", encoding="utf-8"),
                      (attempt / "victim.csv").open("w", encoding="utf-8")]
    processes = []
    run_record = {
        "condition": item["condition"], "repeat": item["repeat"],
        "victim_offset_index": item["victim_offset_index"],
        "victim_offset_bytes": None if item["victim_offset_index"] is None else offset * CANDIDATE_SPACING,
        "schedule_seed": item["schedule_seed"], "probe_seed": item["probe_seed"],
        "commands": commands, "device": machine, "status": "starting",
        "start_at": None, "utc_started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    atomic_json(attempt / "run.json", run_record)
    try:
        for command, stdout, stderr in zip(commands, stdout_streams, log_streams):
            processes.append(subprocess.Popen(command, stdout=stdout, stderr=stderr, env=env))
        ready_deadline = time.monotonic() + 90
        while not (ready_probe.exists() and ready_victim.exists()):
            ended = [process.poll() for process in processes]
            if any(code is not None for code in ended):
                raise RuntimeError(f"A role exited before ready: {ended}")
            if time.monotonic() >= ready_deadline:
                raise RuntimeError("Timed out waiting for both HIP processes to initialize")
            time.sleep(0.1)
        start_at = time.time() + 2.0
        temporary_start = start_file.with_suffix(".tmp")
        temporary_start.write_text(f"{start_at:.9f}\n", encoding="ascii")
        temporary_start.replace(start_file)
        run_record.update(status="running", start_at=start_at,
                          start_wait_s=2.0,
                          visibility={key: env.get(key) for key in
                                      ("HIP_VISIBLE_DEVICES", "ROCR_VISIBLE_DEVICES",
                                       "HSA_ENABLE_SDMA", "HSA_ENABLE_PEER_SDMA")})
        atomic_json(attempt / "run.json", run_record)
        timeout = config["slots"] * config["slot_seconds"] + 120
        exit_codes = [process.wait(timeout=timeout) for process in processes]
        run_record.update(exit_codes=exit_codes, status="complete" if exit_codes == [0, 0] else "failed",
                          probe_samples=csv_rows(attempt / "probe.csv"),
                          victim_slot_rows=csv_rows(attempt / "victim.csv"),
                          victim_kernel_launches=csv_sum(attempt / "victim.csv", "kernel_launches"),
                          utc_finished=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
        atomic_json(attempt / "run.json", run_record)
        if exit_codes != [0, 0]:
            raise RuntimeError(f"Role process failed with exit codes {exit_codes}; inspect {attempt}")
        if run_record["probe_samples"] < 100:
            raise RuntimeError(f"Too few probe samples ({run_record['probe_samples']}); inspect {attempt}")
        if run_record["victim_slot_rows"] != config["slots"]:
            raise RuntimeError(f"Victim timeline has {run_record['victim_slot_rows']} rows, expected {config['slots']}")
        if item["condition"] == "victim_read" and run_record["victim_kernel_launches"] == 0:
            raise RuntimeError("Victim read run had no kernel launches")
        atomic_json(trial_dir / "complete.json", {**item, "attempt": attempt.name,
                                                   "probe_samples": run_record["probe_samples"]})
        return run_record
    except Exception:
        for process in processes:
            if process.poll() is None:
                process.terminate()
        for process in processes:
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        run_record.update(status="failed", error="See role logs and console for failure details",
                          utc_finished=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
        atomic_json(attempt / "run.json", run_record)
        raise
    finally:
        for stream in stdout_streams + log_streams:
            stream.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--binary", type=Path, default=Path("build/tcc_probe"))
    parser.add_argument("--device", type=int, default=0)
    parser.add_argument("--repeats", type=int, default=4,
                        help="independent runs per candidate victim offset (default: 4; screening only)")
    parser.add_argument("--sham-repeats", type=int, default=8)
    parser.add_argument("--slots", type=int, default=12)
    parser.add_argument("--slot-seconds", type=float, default=1.5)
    parser.add_argument("--guard-seconds", type=float, default=0.15)
    parser.add_argument("--sample-period-ms", type=int, default=2)
    parser.add_argument("--bytes", type=int, default=DEFAULT_BYTES)
    parser.add_argument("--seed", type=int, default=20261204)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--plan-only", action="store_true")
    args = parser.parse_args()
    if (args.device < 0 or not 3 <= args.repeats <= 12 or not 4 <= args.sham_repeats <= 20 or
            args.slots < 8 or args.slots % 2 or not 1 <= args.slot_seconds <= 10 or
            not 0.05 <= args.guard_seconds < args.slot_seconds / 2 or args.sample_period_ms < 1 or
            args.bytes < 16 * 1024 * 1024):
        parser.error("Invalid device, repetitions, slots, guard, sample period, or buffer size")

    trials = make_trials(args.repeats, args.sham_repeats, args.seed)
    runtime_s = args.slots * args.slot_seconds
    plan = {
        "experiment": "MI210 CDNA2 TCC/L2 candidate-offset contention screen",
        "device": args.device, "repeats_per_victim_offset": args.repeats,
        "sham_repeats": args.sham_repeats, "slots": args.slots,
        "slot_seconds": args.slot_seconds, "guard_seconds": args.guard_seconds,
        "sample_period_ms": args.sample_period_ms, "bytes": args.bytes,
        "candidate_offsets": [index * CANDIDATE_SPACING for index in range(CHANNEL_CANDIDATES)],
        "candidate_stride_bytes": 8192, "trials": trials,
        "interpretation": "Exploratory channel-map screening; 256B offsets and 8192B stride are hypotheses, not confirmed TCC mapping.",
    }
    estimated_minutes = len(trials) * (runtime_s + 3.0) / 60.0
    print(f"{len(trials)} runs; measurement time about {estimated_minutes:.0f} minutes plus HIP startup/analysis",
          flush=True)
    print("Each run uses separate probe and victim processes on one selected MI210.", flush=True)
    if args.plan_only:
        print(json.dumps(plan, indent=2))
        return
    if not sys.platform.startswith("linux"):
        parser.error("Run this campaign on the Linux ROCm server")
    root = Path(__file__).resolve().parent.parent
    if Path.cwd().resolve() != root:
        parser.error("Run from repository root")
    binary = args.binary.resolve(strict=True)
    help_text = subprocess.check_output([str(binary), "--help"], text=True, timeout=30)
    if "--role probe|victim" not in help_text:
        raise ValueError("Build src/tcc_probe.cpp into build/tcc_probe before running")
    machine = device_info(binary, args.device)
    fingerprint = hashlib.sha256()
    for path in (binary, Path(__file__).resolve(), Path(__file__).with_name("analyze_tcc_probe.py"),
                 root / "src/tcc_probe.cpp"):
        fingerprint.update(path.name.encode("utf-8"))
        fingerprint.update(bytes.fromhex(sha256(path)))
    plan.update(binary_sha256=sha256(binary), code_fingerprint=fingerprint.hexdigest(),
                machine=machine)
    try:
        plan["git_commit"] = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=root, text=True, stderr=subprocess.DEVNULL).strip()
        plan["git_status"] = subprocess.check_output(
            ["git", "status", "--short"], cwd=root, text=True, stderr=subprocess.DEVNULL).strip()
    except (OSError, subprocess.CalledProcessError):
        plan["git_commit"] = None
        plan["git_status"] = "unavailable"
    # Normalize integer dictionary keys and tuples exactly as they are stored in JSON;
    # the same plan must compare equal when resuming a campaign.
    plan = json.loads(json.dumps(plan))
    out = args.out.resolve()
    if args.resume:
        saved = json.loads((out / "plan.json").read_text(encoding="utf-8"))
        if saved != plan:
            raise ValueError("Resume plan, code, binary, device, or topology differs; use a new output directory")
    else:
        out.mkdir(parents=True, exist_ok=False)
        atomic_json(out / "plan.json", plan)

    import fcntl
    with (out / "campaign.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if not args.resume or not list(out.glob("environment_*.json")):
            subprocess.run([sys.executable, "scripts/collect_env.py", "--out",
                            str(out / f"environment_{time.time_ns()}.json")], check=True)
        env = os.environ.copy()
        env.pop("HSA_ENABLE_SDMA", None)
        env.pop("HSA_ENABLE_PEER_SDMA", None)
        for index, item in enumerate(trials, start=1):
            trial_dir = out / item["id"]
            if (trial_dir / "complete.json").exists():
                print(f"skip {item['id']} ({index}/{len(trials)})", flush=True)
                continue
            print(f"[{index}/{len(trials)}] {item['id']}", flush=True)
            record = run_trial(binary, out, item, plan, machine, env)
            atomic_json(out / "progress.json", {
                "completed": sum(1 for t in trials if (out / t["id"] / "complete.json").exists()),
                "total": len(trials), "last_completed": item["id"],
                "last_probe_samples": record["probe_samples"]})
        analyze(out)
        archive = out.with_name(out.name + ".tar.gz")
        partial = archive.with_name(archive.name + ".partial")
        with tarfile.open(partial, "w:gz") as package:
            package.add(out, arcname=out.name)
        partial.replace(archive)
    print(f"Complete: {out / 'analysis.txt'}; {archive}", flush=True)


if __name__ == "__main__":
    main()
