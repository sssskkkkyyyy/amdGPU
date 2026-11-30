#!/usr/bin/env python3
"""Read a campaign tar.gz without extracting it. Requires NumPy.

Outputs descriptive diagnostics, not significance tests: consecutive copies and
one-second buckets are not independent experiment repetitions.
"""
import argparse
import json
from pathlib import Path, PurePosixPath
import tarfile

import numpy as np


def describe(data, start, end):
    index, timestamp, device, size, latency = data.T
    if (not np.isfinite(data).all() or np.any(np.diff(index) != 1)
            or np.any(np.diff(timestamp) < 0) or np.any(latency <= 0)):
        raise ValueError("Invalid sample sequence or values")
    selected = (timestamp >= start) & (timestamp <= end)
    t, y = timestamp[selected], latency[selected]
    if not len(y):
        raise ValueError("No samples in common interval")
    buckets = []
    for second in range(int(end - start)):
        values = y[(t >= start + second) & (t < start + second + 1)]
        if not len(values):
            raise ValueError("Empty one-second interval")
        buckets.append(dict(second=second, samples=len(values),
                            median_us=float(np.median(values)),
                            p99_us=float(np.percentile(values, 99))))
    medians = np.array([b["median_us"] for b in buckets])
    first = float(np.median(y[t < start + 10]))
    last = float(np.median(y[t >= end - 10]))
    return dict(samples=len(y), median_us=float(np.median(y)),
                p95_us=float(np.percentile(y, 95)),
                p99_us=float(np.percentile(y, 99)), max_us=float(y.max()),
                over_twice_median_fraction=float(np.mean(y > 2 * np.median(y))),
                effective_GB_s=float(size[selected].sum() / y.sum() / 1000),
                # Includes logging and loop overhead, unlike effective_GB_s.
                wall_payload_GB_s=float(size[selected].sum() / (end - start) / 1e9),
                first_10s_median_us=first, last_10s_median_us=last,
                drift_percent=(last / first - 1) * 100,
                second_median_min_us=float(medians.min()),
                second_median_max_us=float(medians.max()),
                second_median_p05_us=float(np.percentile(medians, 5)),
                second_median_p95_us=float(np.percentile(medians, 95)),
                buckets=buckets)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--figure", type=Path, help="Optional 64 MiB H2D per-second plot; requires matplotlib")
    args = parser.parse_args()
    pending, runs, logs, records = {}, {}, {}, []
    metadata = {}
    with tarfile.open(args.archive, "r|gz") as archive:
        for member in archive:
            if not member.isfile():
                continue
            path = PurePosixPath(member.name)
            trial = path.parts[1] if len(path.parts) > 2 else None
            name = path.name
            stream = archive.extractfile(member)
            if name in ("probe.csv", "peer.csv"):
                data = np.loadtxt(stream, delimiter=",", skiprows=1,
                                  usecols=(0, 1, 2, 5, 6), ndmin=2)
                pending.setdefault(trial, {})[path.stem] = data
            elif name == "run.json":
                runs[trial] = json.load(stream)
            elif name in ("probe.log", "peer.log"):
                logs.setdefault(trial, {})[path.stem] = stream.read().decode("utf-8")
            elif name == "complete.json":
                record = json.load(stream)
                run = runs.pop(trial)
                if any(run["exit_codes"]):
                    raise ValueError(f"Failed run: {trial}")
                record["peer"] = run["arguments"]["peer"]
                record.pop("peer_summary", None)
                record.pop("probe", None)
                record["metrics"] = {}
                for role, data in pending.pop(trial).items():
                    expected = run["arguments"]["device" if role == "probe" else "peer"]
                    if not np.all(data[:, 2] == expected):
                        raise ValueError(f"Device mismatch: {trial}/{role}")
                    if not np.all(data[:, 3] == record["bytes"]):
                        raise ValueError(f"Size mismatch: {trial}/{role}")
                    record["metrics"][role] = describe(data, record["start"], record["end"])
                record["logs"] = logs.pop(trial, {})
                if any("ERROR:" in log for log in record["logs"].values()):
                    raise ValueError(f"Error in role log: {trial}")
                records.append(record)
                print(f"Analyzed {trial}", flush=True)
            elif name in ("plan.json", "summary.json") or name.startswith("environment"):
                metadata[name] = json.load(stream)
            elif name == "devices.txt":
                metadata[name] = stream.read().decode("utf-8")
    if pending or runs:
        raise ValueError("Incomplete attempts remain; inspect archive before analysis")
    plan = metadata["plan.json"]["plan"]
    if {r["id"] for r in records} != {r["id"] for r in plan}:
        raise ValueError("Completed records do not match plan")
    baselines = {(r["repeat"], r["sdma"], r["direction"], r["bytes"]): r
                 for r in records if r["case"] == "baseline"}
    for record in records:
        base = baselines[tuple(record[k] for k in ("repeat", "sdma", "direction", "bytes"))]
        record["baseline_id"] = base["id"]
        record["median_change_percent"] = 100 * (
            record["metrics"]["probe"]["median_us"] / base["metrics"]["probe"]["median_us"] - 1)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(dict(source=str(args.archive.resolve()),
                                       records=records, metadata=metadata), indent=2), encoding="utf-8")
    print(f"Saved {len(records)} runs to {args.out}")
    if args.figure:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        fig, axes = plt.subplots(2, 2, figsize=(11, 6.5), constrained_layout=True)
        for row, sdma in enumerate(("1", "0")):
            for col, repeat in enumerate((1, 2)):
                ax = axes[row, col]
                for case, color in (("baseline", "#333333"), ("same_group", "#c44e52"),
                                    ("cross_group", "#0072b2")):
                    matches = [r for r in records if r["sdma"] == sdma and r["repeat"] == repeat
                               and r["direction"] == "h2d" and r["bytes"] == 64 * 1024**2
                               and r["case"] == case]
                    if len(matches) != 1:
                        raise ValueError("Plot requires exactly one run per condition")
                    buckets = matches[0]["metrics"]["probe"]["buckets"]
                    ax.plot([b["second"] + .5 for b in buckets],
                            [b["median_us"] for b in buckets], color=color, label=case)
                ax.set(title=f"HSA_ENABLE_SDMA={sdma}, repeat {repeat}",
                       xlabel="Seconds within each separate run", ylabel="1-second median (us)")
                ax.ticklabel_format(axis="y", style="plain", useOffset=False)
                ax.grid(alpha=.2)
                ax.legend(fontsize=8)
        fig.suptitle("64 MiB H2D: different runs aligned by elapsed time\n"
                     "Descriptive comparison; no synchronized on/off intervention")
        args.figure.parent.mkdir(parents=True, exist_ok=True)
        fig.savefig(args.figure, dpi=180)
        plt.close(fig)


if __name__ == "__main__":
    main()
