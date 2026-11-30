#!/usr/bin/env python3
"""Summarize a CSV, optionally restricting to a common UNIX timestamp interval."""
import argparse
import csv
from pathlib import Path
import statistics

def main():
    p = argparse.ArgumentParser()
    p.add_argument("csv_file")
    p.add_argument("--start", type=float, default=float("-inf"))
    p.add_argument("--end", type=float, default=float("inf"))
    args = p.parse_args()
    with open(args.csv_file, newline="", encoding="utf-8") as source:
        rows = [row for row in csv.DictReader(source)
                if args.start <= float(row["unix_start"]) <= args.end]
    if not rows:
        log = Path(args.csv_file).with_suffix(".log")
        if Path(args.csv_file).stat().st_size == 0:
            p.error(f"CSV is empty; benchmark produced no samples. Inspect {log} and run.json")
        p.error("No samples in selected interval; check timestamps and benchmark role log")
    values = sorted(float(row["elapsed_us"]) for row in rows)
    def percentile(q):
        position = (len(values) - 1) * q
        lower = int(position)
        upper = min(lower + 1, len(values) - 1)
        return values[lower] + (values[upper] - values[lower]) * (position - lower)
    total_bytes = sum(int(row["bytes"]) for row in rows)
    print(f"samples={len(values)} median_us={statistics.median(values):.3f} "
          f"p95_us={percentile(.95):.3f} p99_us={percentile(.99):.3f} "
          f"effective_GB_s={total_bytes / sum(values) / 1000:.3f}")
    if all(row.get("process_cpu_us") for row in rows):
        cpu_times = [float(row["process_cpu_us"]) for row in rows]
        ratios = [cpu / float(row["elapsed_us"]) for cpu, row in zip(cpu_times, rows)]
        print(f"median_process_cpu_us={statistics.median(cpu_times):.3f} "
              f"median_cpu_wall_ratio={statistics.median(ratios):.4f} "
              f"fraction_cpu_wall_below_0.9={sum(r < .9 for r in ratios) / len(ratios):.4f}")

if __name__ == "__main__":
    main()
