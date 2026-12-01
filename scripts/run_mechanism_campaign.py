#!/usr/bin/env python3
"""Mechanism controls for cross-GPU transfer timing. Linux/ROCm, no sudo."""
import argparse
import csv
import hashlib
import json
import math
import os
from pathlib import Path
import random
import subprocess
import sys
import tarfile
import threading
import time
from types import SimpleNamespace

from run_toggle_campaign import atomic_json, monitor, preflight, sensors
from analyze_toggle import windows


def make_plan(args):
    rng = random.Random(args.seed)
    conditions = []
    # Probe = GPU0; same-group peer = GPU1; cross-group peer = GPU2.
    for probe_dir in ("h2d", "d2h"):
        for peer_dir in ("h2d", "d2h"):
            for footprint in (4, 64):
                for case, peer in (("same_group", args.same_group), ("cross_group", args.cross_group)):
                    conditions.append(dict(case=case, peer=peer, probe_direction=probe_dir,
                                           peer_direction=peer_dir, peer_footprint_mib=footprint))
        conditions.append(dict(case="sham", peer=args.same_group, probe_direction=probe_dir,
                               peer_direction="h2d", peer_footprint_mib=64))
    trials = []
    for repeat in range(1, args.repeats + 1):
        block = [dict(condition, repeat=repeat, split="train" if repeat <= args.repeats // 2 else "test",
                      seed=rng.getrandbits(64)) for condition in conditions]
        rng.shuffle(block)
        trials.extend(block)
    for index, trial in enumerate(trials):
        trial["id"] = f"{index:03d}_{trial['case']}_{trial['probe_direction']}_{trial['peer_direction']}_fp{trial['peer_footprint_mib']}_r{trial['repeat']}"
    return trials


def analyze(out, trials, config):
    complete = []
    for item in trials:
        marker = out / item["id"] / "complete.json"
        if marker.exists():
            complete.append(json.loads(marker.read_text(encoding="utf-8")))
    rows = []
    keys = ("probe_direction", "peer_direction", "peer_footprint_mib")
    for sdma in ("1",):
        for probe_dir in ("h2d", "d2h"):
            for peer_dir in ("h2d", "d2h"):
                for footprint in (4, 64):
                    selected_train = [r for r in complete if r["case"] == "same_group" and r["split"] == "train"
                                      and (r["probe_direction"], r["peer_direction"], r["peer_footprint_mib"]) == (probe_dir, peer_dir, footprint)]
                    if len(selected_train) != config["repeats"] // 2:
                        continue
                    train = [dict(w, label=int(w["active"])) for r in selected_train for w in r["windows"]]
                    positives = [w["median_us"] for w in train if w["label"]]
                    negatives = [w["median_us"] for w in train if not w["label"]]
                    threshold = (sorted(positives)[len(positives)//2] + sorted(negatives)[len(negatives)//2]) / 2
                    for case in ("same_group", "cross_group", "sham"):
                        selected = [r for r in complete if r["case"] == case and r["split"] == "test"
                                    and r["probe_direction"] == probe_dir
                                    and ((case == "sham" and peer_dir == "h2d" and footprint == 64)
                                         or (case != "sham" and (r["peer_direction"], r["peer_footprint_mib"]) == (peer_dir, footprint)))]
                        for r in selected:
                            positives_n = [w for w in r["windows"] if w["active"]]
                            negatives_n = [w for w in r["windows"] if not w["active"]]
                            tpr = sum(w["median_us"] >= threshold for w in positives_n) / len(positives_n) if positives_n else None
                            fpr = sum(w["median_us"] >= threshold for w in negatives_n) / len(negatives_n)
                            ba = (tpr + 1 - fpr) / 2 if tpr is not None else None
                            rows.append(dict(id=r["id"], case=case, probe_direction=probe_dir,
                                             peer_direction=r["peer_direction"], peer_footprint_mib=r["peer_footprint_mib"],
                                             repeat=r["repeat"], split=r["split"], threshold_us=threshold,
                                             active_median_us=sorted(w["median_us"] for w in positives_n)[len(positives_n)//2] if positives_n else None,
                                             idle_median_us=sorted(w["median_us"] for w in negatives_n)[len(negatives_n)//2],
                                             shift_percent=(100*(sorted(w["median_us"] for w in positives_n)[len(positives_n)//2] /
                                                                  sorted(w["median_us"] for w in negatives_n)[len(negatives_n)//2]-1)) if positives_n else None,
                                             tpr=tpr, fpr=fpr, balanced_accuracy=ba,
                                             windows=len(r["windows"]), samples_per_window_median=sorted(w["samples"] for w in r["windows"])[len(r["windows"])//2]))
    summary = dict(completed=len(complete), planned=len(trials), metrics=rows,
                   note="Thresholds trained only on same-group repeats 1-2, separately for probe/victim direction and victim footprint. Test is repeats 3-4. Sham has no victim transfers; its random labels are ignored and all windows count as idle.")
    atomic_json(out / "analysis.json", summary)
    lines = [summary["note"], f"Completed {len(complete)}/{len(trials)} runs."]
    for row in rows:
        lines.append(json.dumps(row, sort_keys=True))
    (out / "analysis.txt").write_text("\n".join(lines)+"\n", encoding="utf-8")
    return "\n".join(lines)


def run_trial(binary, directory, item, config, machine):
    duration = config["slots"] * config["slot_seconds"]
    labels = [0, 1] * (config["slots"] // 2)
    random.Random(item["seed"]).shuffle(labels)
    schedule = directory / "schedule.csv"
    with schedule.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(("begin", "end", "label", "active"))
        for i, label in enumerate(labels):
            active = label if item["case"] != "sham" else 0
            writer.writerow((i*config["slot_seconds"], (i+1)*config["slot_seconds"], label, active))
    start = time.time() + 15
    probe_env, peer_env = os.environ.copy(), os.environ.copy()
    probe_env["HSA_ENABLE_SDMA"] = config["probe_sdma"]
    peer_env["HSA_ENABLE_SDMA"] = config["peer_sdma"]
    commands, procs, streams = [], [], []
    stop = threading.Event()
    watcher = threading.Thread(target=monitor, args=(sensors(machine["topology"]), directory/"telemetry.jsonl", stop), daemon=True)
    watcher.start()
    metadata = dict(item, start_at=start, exit_codes=[], commands=commands,
                    probe_cpu=machine["probe_cpu"], peer_cpu=machine["peer_cpu"],
                    probe_sdma=config["probe_sdma"], peer_sdma=config["peer_sdma"])
    try:
        roles = [("probe", config["device"], machine["probe_cpu"], item["probe_direction"], config["probe_bytes"], config["probe_footprint_mib"], probe_env),
                 ("peer", item["peer"], machine["peer_cpu"], item["peer_direction"], config["peer_bytes"], item["peer_footprint_mib"], peer_env)]
        for role, device, cpu, direction, size, footprint, env in roles:
            command = [str(binary), "--device", str(device), "--cpu", str(cpu), "--direction", direction,
                       "--memory", "pinned", "--bytes", str(size), "--footprint", str(footprint*1024**2),
                       "--seconds", str(duration), "--start-at", str(start), "--placement", str(directory/f"{role}_placement.txt")]
            if role == "peer":
                command += ["--schedule", str(schedule), "--timeline", str(directory/"timeline.csv")]
            commands.append(command)
            stdout=(directory/f"{role}.csv").open("w",encoding="utf-8")
            stderr=(directory/f"{role}.log").open("w",encoding="utf-8")
            streams += [stdout,stderr]
            procs.append(subprocess.Popen(command,stdout=stdout,stderr=stderr,env=env))
        deadline=time.monotonic()+duration+135
        while True:
            codes=[proc.poll() for proc in procs]
            if any(code is not None and code != 0 for code in codes):
                raise RuntimeError(f"GPU role failed, inspect {directory}")
            if all(code is not None for code in codes): break
            if time.monotonic()>deadline: raise TimeoutError(str(directory))
            time.sleep(.2)
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.terminate()
                try: proc.wait(timeout=5)
                except subprocess.TimeoutExpired: proc.kill(); proc.wait()
        metadata["exit_codes"]=[p.returncode for p in procs]
        for stream in streams: stream.close()
        stop.set(); watcher.join(timeout=5)
        atomic_json(directory/"run.json",metadata)
    with (directory/"timeline.csv").open(newline="") as stream:
        timeline=list(csv.DictReader(stream))
    if len(timeline)!=config["slots"]: raise ValueError("Missing schedule slots")
    for index,slot in enumerate(timeline):
        if int(slot["label"])!=labels[index] or abs(float(slot["unix_start"])-(start+index*config["slot_seconds"]))>.25:
            raise ValueError("Schedule label or timing mismatch")
        expected=labels[index] if item["case"]!="sham" else 0
        if int(slot["active"])!=expected: raise ValueError("Peer activity mismatch")
    rows=windows(directory,config["guard_seconds"])
    return [dict(row,active=row["active"] if item["case"]!="sham" else 0) for row in rows]


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out",type=Path,required=True); p.add_argument("--binary",type=Path,default=Path("build/transfer_bench"))
    p.add_argument("--device",type=int,default=0); p.add_argument("--same-group",type=int,default=1); p.add_argument("--cross-group",type=int,default=2)
    p.add_argument("--probe-cpu",type=int); p.add_argument("--peer-cpu",type=int)
    p.add_argument("--repeats",type=int,default=4); p.add_argument("--slots",type=int,default=20); p.add_argument("--slot-seconds",type=float,default=3)
    p.add_argument("--guard-seconds",type=float,default=.25); p.add_argument("--seed",type=int,default=20261201)
    p.add_argument("--resume",action="store_true"); p.add_argument("--plan-only",action="store_true")
    a=p.parse_args()
    if len({a.device,a.same_group,a.cross_group})!=3 or a.repeats<4 or a.repeats>12 or a.repeats%2 or a.slots<10 or a.slots%2 or not 2<=a.slot_seconds<=10 or not .1<=a.guard_seconds<a.slot_seconds/2:
        p.error("Need 3 distinct GPUs, even repeats 4..12, even slots >=10, slot duration 2..10s and a valid guard")
    trials=make_plan(a)
    config=dict(device=a.device,same_group=a.same_group,cross_group=a.cross_group,repeats=a.repeats,slots=a.slots,
                slot_seconds=a.slot_seconds,guard_seconds=a.guard_seconds,probe_bytes=64*1024**2,peer_bytes=64*1024**2,
                probe_footprint_mib=64,probe_sdma="1",peer_sdma="1",trials=trials)
    print(f"{len(trials)} runs; approximately {len(trials)*(a.slots*a.slot_seconds+18)/60:.0f} minutes",flush=True)
    if a.plan_only: print(json.dumps(config,indent=2)); return
    if not sys.platform.startswith("linux"): p.error("Run on Linux ROCm server")
    root=Path(__file__).resolve().parent.parent
    if Path.cwd().resolve()!=root: p.error("Run from repository root")
    binary=a.binary.resolve(strict=True)
    machine=preflight(binary,SimpleNamespace(device=a.device,same_group=a.same_group,cross_group=a.cross_group,probe_cpu=a.probe_cpu,peer_cpu=a.peer_cpu))
    if "--footprint" not in subprocess.check_output([str(binary),"--help"],text=True): raise ValueError("Recompile benchmark with --footprint support")
    digest=hashlib.sha256()
    for f in (binary,Path(__file__).resolve(),root/"scripts/run_toggle_campaign.py",root/"scripts/analyze_toggle.py",root/"src/transfer_bench.cpp"):
        digest.update(f.read_bytes())
    config.update(fingerprint=digest.hexdigest(),probe_cpu=machine["probe_cpu"],peer_cpu=machine["peer_cpu"],devices=machine["devices"],topology=machine["topology"])
    config=json.loads(json.dumps(config)); out=a.out.resolve()
    if a.resume:
        if json.loads((out/"plan.json").read_text())!=config: raise ValueError("Resume configuration or binary differs")
    else:
        out.mkdir(parents=True,exist_ok=False); atomic_json(out/"plan.json",config)
    import fcntl
    with (out/"campaign.lock").open("a+") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        atomic_json(out/"machine.json",machine); (out/"devices.txt").write_text(machine["listing"])
        subprocess.run([sys.executable,"scripts/collect_env.py","--out",str(out/f"environment_{time.time_ns()}.json")],check=True)
        for i,item in enumerate(trials):
            trial=out/item["id"]
            if (trial/"complete.json").exists(): print(f"skip {item['id']}",flush=True); continue
            trial.mkdir(exist_ok=True); attempt=trial/f"attempt_{len(list(trial.glob('attempt_*')))+1:03d}"; attempt.mkdir()
            print(f"[{i+1}/{len(trials)}] {item['id']}",flush=True)
            rows=run_trial(binary,attempt,item,config,machine)
            atomic_json(trial/"complete.json",dict(item,attempt=attempt.name,windows=rows))
            print(analyze(out,trials,config),flush=True)
            time.sleep(1)
        print(analyze(out,trials,config),flush=True)
        archive=out.with_name(out.name+".tar.gz"); partial=archive.with_name(archive.name+".partial")
        with tarfile.open(partial,"w:gz") as package: package.add(out,arcname=out.name)
        partial.replace(archive)
    print(f"Complete: {out/'analysis.txt'}; {archive}",flush=True)


if __name__=="__main__": main()

