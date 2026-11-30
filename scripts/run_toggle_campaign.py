#!/usr/bin/env python3
"""Randomized transfer/idle campaign. Linux, HIP binary, Python stdlib; no sudo."""
import argparse
import csv
import hashlib
import json
import math
import os
from pathlib import Path
import random
import re
import subprocess
import sys
import tarfile
import threading
import time

from analyze_toggle import analyze, windows


def atomic_json(path, value):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, indent=2), encoding="utf-8")
    temporary.replace(path)


def cpu_list(text):
    result = set()
    for part in text.strip().split(","):
        limits = [int(x) for x in part.split("-")]
        result.update(range(limits[0], limits[-1] + 1))
    return result


def physical_core(cpu):
    root = Path(f"/sys/devices/system/cpu/cpu{cpu}/topology")
    return tuple((root / name).read_text().strip() for name in ("physical_package_id", "core_id"))


def preflight(binary, args):
    help_text = subprocess.check_output([str(binary), "--help"], text=True, timeout=30)
    if "--schedule" not in help_text or "--cpu" not in help_text:
        raise ValueError("Recompile transfer_bench: binary lacks schedule/CPU options")
    listing = subprocess.check_output([str(binary), "--list"], text=True, timeout=60)
    devices = {int(i): bdf for i, bdf in re.findall(r"device=(\d+) bdf=([\da-fA-F:.]+)", listing)}
    chosen = [args.device, args.same_group, args.cross_group]
    if any(device not in devices for device in chosen):
        raise ValueError("Requested HIP device missing from --list")
    topology = {}
    for device in chosen:
        path = Path("/sys/bus/pci/devices") / devices[device]
        resolved = path.resolve(strict=True)
        ancestors = []
        for parent in [resolved] + list(resolved.parents):
            if not (parent / "vendor").exists():
                continue
            entry = {"bdf": parent.name}
            for key in ("vendor", "numa_node", "current_link_speed", "current_link_width"):
                try:
                    entry[key] = (parent / key).read_text().strip()
                except OSError:
                    entry[key] = None
            ancestors.append(entry)
        topology[device] = dict(bdf=devices[device], path=str(resolved), ancestors=ancestors,
                                local_cpulist=(path / "local_cpulist").read_text().strip())
    roots = [next(p for p in Path(topology[d]["path"]).parts if p.startswith("pci0000:")) for d in chosen]
    if roots[0] != roots[1] or roots[0] == roots[2]:
        raise ValueError("same/cross PCI root grouping differs from campaign_01; inspect topology")
    allowed = os.sched_getaffinity(0)
    local = cpu_list(topology[args.device]["local_cpulist"]) & allowed
    if not local:
        raise ValueError("No allowed CPU local to probe GPU")
    candidates, cores = [], set()
    for cpu in sorted(local):
        core = physical_core(cpu)
        if core not in cores:
            candidates.append(cpu)
            cores.add(core)
    probe_cpu = args.probe_cpu if args.probe_cpu is not None else candidates[0]
    peer_cpu = args.peer_cpu if args.peer_cpu is not None else next(
        (c for c in candidates if physical_core(c) != physical_core(probe_cpu)), None)
    if peer_cpu is None or probe_cpu not in local or peer_cpu not in local:
        raise ValueError("Both CPUs must be allowed and local to probe GPU")
    if physical_core(probe_cpu) == physical_core(peer_cpu):
        raise ValueError("Probe and peer must use different physical cores")
    if any(peer_cpu not in cpu_list(topology[d]["local_cpulist"]) for d in chosen):
        raise ValueError("Peer CPU is not local to all chosen GPUs; inspect changed NUMA topology")
    return dict(devices=devices, listing=listing, topology=topology,
                probe_cpu=probe_cpu, peer_cpu=peer_cpu, allowed_cpus=sorted(allowed),
                memory_policy="CPU affinity before allocation; no forced NUMA memory binding. See placement files.")


def sensors(topology):
    result = {}
    for device, info in topology.items():
        root = Path("/sys/bus/pci/devices") / info["bdf"]
        for path in [root / "pp_dpm_sclk"] + list(root.glob("hwmon/hwmon*/temp*_input")) + list(root.glob("hwmon/hwmon*/power*_average")):
            if path.is_file():
                result[f"gpu{device}/{path.name}"] = path
    return result


def monitor(paths, target, stop):
    with target.open("w", encoding="utf-8") as stream:
        while not stop.is_set():
            record = {"unix_time": time.time(), "sensors": {}}
            for key, path in paths.items():
                try:
                    record["sensors"][key] = path.read_text().strip()
                except OSError as error:
                    record["sensors"][key] = {"error": str(error)}
            stream.write(json.dumps(record) + "\n")
            stream.flush()
            stop.wait(2)


def run_trial(binary, directory, item, config, machine):
    duration = config["slots"] * config["slot_seconds"]
    labels = [0, 1] * (config["slots"] // 2)
    random.Random(item["seed"]).shuffle(labels)
    schedule = directory / "schedule.csv"
    with schedule.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(("begin", "end", "label", "active"))
        for i, label in enumerate(labels):
            writer.writerow((i * config["slot_seconds"], (i + 1) * config["slot_seconds"], label,
                             label if item["case"] != "sham" else 0))
    start = time.time() + 15
    env = os.environ.copy()
    env["HSA_ENABLE_SDMA"] = item["sdma"]
    commands, processes, streams = [], [], []
    stop = threading.Event()
    watcher = threading.Thread(target=monitor, args=(sensors(machine["topology"]), directory / "telemetry.jsonl", stop), daemon=True)
    watcher.start()
    metadata = dict(item, start_at=start, exit_codes=[], commands=commands,
                    probe_cpu=machine["probe_cpu"], peer_cpu=machine["peer_cpu"],
                    visibility={k: env.get(k) for k in ("HIP_VISIBLE_DEVICES", "ROCR_VISIBLE_DEVICES", "HSA_ENABLE_SDMA", "HSA_ENABLE_PEER_SDMA")})
    try:
        for role, device, cpu in (("probe", config["device"], machine["probe_cpu"]),
                                  ("peer", item["peer"], machine["peer_cpu"])):
            command = [str(binary), "--device", str(device), "--cpu", str(cpu), "--direction", "h2d",
                       "--memory", "pinned", "--bytes", str(config["bytes"]), "--seconds", str(duration),
                       "--start-at", str(start), "--placement", str(directory / f"{role}_placement.txt")]
            if role == "peer":
                command += ["--schedule", str(schedule), "--timeline", str(directory / "timeline.csv")]
            commands.append(command)
            output = (directory / f"{role}.csv").open("w", encoding="utf-8")
            log = (directory / f"{role}.log").open("w", encoding="utf-8")
            streams.extend((output, log))
            processes.append(subprocess.Popen(command, stdout=output, stderr=log, env=env))
        deadline = time.monotonic() + duration + 135
        while True:
            codes = [process.poll() for process in processes]
            if any(code is not None and code != 0 for code in codes):
                raise RuntimeError(f"Role failed. Inspect {directory}/probe.log and peer.log")
            if all(code is not None for code in codes):
                break
            if time.monotonic() > deadline:
                raise TimeoutError(f"Role timed out: {directory}")
            time.sleep(.2)
    finally:
        for process in processes:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
        metadata["exit_codes"] = [p.returncode for p in processes]
        for stream in streams:
            stream.close()
        stop.set()
        watcher.join(timeout=5)
        atomic_json(directory / "run.json", metadata)
    with (directory / "timeline.csv").open(newline="") as stream:
        timeline = list(csv.DictReader(stream))
    if len(timeline) != config["slots"]:
        raise ValueError("Missing timeline slots")
    for index, slot in enumerate(timeline):
        if int(slot["slot"]) != index or int(slot["label"]) != labels[index]:
            raise ValueError("Timeline differs from schedule")
        expected = labels[index] if item["case"] != "sham" else 0
        if int(slot["active"]) != expected:
            raise ValueError("Unexpected active state")
        if abs(float(slot["unix_start"]) - (start + index * config["slot_seconds"])) > .25:
            raise ValueError("Slot start missed deadline by >250 ms")
        if abs(float(slot["unix_end"]) - (start + (index + 1) * config["slot_seconds"])) > .25:
            raise ValueError("Slot end missed deadline by >250 ms")
    return windows(directory, config["guard_seconds"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--binary", type=Path, default=Path("build/transfer_bench"))
    parser.add_argument("--device", type=int, default=0)
    parser.add_argument("--same-group", type=int, default=1)
    parser.add_argument("--cross-group", type=int, default=2)
    parser.add_argument("--probe-cpu", type=int)
    parser.add_argument("--peer-cpu", type=int)
    parser.add_argument("--repeats", type=int, default=6)
    parser.add_argument("--slots", type=int, default=40)
    parser.add_argument("--slot-seconds", type=float, default=5)
    parser.add_argument("--guard-seconds", type=float, default=.5)
    parser.add_argument("--seed", type=int, default=20261130)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--plan-only", action="store_true")
    args = parser.parse_args()
    if (len({args.device, args.same_group, args.cross_group}) != 3 or args.repeats < 4 or args.repeats > 20
            or args.repeats % 2 or args.slots < 4 or args.slots % 2
            or not math.isfinite(args.slot_seconds) or not 2 <= args.slot_seconds <= 30
            or not math.isfinite(args.guard_seconds) or not .25 <= args.guard_seconds < args.slot_seconds / 2
            or args.slots * args.slot_seconds > 3600):
        parser.error("Require 3 distinct GPUs, even repeats 4..20, even slots >=4, slot seconds 2..30, guard .25..half-slot, duration <=3600")
    trials = []
    rng = random.Random(args.seed)
    for repeat in range(1, args.repeats + 1):
        block = [dict(repeat=repeat, split="train" if repeat <= args.repeats // 2 else "test",
                      sdma=sdma, case=case, peer=peer, seed=rng.getrandbits(64))
                 for sdma in ("1", "0") for case, peer in (("same_group", args.same_group),
                     ("cross_group", args.cross_group), ("sham", args.same_group))]
        rng.shuffle(block)
        trials.extend(block)
    for i, item in enumerate(trials):
        item["id"] = f"{i:03d}_{item['case']}_sdma{item['sdma']}_r{item['repeat']}"
    print(f"{len(trials)} runs; about {len(trials) * (args.slots * args.slot_seconds + 18) / 60:.0f} minutes plus setup/analysis/archive", flush=True)
    config = dict(device=args.device, same_group=args.same_group, cross_group=args.cross_group,
                  slots=args.slots, slot_seconds=args.slot_seconds, guard_seconds=args.guard_seconds,
                  bytes=64 * 1024**2, trials=trials)
    if args.plan_only:
        print(json.dumps(config, indent=2))
        return
    if not sys.platform.startswith("linux"):
        parser.error("Run GPU campaign on the Linux server")
    root = Path(__file__).resolve().parent.parent
    if Path.cwd().resolve() != root:
        parser.error("Run from repository root")
    binary = args.binary.resolve(strict=True)
    machine = preflight(binary, args)
    print(f"Probe CPU={machine['probe_cpu']}, peer CPU={machine['peer_cpu']}; memory placement will be recorded", flush=True)
    digest = hashlib.sha256()
    for path in (binary, Path(__file__).resolve(), root / "scripts/analyze_toggle.py",
                 root / "scripts/collect_env.py", root / "src/transfer_bench.cpp"):
        digest.update(path.read_bytes())
    config.update(fingerprint=digest.hexdigest(), probe_cpu=machine["probe_cpu"], peer_cpu=machine["peer_cpu"],
                  devices=machine["devices"], topology=machine["topology"],
                  visibility={k: os.environ.get(k) for k in ("HIP_VISIBLE_DEVICES", "ROCR_VISIBLE_DEVICES", "HSA_ENABLE_PEER_SDMA")})
    # JSON normalizes integer dictionary keys, including HIP device indices.
    config = json.loads(json.dumps(config))
    out = args.out.resolve()
    if args.resume:
        if json.loads((out / "plan.json").read_text()) != config:
            raise ValueError("Resume config/code/binary/topology changed; use original version or a new directory")
    else:
        out.mkdir(parents=True, exist_ok=False)
        atomic_json(out / "plan.json", config)
    lock = out / "campaign.lock"
    with lock.open("a+") as lock_stream:
        import fcntl
        fcntl.flock(lock_stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        atomic_json(out / "machine.json", machine)
        (out / "devices.txt").write_text(machine["listing"], encoding="utf-8")
        subprocess.run([sys.executable, "scripts/collect_env.py", "--out", str(out / f"environment_{time.time_ns()}.json")], check=True)
        for index, item in enumerate(trials):
            trial = out / item["id"]
            marker = trial / "complete.json"
            if marker.exists():
                print(f"[{index + 1}/{len(trials)}] skip {item['id']}", flush=True)
                continue
            trial.mkdir(exist_ok=True)
            attempt = trial / f"attempt_{len(list(trial.glob('attempt_*'))) + 1:03d}"
            attempt.mkdir()
            print(f"[{index + 1}/{len(trials)}] {item['id']} -> {attempt.name}", flush=True)
            rows = run_trial(binary, attempt, item, config, machine)
            atomic_json(marker, dict(item, attempt=attempt.name, windows=rows))
            print(analyze(out), flush=True)
            time.sleep(3)
        print(analyze(out), flush=True)
        archive = out.with_name(out.name + ".tar.gz")
        temporary = archive.with_name(archive.name + ".partial")
        print(f"Archiving to {archive}", flush=True)
        with tarfile.open(temporary, "w:gz") as package:
            package.add(out, arcname=out.name)
        temporary.replace(archive)
    print(f"Complete: {out / 'analysis.txt'}; {archive}", flush=True)


if __name__ == "__main__":
    main()
