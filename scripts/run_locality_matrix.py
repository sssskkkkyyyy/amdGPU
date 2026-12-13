"""One-command locality mechanism campaign. No cross-process sampling."""
import argparse
import csv
import hashlib
import json
import math
import os
from pathlib import Path
import random
import statistics
import subprocess
import sys
import tarfile
import time

ROOT = Path(__file__).resolve().parents[1]
GROUPS = [("traffic", ["TCC_READ", "TCC_REQ", "TCC_BUSY"]),
          ("cache", ["TCC_READ", "TCC_HIT", "TCC_MISS"])]


def save(path, value):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, indent=2), encoding="utf-8")
    tmp.replace(path)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def execute(argv, folder, timeout):
    save(folder / "command.json", [str(v) for v in argv])
    with (folder / "process.log").open("w", encoding="utf-8") as log:
        # rocprofv3 launches children. Kill the process group on a timeout.
        process = subprocess.Popen(argv, cwd=folder, stdout=log,
                                   stderr=subprocess.STDOUT, start_new_session=True)
        try:
            code = process.wait(timeout=timeout)
        except BaseException:
            import signal
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
            raise
        if code:
            raise RuntimeError(f"exit={code}; inspect {folder / 'process.log'}")


def parse(folder, order, counters):
    with (folder / "times.csv").open() as stream:
        times = list(csv.DictReader(stream))
    if "".join(t["condition"] for t in times) != order:
        raise ValueError("Kernel sequence incomplete")
    rows = []
    for t in times:
        us = float(t["elapsed_ms"]) * 1000
        if not math.isfinite(us) or us <= 0:
            raise ValueError("Invalid HIP event time")
        rows.append(dict(condition=t["condition"], event_us=us))
    if not counters:
        return rows
    files = list(folder.rglob("*_results.json"))
    if len(files) != 1:
        raise ValueError(f"Expected one profiler JSON, got {len(files)}")
    doc = json.loads(files[0].read_text())["rocprofiler-sdk-tool"][0]
    names = {(c["agent_id"]["handle"], c["id"]["handle"]): c["name"]
             for c in doc["counters"] if "agent_id" in c}
    symbols = {s["kernel_id"]: (s.get("demangled_kernel_name") or s["kernel_name"])
               for s in doc["kernel_symbols"]}
    events = [cb["dispatch_data"] | {"records": cb["records"]}
              for cb in doc["callback_records"]["counter_collection"]
              if "locality_" in symbols.get(cb["dispatch_data"]["dispatch_info"]["kernel_id"], "")]
    events.sort(key=lambda e: e["dispatch_info"]["dispatch_id"])
    if len(events) != len(rows) or len({e["dispatch_info"]["dispatch_id"] for e in events}) != len(rows):
        raise ValueError("Profile dispatch count mismatch or duplicate dispatch")
    for row, event in zip(rows, events):
        info = event["dispatch_info"]
        if ("locality_compute" in symbols[info["kernel_id"]]) != (row["condition"] == "C"):
            raise ValueError("Profile kernel order mismatch")
        ns = int(event["end_timestamp"]) - int(event["start_timestamp"])
        if ns <= 0 or int(event["start_timestamp"]) <= 0:
            raise ValueError("Invalid dispatch timestamps")
        row["dispatch_us"] = ns / 1000
        for counter in counters:
            values = [float(r["value"]) for r in event["records"]
                      if names.get((info["agent_id"]["handle"], r["counter_id"]["handle"])) == counter]
            if len(values) != 32 or not all(math.isfinite(v) and v >= 0 for v in values):
                raise ValueError(f"{counter} needs 32 finite nonnegative records")
            row[counter] = sum(values)
        if "TCC_BUSY" in row:
            row["busy_per_dispatch_us"] = row["TCC_BUSY"] / row["dispatch_us"]
        if "TCC_HIT" in row and "TCC_MISS" in row:
            total = row["TCC_HIT"] + row["TCC_MISS"]
            if total:
                row["miss_fraction"] = row["TCC_MISS"] / total
    return rows


def measure(binary, profiler, device, tiles, order, counters, folder, timeout):
    folder.mkdir(parents=True)
    argv = [binary, str(device), order, folder / "times.csv", str(tiles)]
    if counters:
        argv = [profiler, "--pmc", ",".join(counters), "--output-format", "json", "--"] + argv
    execute(argv, folder, timeout)
    return parse(folder, order, counters)


def summarize(out, tasks):
    medians = []
    failed = []
    for task in tasks:
        folder = out / task["id"]
        if not (folder / "complete.json").exists():
            failed.append(task["id"])
            continue
        rows = json.loads((folder / "rows.json").read_text())
        for condition in "TSC":
            selected = [r for r in rows if r["condition"] == condition]
            keys = set.intersection(*(set(r) for r in selected)) - {"condition"}
            medians.append(dict(repeat=task["repeat"], mib=task["mib"], mode=task["mode"],
                                condition=condition,
                                **{k: statistics.median(r[k] for r in selected) for k in sorted(keys)}))
    if medians:
        fields = sorted(set.union(*(set(row) for row in medians)))
        with (out / "run_medians.csv").open("w", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=fields)
            writer.writeheader()
            writer.writerows(medians)
    lines = [f"Completed {len(tasks)-len(failed)}/{len(tasks)} tasks.",
             "Independent repeat units are whole processes; dispatches within a process are nested.",
             "Different modes are separate executions. Do not combine their counters per dispatch.",
             "T/S each perform 256 MiB logical reads. 1 MiB gives identical address sequences.",
             "busy_per_dispatch_us is a diagnostic ratio, not utilization or clock-normalized.",
             "miss_fraction is MISS/(HIT+MISS), not a read-only miss rate.",
             "Compute C is a reference without matched runtime or work."]
    for mib, mode in sorted({(r["mib"], r["mode"]) for r in medians}):
        ts = {r["repeat"]: r for r in medians if (r["mib"], r["mode"], r["condition"]) == (mib, mode, "T")}
        ss = {r["repeat"]: r for r in medians if (r["mib"], r["mode"], r["condition"]) == (mib, mode, "S")}
        reps = sorted(ts.keys() & ss.keys())
        keys = set.intersection(*(set(ts[i]) & set(ss[i]) for i in reps)) - {"repeat","mib","mode","condition"}
        lines.append(f"mib={mib} mode={mode} n_processes={len(reps)}")
        for key in sorted(keys):
            t = [ts[i][key] for i in reps]
            s = [ss[i][key] for i in reps]
            delta = [b-a for a,b in zip(t,s)]
            pct = [(b/a-1)*100 for a,b in zip(t,s) if a]
            suffix = f" paired_pct={statistics.median(pct):.5g}" if len(pct)==len(reps) else ""
            lines.append(f"  {key} T={statistics.median(t):.8g} S={statistics.median(s):.8g}"
                         f" delta={statistics.median(delta):.8g} positive={sum(d>0 for d in delta)}/{len(reps)}" + suffix)
    (out / "analysis.txt").write_text("\n".join(lines)+"\n", encoding="utf-8")
    return failed


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--device", default=0, type=int)
    parser.add_argument("--repeats", default=16, type=int)
    parser.add_argument("--rounds", default=30, type=int)
    parser.add_argument("--seed", default=20261214, type=int)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--plan-only", action="store_true")
    parser.add_argument("--timeout", default=180, type=int)
    args = parser.parse_args()
    if args.repeats < 2 or args.rounds < 1 or args.timeout <= 0:
        parser.error("repeats >= 2, rounds >= 1 and timeout > 0 required")
    count = args.repeats * 4 * 3
    print(f"Default groups: {count} tasks, {count*args.rounds*3} measured dispatches. Fallback may add modes.", flush=True)
    if args.plan_only:
        return 0
    out = args.out.resolve()
    archive = Path(str(out)+".tar.gz")
    config = dict(device=args.device,repeats=args.repeats,rounds=args.rounds,seed=args.seed,
                  source_sha256=digest(ROOT/"src/locality_baseline.cpp"), runner_sha256=digest(Path(__file__)))
    if out.exists() and not args.resume:
        parser.error("Output exists. Choose a new path or --resume.")
    if archive.exists() and not args.resume:
        parser.error("Archive exists. Choose a new path.")
    out.mkdir(parents=True, exist_ok=True)
    manifest = out / "config.json"
    if manifest.exists() and json.loads(manifest.read_text()) != config:
        parser.error("Resume configuration/source changed. Use the original checkout or a new output path.")
    save(manifest,config)
    root = Path(os.getenv("ROCM_ROOT","/opt/rocm")) / "bin"
    binary = out / "locality_matrix_probe"
    tasks = []
    status = 1
    try:
        if not (out/"build_complete.json").exists():
            execute([root/"hipcc","-O2","-std=c++17",ROOT/"src/locality_baseline.cpp","-o",binary],out,args.timeout)
            save(out/"build_complete.json",dict(binary_sha256=digest(binary)))
        if digest(binary) != json.loads((out/"build_complete.json").read_text())["binary_sha256"]:
            raise ValueError("Binary changed since build")
        if not (out/"environment.json").exists():
            save(out/"environment.json",dict(uid=os.getuid(),euid=os.geteuid(),groups=os.getgroups(),
                 proc_status=Path("/proc/self/status").read_text(),
                 kfd_rw=os.access("/dev/kfd",os.R_OK|os.W_OK),
                 commit=subprocess.check_output(["git","rev-parse","HEAD"],cwd=ROOT,text=True).strip(),
                 visibility={k:os.environ.get(k) for k in ("HIP_VISIBLE_DEVICES","ROCR_VISIBLE_DEVICES")}))
        if (out/"modes.json").exists():
            modes = json.loads((out/"modes.json").read_text())
        else:
            modes = [dict(name="unprofiled",counters=[])]
            stamp = str(time.time_ns())
            for name, counters in GROUPS:
                try:
                    measure(binary,root/"rocprofv3",args.device,64,"TSC",counters,out/"preflight"/stamp/name,args.timeout)
                    modes.append(dict(name=name,counters=counters))
                except Exception as exc:
                    print(f"Group {name} unavailable; try counters individually. {exc}",flush=True)
                    for counter in counters:
                        if any(m["counters"]==[counter] for m in modes):
                            continue
                        measure(binary,root/"rocprofv3",args.device,64,"TSC",[counter],
                                out/"preflight"/stamp/(name+"_"+counter),args.timeout)
                        modes.append(dict(name=counter,counters=[counter]))
            save(out/"modes.json",modes)
        rng = random.Random(args.seed)
        for repeat in range(1,args.repeats+1):
            block = [(size,mode) for size in (1,4,16,64) for mode in modes]
            rng.shuffle(block)
            for size,mode in block:
                order = "TSC"+"".join("".join(rng.sample("TSC",3)) for _ in range(args.rounds))
                tasks.append(dict(id=f"r{repeat:02d}_{size:02d}m_{mode['name']}",repeat=repeat,
                                  mib=size,mode=mode["name"],counters=mode["counters"],order=order))
        save(out/"plan.json",tasks)
        started = time.monotonic()
        for index,task in enumerate(tasks,1):
            folder = out/task["id"]
            if (folder/"complete.json").exists():
                continue
            folder.mkdir(exist_ok=True)
            attempt = folder/("attempt_"+str(time.time_ns()))
            print(f"[{index}/{len(tasks)}] {task['id']} elapsed={time.monotonic()-started:.0f}s",flush=True)
            try:
                rows = measure(binary,root/"rocprofv3",args.device,task["mib"],task["order"],
                               task["counters"],attempt,args.timeout)[3:]
                save(folder/"rows.json",rows)
                save(folder/"complete.json",dict(measured=len(rows),attempt=attempt.name))
            except Exception as exc:
                save(folder/"failed.json",dict(error=str(exc),attempt=attempt.name))
                print(f"FAILED {task['id']}: {exc}",flush=True)
        failed = summarize(out,tasks)
        save(out/"failed_tasks.json",failed)
        if not failed:
            save(out/"complete.json",dict(tasks=len(tasks),measured=len(tasks)*args.rounds*3,
                                          binary_sha256=digest(binary)))
            status = 0
    except Exception as exc:
        save(out/"error.json",dict(error=str(exc)))
        print(f"ERROR {exc}",flush=True)
    finally:
        temp = Path(str(archive)+".tmp")
        with tarfile.open(temp,"w:gz") as tar:
            tar.add(out,arcname=out.name,filter=lambda m:None if m.name.endswith("/locality_matrix_probe") else m)
        temp.replace(archive)
    print(("Complete" if status==0 else "Partial")+f": {out}",flush=True)
    print(f"Archive: {archive}",flush=True)
    return status


if __name__ == "__main__":
    sys.exit(main())
