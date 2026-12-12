"""Profile only the benchmark's own kernel dispatches on MI210."""
import argparse
import csv
import json
import math
import os
from pathlib import Path
import random
from statistics import median
import subprocess
import tarfile

ROOT = Path(__file__).resolve().parents[1]
PMC = ("TCC_READ", "TCC_REQ", "TCC_BUSY")


def collect(folder, order):
    files = list(folder.rglob("*_results.json"))
    if len(files) != 1:
        raise ValueError(f"Expected one profiler result, found {len(files)}")
    doc = json.loads(files[0].read_text())["rocprofiler-sdk-tool"][0]
    names = {(x["agent_id"]["handle"], x["id"]["handle"]): x["name"]
             for x in doc["counters"] if "agent_id" in x}
    kernels = {x["kernel_id"]: (x.get("demangled_kernel_name") or x["kernel_name"])
               for x in doc["kernel_symbols"]}
    events = []
    for cb in doc["callback_records"]["counter_collection"]:
        info = cb["dispatch_data"]["dispatch_info"]
        name = kernels.get(info["kernel_id"], "")
        if "locality_read" in name or "locality_compute" in name:
            events.append((info["dispatch_id"], name, info["agent_id"]["handle"], cb))
    with (folder / "times.csv").open() as f:
        times = list(csv.DictReader(f))
    if len(events) != len(order) or "".join(t["condition"] for t in times) != order:
        raise ValueError("Incomplete dispatch sequence")
    rows = []
    for (_, name, agent, cb), t in zip(sorted(events, key=lambda e: e[0]), times):
        if ("locality_compute" in name) != (t["condition"] == "C"):
            raise ValueError("Unexpected kernel order")
        ms = float(t["elapsed_ms"])
        if not math.isfinite(ms) or ms <= 0:
            raise ValueError("Invalid elapsed time")
        row = dict(run=folder.name, condition=t["condition"], ms=ms)
        for metric in PMC:
            values = [float(r["value"]) for r in cb["records"]
                      if names.get((agent, r["counter_id"]["handle"])) == metric]
            if len(values) != 32 or not all(math.isfinite(v) and v >= 0 for v in values):
                raise ValueError(f"Invalid {metric} records, count={len(values)}")
            row[metric] = sum(values)
        row["busy_per_ms"] = row["TCC_BUSY"] / ms
        rows.append(row)
    return rows[3:]  # discard the first triplet


def run(args, out):
    tools = Path(os.getenv("ROCM_ROOT", "/opt/rocm")) / "bin"
    binary = out / "locality_baseline"
    env = dict(device=args.device, uid=os.getuid(), euid=os.geteuid(),
               groups=os.getgroups(), kfd_rw=os.access("/dev/kfd", os.R_OK | os.W_OK),
               caps=[s for s in Path("/proc/self/status").read_text().splitlines()
                     if s.startswith("CapEff:")],
               commit=subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT,
                                              text=True).strip())
    (out / "environment.json").write_text(json.dumps(env, indent=2))
    with (out / "build.log").open("w") as log:
        subprocess.run([tools / "hipcc", "-O2", "-std=c++17",
                        ROOT / "src/locality_baseline.cpp", "-o", binary],
                       stdout=log, stderr=subprocess.STDOUT, check=True)
    rng = random.Random(20261213)
    data = []
    for i in range(1, 9):
        folder = out / f"run_{i:02d}"
        folder.mkdir()
        order = "TSC" + "".join("".join(rng.sample("TSC", 3)) for _ in range(10))
        print(f"[{i}/8] {folder.name}", flush=True)
        with (folder / "profile.log").open("w") as log:
            subprocess.run([tools / "rocprofv3", "--pmc", ",".join(PMC),
                            "--output-format", "json", "--", binary, str(args.device),
                            order, folder / "times.csv"], cwd=folder,
                           stdout=log, stderr=subprocess.STDOUT, check=True)
        data.extend(collect(folder, order))
        (folder / "complete.json").write_text('{"measured":30}')
    with (out / "dispatches.csv").open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(data[0]))
        writer.writeheader()
        writer.writerows(data)
    lines = ["T = tile reuse, S = full sweeps, C = compute reference",
             "Median over 8 run medians. S-T is paired within each run.",
             "busy_per_ms uses profiled HIP event time, not a utilization percentage."]
    for metric in ("ms", *PMC, "busy_per_ms"):
        groups = {c: [median(r[metric] for r in data if r["condition"] == c
                             and r["run"] == run_id)
                      for run_id in sorted({r["run"] for r in data})] for c in "TSC"}
        diff = [s - t for s, t in zip(groups["S"], groups["T"])]
        lines.append(metric + " " + " ".join(f"{c}={median(v):.6g}" for c,v in groups.items())
                     + f" S-T={median(diff):.6g} paired_deltas={diff}")
    (out / "analysis.txt").write_text("\n".join(lines) + "\n")
    (out / "complete.json").write_text('{"runs":8,"measured":240}')


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--device", type=int, default=0)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    out = args.out.resolve()
    archive = Path(str(out) + ".tar.gz")
    if archive.exists():
        parser.error("Archive already exists. Use a new output path.")
    out.mkdir(parents=True, exist_ok=False)
    try:
        run(args, out)
    except Exception as exc:
        (out / "failed.txt").write_text(str(exc))
        print("Partial", out, flush=True)
        raise
    finally:
        with tarfile.open(archive, "x:gz") as tar:
            tar.add(out, arcname=out.name, filter=lambda item:
                    None if item.name.endswith("/locality_baseline") else item)
    print("Complete", archive)
