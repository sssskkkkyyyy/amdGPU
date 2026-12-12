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
    with (folder / "times.csv").open() as f:
        times = list(csv.DictReader(f))
    return collect_records(doc, times, folder.name, order)


def collect_records(doc, times, run_name, order):
    """Join ordered application labels to dispatch records, including warmups."""
    if len(order) != 33 or order[:3] != "TSC" or any(order.count(c) != 11 for c in "TSC"):
        raise ValueError("Expected one warmup triplet and ten measured T/S/C triplets")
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
    if len(events) != len(order) or "".join(t["condition"] for t in times) != order:
        raise ValueError("Incomplete dispatch sequence")
    rows = []
    for (_, name, agent, cb), t in zip(sorted(events, key=lambda e: e[0]), times):
        if ("locality_compute" in name) != (t["condition"] == "C"):
            raise ValueError("Unexpected kernel order")
        ms = float(t["elapsed_ms"])
        if not math.isfinite(ms) or ms <= 0:
            raise ValueError("Invalid elapsed time")
        dispatch = cb["dispatch_data"]
        start = int(dispatch["start_timestamp"])
        end = int(dispatch["end_timestamp"])
        if start <= 0 or end <= start:
            raise ValueError("Invalid dispatch timestamp interval")
        dispatch_us = (end - start) / 1000.0
        row = dict(run=run_name, condition=t["condition"], ms=ms,
                   dispatch_id=dispatch["dispatch_info"]["dispatch_id"],
                   dispatch_start_ns=start, dispatch_end_ns=end,
                   dispatch_us=dispatch_us, event_extra_us=ms * 1000 - dispatch_us)
        for metric in PMC:
            values = [float(r["value"]) for r in cb["records"]
                      if names.get((agent, r["counter_id"]["handle"])) == metric]
            if len(values) != 32 or not all(math.isfinite(v) and v >= 0 for v in values):
                raise ValueError(f"Invalid {metric} records, count={len(values)}")
            row[metric] = sum(values)
        row["busy_per_ms"] = row["TCC_BUSY"] / ms
        row["busy_per_dispatch_us"] = row["TCC_BUSY"] / dispatch_us
        row["busy_per_read"] = (row["TCC_BUSY"] / row["TCC_READ"]
                                if row["TCC_READ"] > 0 else None)
        rows.append(row)
    return rows[3:]  # discard the first triplet


def summarize(data, out):
    """Use whole-run medians as the repeat units. Keep both timing definitions."""
    metrics = ("ms", "dispatch_us", "event_extra_us", *PMC, "busy_per_ms",
               "busy_per_dispatch_us", "busy_per_read")
    run_ids = sorted({r["run"] for r in data})
    medians = []
    for run_id in run_ids:
        for c in "TSC":
            rows = [r for r in data if r["run"] == run_id and r["condition"] == c]
            if len(rows) != 10:
                raise ValueError(f"Expected ten measured dispatches for {run_id}/{c}")
            medians.append(dict(run=run_id, condition=c,
                                **{m: median(r[m] for r in rows) for m in metrics
                                   if all(r[m] is not None for r in rows)}))
    for filename, rows in (("dispatches.csv", data), ("run_medians.csv", medians)):
        with (out / filename).open("w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
    lines = [
        "T = immediate per-thread reuse; S = per-thread full sweeps; C = compute",
        f"Completed {len(run_ids)} runs; {len(data)} measured dispatches.",
        "Statistics use whole-run medians; ten dispatches within each run are nested.",
        "ms and busy_per_ms retain the original HIP-event definitions.",
        "dispatch_us uses profiler end_timestamp minus start_timestamp in nanoseconds.",
        "busy_per_dispatch_us is summed busy cycles per dispatch microsecond.",
        "Neither normalized value is a utilization percentage or frequency correction.",
        "busy_per_read is aggregate busy cycles divided by requests, not request latency.",
        "event_extra_us is the timing interval difference; its source is unverified.",
    ]
    for metric in metrics:
        groups = {c: [r.get(metric) for r in medians if r["condition"] == c] for c in "TSC"}
        if any(v is None for values in groups.values() for v in values):
            continue
        diff = [s - t for s, t in zip(groups["S"], groups["T"])]
        pct = [(s / t - 1) * 100 for s, t in zip(groups["S"], groups["T"]) if t]
        line = metric + " " + " ".join(f"{c}={median(v):.9g}" for c,v in groups.items())
        line += f" paired_delta={median(diff):.9g} positive_runs={sum(v > 0 for v in diff)}/{len(diff)}"
        if len(pct) == len(diff):
            line += f" paired_pct={median(pct):.6f} range_pct=[{min(pct):.6f},{max(pct):.6f}]"
        lines.append(line)
    (out / "analysis.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")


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
    summarize(data, out)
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
