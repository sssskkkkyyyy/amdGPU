#!/usr/bin/env python3
"""Measure copies between this process's own buffers without accessing a GPU."""
import argparse
import csv
import ctypes
import datetime
import json
import math
import os
from pathlib import Path
import platform
import subprocess
import time


def memory_placement(addresses, size):
    """Record Linux VMAs overlapping buffers; a VMA can include other allocations."""
    try:
        numa = {line.split()[0]: line for line in
                Path("/proc/self/numa_maps").read_text().splitlines()}
        result = []
        for line in Path("/proc/self/maps").read_text().splitlines():
            bounds = line.split()[0].split("-")
            lower, upper = [int(value, 16) for value in bounds]
            buffers = [name for name, address in addresses.items()
                       if lower < address + size and address < upper]
            if buffers:
                result.append({"buffers": buffers, "mapping": line,
                               "numa": numa.get(bounds[0], "unavailable")})
        return result
    except OSError as error:
        return {"error": str(error)}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True, help="New results directory")
    parser.add_argument("--seconds", type=float, default=20)
    parser.add_argument("--bytes", type=int, default=64 * 1024 * 1024,
                        help="Bytes per buffer; two buffers are allocated")
    parser.add_argument("--period-ms", type=float, default=20,
                        help="Minimum spacing between sample starts; 0 runs continuously")
    parser.add_argument("--cpu", type=int, help="Bind to an allowed Linux CPU before allocation")
    parser.add_argument("--label", default="uncontrolled-baseline",
                        help="Experiment condition assigned by the operator")
    args = parser.parse_args()
    if not math.isfinite(args.seconds) or not 0 < args.seconds <= 3600:
        parser.error("seconds must be finite and in (0, 3600]")
    if not 1 <= args.bytes <= 512 * 1024 * 1024:
        parser.error("bytes must be 1..512MiB per buffer")
    if not math.isfinite(args.period_ms) or not 0 <= args.period_ms <= 60000:
        parser.error("period-ms must be finite and in [0, 60000]")
    if args.cpu is not None:
        if not hasattr(os, "sched_setaffinity"):
            parser.error("CPU binding requires Linux sched_setaffinity")
        if args.cpu not in os.sched_getaffinity(0):
            parser.error("Requested CPU is outside this process's allowed CPU set")
        os.sched_setaffinity(0, {args.cpu})
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=False)
    metadata = {"arguments": vars(args), "platform": platform.platform(),
                "utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                "affinity": sorted(os.sched_getaffinity(0))
                if hasattr(os, "sched_getaffinity") else None,
                "measurement": "host wall time of ctypes.memmove between own reused buffers",
                "bandwidth_definition": "payload bytes / copy wall time; not physical DRAM traffic",
                "status": "initializing"}
    if args.cpu is not None:
        cache = Path(f"/sys/devices/system/cpu/cpu{args.cpu}/cache")
        metadata["cpu_cache"] = []
        for index in sorted(cache.glob("index*")):
            entry = {}
            for field in ["level", "type", "size", "shared_cpu_list"]:
                try:
                    entry[field] = (index / field).read_text().strip()
                except OSError as error:
                    entry[field] = {"error": str(error)}
            metadata["cpu_cache"].append(entry)
    for key, command in [("git_commit", ["git", "rev-parse", "HEAD"]),
                         ("git_status", ["git", "status", "--porcelain"])]:
        try:
            run = subprocess.run(command, capture_output=True, text=True, timeout=5)
            metadata[key] = {"code": run.returncode, "stdout": run.stdout, "stderr": run.stderr}
        except (OSError, subprocess.TimeoutExpired) as error:
            metadata[key] = {"error": str(error)}
    try:
        source = ctypes.create_string_buffer(args.bytes)
        target = ctypes.create_string_buffer(args.bytes)
        ctypes.memset(source, 0x5a, args.bytes)
        ctypes.memset(target, 0, args.bytes)
        src, dst = ctypes.addressof(source), ctypes.addressof(target)
        copy = ctypes.memmove
        for _ in range(5):
            copy(dst, src, args.bytes)
        metadata["placement_before"] = memory_placement({"source": src, "target": dst}, args.bytes)
        begin = time.perf_counter()
        deadline = begin + args.seconds
        samples = 0
        with (out / "probe.csv").open("w", newline="", encoding="utf-8") as stream:
            writer = csv.writer(stream)
            writer.writerow(["sample", "unix_start", "device", "direction", "memory",
                             "bytes", "elapsed_us", "gb_s", "process_cpu_us"])
            while time.perf_counter() < deadline:
                unix_start = time.time()
                cpu_start = time.process_time_ns()
                start = time.perf_counter_ns()
                copy(dst, src, args.bytes)
                elapsed = time.perf_counter_ns() - start
                cpu_elapsed = time.process_time_ns() - cpu_start
                us = elapsed / 1000
                writer.writerow([samples, f"{unix_start:.6f}", -1, "cpu_copy", "host",
                                 args.bytes, f"{us:.6f}", f"{args.bytes / us / 1000:.6f}",
                                 f"{cpu_elapsed / 1000:.6f}"])
                samples += 1
                # A late sample does not trigger a burst of catch-up requests.
                remaining = min(start / 1e9 + args.period_ms / 1000, deadline) - time.perf_counter()
                if remaining > 0:
                    time.sleep(remaining)
        metadata["placement_after"] = memory_placement({"source": src, "target": dst}, args.bytes)
        if target.raw != source.raw:
            raise RuntimeError("Copy validation failed")
        metadata.update(status="complete", samples=samples, data_validated=True)
    except BaseException as error:
        metadata.update(status="failed", error=str(error))
        raise
    finally:
        (out / "run.json").write_text(json.dumps(metadata, indent=2), encoding="utf-8")
    print(out)


if __name__ == "__main__":
    main()
