#!/usr/bin/env python3
"""Paired, drift-resistant confirmation of the MI210 H2D footprint effect."""
import argparse
import csv
import hashlib
import json
import os
from pathlib import Path
import random
import subprocess
import sys
import tarfile
import threading
import time
from types import SimpleNamespace

from analyze_toggle import windows
from run_toggle_campaign import atomic_json, monitor, preflight, sensors


def make_trials(args):
    rng = random.Random(args.seed)
    conditions = [("same_fp4_reuse", "same_group", args.same_group, 4, "reuse"),
                  ("same_fp64_spread", "same_group", args.same_group, 64, "spread"),
                  ("cross_fp64_spread", "cross_group", args.cross_group, 64, "spread"),
                  ("sham", "sham", args.same_group, 64, "spread")]
    trials = []
    for repeat in range(1, args.repeats + 1):
        block = [dict(id=f"{name}_r{repeat}", name=name, case=case, peer=peer,
                      footprint_mib=footprint, footprint_layout=layout, repeat=repeat,
                      seed=rng.getrandbits(64)) for name, case, peer, footprint, layout in conditions]
        rng.shuffle(block)
        trials.extend(block)
    return trials


def percentile(values, q):
    values = sorted(values)
    position = (len(values) - 1) * q
    low = int(position)
    high = min(low + 1, len(values) - 1)
    return values[low] + (values[high] - values[low]) * (position - low)


def bootstrap_median_ci(values, seed, samples=20000):
    rng = random.Random(seed)
    medians = []
    for _ in range(samples):
        draw = sorted(values[rng.randrange(len(values))] for _ in values)
        n = len(draw)
        medians.append((draw[(n - 1) // 2] + draw[n // 2]) / 2)
    return [percentile(medians, .025), percentile(medians, .975)]


def paired_auc(positive, negative):
    wins = sum(1 if x > y else .5 if x == y else 0 for x in positive for y in negative)
    return wins / (len(positive) * len(negative))


def summarize(root, trials):
    records = []
    for trial in trials:
        marker = root / trial["id"] / "complete.json"
        if not marker.exists():
            continue
        record = json.loads(marker.read_text(encoding="utf-8"))
        run_metadata = json.loads((root / trial["id"] / record["attempt"] / "run.json").read_text(encoding="utf-8"))
        windows_by_state = {}
        for row in record["windows"]:
            state = int(row["label"] if trial["case"] == "sham" else row["active"])
            windows_by_state.setdefault(state, []).append(row["median_us"])
        if not windows_by_state.get(0) or not windows_by_state.get(1):
            raise ValueError(f"Run has no paired on/off windows: {trial['id']}")
        active, idle = windows_by_state[1], windows_by_state[0]
        peer = root / trial["id"] / record["attempt"] / "peer.csv"
        with peer.open(newline="", encoding="utf-8") as stream:
            peer_rows = list(csv.DictReader(stream))
        active_peer_samples = [float(r.get("paced_gb_s") or r["gb_s"]) for r in peer_rows
                               if any(int(slot["active"]) == 1 and
                                      float(slot["unix_start"]) <= float(r["unix_start"]) < float(slot["unix_end"])
                                      for slot in run_metadata["timeline"])]
        auc_high = paired_auc(active, idle)
        auc_low = paired_auc(idle, active)
        records.append(dict(id=trial["id"], condition=trial["name"], repeat=trial["repeat"],
                            probe_cpu=run_metadata["probe_cpu"], peer_cpu=run_metadata["peer_cpu"],
                            active_median_us=percentile(active, .5), idle_median_us=percentile(idle, .5),
                            paired_delta_us=percentile(active, .5) - percentile(idle, .5),
                            paired_shift_percent=100*(percentile(active, .5)/percentile(idle, .5)-1),
                            window_auc=auc_high, window_auc_active_lower=auc_low,
                            active_windows=len(active), idle_windows=len(idle),
                            peer_active_median_GB_s=percentile(active_peer_samples, .5) if active_peer_samples else None))
    aggregate = []
    for condition in dict.fromkeys(trial["name"] for trial in trials):
        selected = sorted((r for r in records if r["condition"] == condition), key=lambda x: x["repeat"])
        if not selected:
            continue
        deltas = [r["paired_delta_us"] for r in selected]
        aggregate.append(dict(condition=condition, runs=len(selected),
                              run_deltas_us=deltas, median_delta_us=percentile(deltas, .5),
                              bootstrap_95pct_ci_us=bootstrap_median_ci(deltas, 20261202+len(condition)) if len(selected)>=4 else None,
                              positive_run_fraction=sum(x>0 for x in deltas)/len(deltas),
                              median_window_auc=percentile([r["window_auc"] for r in selected], .5),
                              median_window_auc_active_lower=percentile([r["window_auc_active_lower"] for r in selected], .5),
                              median_paired_shift_percent=percentile([r["paired_shift_percent"] for r in selected], .5),
                              median_peer_active_GB_s=percentile([r["peer_active_median_GB_s"] for r in selected if r["peer_active_median_GB_s"] is not None], .5) if condition!="sham" else None,
                              per_run=selected))
    result = dict(completed=len(records), planned=len(trials),
                  estimand="Within-run active-minus-idle probe median; independent unit is a complete run. Sham uses randomized pseudo-labels.",
                  conditions=aggregate)
    atomic_json(root/"analysis.json", result)
    lines=[result["estimand"],f"Completed {len(records)}/{len(trials)} runs."]
    for item in aggregate:
        lines.append(f"{item['condition']}: n={item['runs']} median_delta_us={item['median_delta_us']:.3f} CI95={item['bootstrap_95pct_ci_us']} positive_runs={item['positive_run_fraction']:.3f} median_AUC_high={item['median_window_auc']:.3f} median_AUC_low={item['median_window_auc_active_lower']:.3f} shift={item['median_paired_shift_percent']:+.4f}% peer_GB_s={item['median_peer_active_GB_s']}")
        for row in item["per_run"]:
            lines.append(f"  r{row['repeat']}: delta={row['paired_delta_us']:+.3f}us shift={row['paired_shift_percent']:+.4f}% AUC_high={row['window_auc']:.3f} AUC_low={row['window_auc_active_lower']:.3f} peer_GB_s={row['peer_active_median_GB_s']}")
    (root/"analysis.txt").write_text("\n".join(lines)+"\n",encoding="utf-8")
    return "\n".join(lines)


def run_trial(binary, directory, item, config, machine):
    labels=[0,1]*(config["slots"]//2)
    random.Random(item["seed"]).shuffle(labels)
    schedule=directory/"schedule.csv"
    with schedule.open("w",newline="",encoding="utf-8") as stream:
        writer=csv.writer(stream,lineterminator="\n");writer.writerow(("begin","end","label","active"))
        for i,label in enumerate(labels):
            writer.writerow((i*config["slot_seconds"],(i+1)*config["slot_seconds"],label,
                             label if item["case"]!="sham" else 0))
    start=time.time()+15
    env_probe=os.environ.copy();env_peer=os.environ.copy()
    env_probe["HSA_ENABLE_SDMA"]="1";env_peer["HSA_ENABLE_SDMA"]="1"
    stop=threading.Event();watcher=threading.Thread(target=monitor,args=(sensors(machine["topology"]),directory/"telemetry.jsonl",stop),daemon=True);watcher.start()
    commands=[];processes=[];streams=[]
    metadata=dict(item,start_at=start,exit_codes=[],commands=commands,probe_cpu=machine["probe_cpu"],peer_cpu=machine["peer_cpu"],timeline=[])
    try:
        roles=(("probe",config["device"],machine["probe_cpu"],"h2d",64,64,64,"spread",None,env_probe),
               ("peer",item["peer"],machine["peer_cpu"],"h2d",64,item["footprint_mib"],
                item.get("copy_mib",4),item["footprint_layout"],item.get("target_gb_s"),env_peer))
        for role,device,cpu,direction,size,footprint,chunk,layout,target_gb_s,env in roles:
            command=[str(binary),"--device",str(device),"--cpu",str(cpu),"--direction",direction,"--memory","pinned",
                     "--bytes",str(size*1024**2),"--copy-bytes",str(chunk*1024**2),
                     "--footprint",str(footprint*1024**2),"--footprint-layout",layout,
                     "--seconds",str(config["slots"]*config["slot_seconds"]),
                     "--start-at",str(start),"--placement",str(directory/f"{role}_placement.txt")]
            if target_gb_s is not None:
                command += ["--target-gb-s",str(target_gb_s)]
            if role=="peer": command += ["--schedule",str(schedule),"--timeline",str(directory/"timeline.csv")]
            commands.append(command)
            out=(directory/f"{role}.csv").open("w",encoding="utf-8");err=(directory/f"{role}.log").open("w",encoding="utf-8");streams += [out,err]
            processes.append(subprocess.Popen(command,stdout=out,stderr=err,env=env))
        deadline=time.monotonic()+config["slots"]*config["slot_seconds"]+135
        while True:
            codes=[p.poll() for p in processes]
            if any(c is not None and c!=0 for c in codes): raise RuntimeError(f"Role failed in {directory}")
            if all(c is not None for c in codes): break
            if time.monotonic()>deadline: raise TimeoutError(str(directory))
            time.sleep(.2)
    finally:
        for proc in processes:
            if proc.poll() is None:
                proc.terminate()
                try: proc.wait(timeout=5)
                except subprocess.TimeoutExpired: proc.kill();proc.wait()
        metadata["exit_codes"]=[p.returncode for p in processes]
        for stream in streams: stream.close()
        stop.set();watcher.join(timeout=5)
        if (directory/"timeline.csv").exists():
            with (directory/"timeline.csv").open(newline="") as f: metadata["timeline"]=list(csv.DictReader(f))
        atomic_json(directory/"run.json",metadata)
    if any(metadata["exit_codes"]): raise RuntimeError(f"GPU process failed in {directory}")
    if len(metadata["timeline"])!=config["slots"]: raise ValueError("Missing peer schedule slots")
    for i,slot in enumerate(metadata["timeline"]):
        if int(slot["label"])!=labels[i] or abs(float(slot["unix_start"])-(start+i*config["slot_seconds"]))>.25:
            raise ValueError("Schedule timing/label mismatch")
        expected=labels[i] if item["case"]!="sham" else 0
        if int(slot["active"])!=expected: raise ValueError("Peer active state mismatch")
    return [dict(row,active=0 if item["case"]=="sham" else row["active"]) for row in windows(directory,config["guard_seconds"])]


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out",type=Path,required=True);p.add_argument("--binary",type=Path,default=Path("build/transfer_bench"))
    p.add_argument("--device",type=int,default=0);p.add_argument("--same-group",type=int,default=1);p.add_argument("--cross-group",type=int,default=2)
    p.add_argument("--probe-cpu",type=int);p.add_argument("--peer-cpu",type=int);p.add_argument("--repeats",type=int,default=8)
    p.add_argument("--slots",type=int,default=16);p.add_argument("--slot-seconds",type=float,default=3);p.add_argument("--guard-seconds",type=float,default=.25)
    p.add_argument("--seed",type=int,default=20261202);p.add_argument("--resume",action="store_true");p.add_argument("--plan-only",action="store_true")
    a=p.parse_args()
    if len({a.device,a.same_group,a.cross_group})!=3 or a.repeats<6 or a.repeats>20 or a.slots<10 or a.slots%2 or not 2<=a.slot_seconds<=10 or not .1<=a.guard_seconds<a.slot_seconds/2:
        p.error("Need distinct devices, 6..20 repeats, even slots >=10, slot 2..10s, valid guard")
    trials=make_trials(a)
    config=dict(device=a.device,same_group=a.same_group,cross_group=a.cross_group,repeats=a.repeats,slots=a.slots,
                slot_seconds=a.slot_seconds,guard_seconds=a.guard_seconds,probe_bytes=64*1024**2,probe_footprint_mib=64,
                probe_direction="h2d",peer_direction="h2d",probe_sdma="1",peer_sdma="1",
                copy_chunk_mib=4,peer_footprint_layouts={"4":"reuse","64":"spread"},trials=trials)
    print(f"{len(trials)} runs; approximately {len(trials)*(a.slots*a.slot_seconds+18)/60:.0f} minutes",flush=True)
    if a.plan_only: print(json.dumps(config,indent=2));return
    if not sys.platform.startswith("linux"):p.error("Run on Linux ROCm server")
    root=Path(__file__).resolve().parent.parent
    if Path.cwd().resolve()!=root:p.error("Run from repository root")
    binary=a.binary.resolve(strict=True)
    help_text=subprocess.check_output([str(binary),"--help"],text=True)
    if any(flag not in help_text for flag in ("--footprint", "--footprint-layout", "--copy-bytes")):
        raise ValueError("Recompile binary with matched-copy footprint support")
    machine=preflight(binary,SimpleNamespace(device=a.device,same_group=a.same_group,cross_group=a.cross_group,probe_cpu=a.probe_cpu,peer_cpu=a.peer_cpu))
    digest=hashlib.sha256()
    for f in (binary,Path(__file__).resolve(),root/"scripts/run_toggle_campaign.py",root/"scripts/analyze_toggle.py",root/"src/transfer_bench.cpp"):
        digest.update(f.read_bytes())
    config.update(fingerprint=digest.hexdigest(),probe_cpu=machine["probe_cpu"],peer_cpu=machine["peer_cpu"],devices=machine["devices"],topology=machine["topology"])
    config=json.loads(json.dumps(config));out=a.out.resolve()
    if a.resume:
        if json.loads((out/"plan.json").read_text())!=config:raise ValueError("Resume config, binary, or topology mismatch")
    else:out.mkdir(parents=True,exist_ok=False);atomic_json(out/"plan.json",config)
    import fcntl
    with (out/"campaign.lock").open("a+") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB);atomic_json(out/"machine.json",machine);(out/"devices.txt").write_text(machine["listing"])
        subprocess.run([sys.executable,"scripts/collect_env.py","--out",str(out/f"environment_{time.time_ns()}.json")],check=True)
        for i,item in enumerate(trials):
            trial=out/item["id"]
            if (trial/"complete.json").exists():print(f"skip {item['id']}",flush=True);continue
            trial.mkdir(exist_ok=True);attempt=trial/f"attempt_{len(list(trial.glob('attempt_*')))+1:03d}";attempt.mkdir()
            print(f"[{i+1}/{len(trials)}] {item['id']}",flush=True)
            rows=run_trial(binary,attempt,item,config,machine)
            atomic_json(trial/"complete.json",dict(item,attempt=attempt.name,windows=rows))
            print(summarize(out,trials),flush=True);time.sleep(1)
        print(summarize(out,trials),flush=True)
        archive=out.with_name(out.name+".tar.gz");partial=archive.with_name(archive.name+".partial")
        with tarfile.open(partial,"w:gz") as package:package.add(out,arcname=out.name)
        partial.replace(archive)
    print(f"Complete: {out/'analysis.txt'}; {archive}",flush=True)


if __name__=="__main__":main()
