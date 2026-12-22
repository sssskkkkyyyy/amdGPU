#!/usr/bin/env python3
"""Check TCC_BUSY accumulation within a session and across fresh sessions."""

from __future__ import annotations

import argparse
import csv
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tarfile
import time

ROOT = Path(__file__).resolve().parents[1]
COUNTER = "TCC_BUSY"
RUNS = 3
SLOT_SECONDS = 0.5
SLOT_LABELS = ("idle", "active", "idle", "active", "idle", "active")
WORKING_SET_BYTES = 64 * 1024 * 1024


def write_json(path: Path, value: object) -> None:
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n",
                    encoding="utf-8")


def archive(out_dir: Path) -> Path:
    archive_path = out_dir.with_suffix(".tar.gz")
    with tarfile.open(archive_path, "w:gz") as stream:
        stream.add(out_dir, arcname=out_dir.name)
    return archive_path


def build(out_dir: Path, hipcc: Path) -> Path:
    binary = out_dir / "tcc_device_counter_probe"
    command = [str(hipcc), "-O2", "-std=c++17",
               str(ROOT / "src" / "tcc_device_counter_probe.cpp"),
               "-lrocprofiler-sdk", "-lhsa-runtime64", "-o", str(binary)]
    with (out_dir / "build.log").open("w", encoding="utf-8") as log:
        log.write("$ " + " ".join(command) + "\n")
        log.flush()
        result = subprocess.run(command, cwd=ROOT, stdout=log,
                                stderr=subprocess.STDOUT, text=True)
    if result.returncode:
        raise RuntimeError(f"hipcc exited {result.returncode}; inspect {out_dir / 'build.log'}")
    return binary


def wait_ready(path: Path, process: subprocess.Popen, log_path: Path) -> None:
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        if path.is_file():
            return
        if process.poll() is not None:
            raise RuntimeError(
                f"sampler exited {process.returncode} before ready; inspect {log_path}")
        time.sleep(0.05)
    raise RuntimeError(f"timed out waiting for sampler; inspect {log_path}")


def write_schedule(path: Path) -> None:
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(("slot", "label", "seconds"))
        for slot, label in enumerate(SLOT_LABELS):
            writer.writerow((slot, label, f"{SLOT_SECONDS:.3f}"))


def summarize_samples(path: Path, run_id: str) -> tuple[list[dict], dict]:
    by_sample: dict[int, dict] = {}
    with path.open(newline="", encoding="utf-8") as stream:
        for row in csv.DictReader(stream):
            if row["counter"] != COUNTER:
                continue
            sample = int(row["sample"])
            current = by_sample.setdefault(sample, {
                "run_id": run_id, "sample": sample,
                "epoch_ns": int(row["epoch_ns"]), "records": 0, "value": 0,
            })
            current["records"] += 1
            # rocprofiler may format large counter values with scientific
            # notation (for example, 2.103e+06), so parse as float.
            current["value"] += float(row["value"])
    samples = [by_sample[index] for index in sorted(by_sample)]
    if len(samples) < 3:
        raise RuntimeError(f"{run_id}: expected at least 3 TCC_BUSY samples, got {len(samples)}")
    record_counts = sorted({sample["records"] for sample in samples})
    if record_counts != [32]:
        raise RuntimeError(
            f"{run_id}: expected 32 TCC_BUSY records per sample, saw {record_counts}")
    values = [sample["value"] for sample in samples]
    summary = {
        "run_id": run_id,
        "samples": len(samples),
        "records_per_sample": record_counts,
        "first_sample_sum": values[0],
        "last_sample_sum": values[-1],
        "within_session_non_decreasing": all(a <= b for a, b in zip(values, values[1:])),
        "within_session_decreases": sum(a > b for a, b in zip(values, values[1:])),
        "git_commit": subprocess.run(
            ["git", "-C", str(ROOT), "rev-parse", "HEAD"],
            capture_output=True, text=True).stdout.strip() or None,
    }
    return samples, summary


def run_session(binary: Path, out_dir: Path, device: int,
                period_ms: int, run_index: int) -> tuple[list[dict], dict]:
    run_id = f"session_{run_index:02d}"
    run_dir = out_dir / run_id
    run_dir.mkdir()
    schedule = run_dir / "schedule.csv"
    write_schedule(schedule)
    ready = run_dir / "sampler.ready"
    start = run_dir / "start_at.txt"
    samples_path = run_dir / "samples.csv"
    work_log = run_dir / "work.csv"
    log_path = run_dir / "sampler.log"
    command = [str(binary), "--device", str(device), "--seconds", "3.2",
               "--period-ms", str(period_ms), "--counters", COUNTER,
               "--out", str(samples_path), "--ready-file", str(ready),
               "--start-file", str(start), "--local-mode", "read_t",
               "--schedule", str(schedule), "--work-log", str(work_log),
               "--working-set-bytes", str(WORKING_SET_BYTES)]
    env = os.environ.copy()
    env["TCC_COUNTERS"] = COUNTER
    with log_path.open("w", encoding="utf-8") as log:
        log.write("$ " + " ".join(command) + "\n")
        log.flush()
        process = subprocess.Popen(command, cwd=run_dir, stdout=log,
                                   stderr=subprocess.STDOUT, env=env)
        try:
            wait_ready(ready, process, log_path)
            start_epoch = time.time() + 1.0
            start.write_text(f"{start_epoch:.9f}\n", encoding="utf-8")
            code = process.wait(timeout=120)
            if code:
                raise RuntimeError(f"{run_id}: sampler exited {code}; inspect {log_path}")
        except Exception:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            raise
    samples, summary = summarize_samples(samples_path, run_id)
    summary["start_epoch"] = start_epoch
    return samples, summary


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Check whether TCC_BUSY samples accumulate within and across sessions")
    parser.add_argument("--device", type=int, default=0)
    parser.add_argument("--period-ms", type=int, default=50)
    parser.add_argument("--out", default="results/tcc_counter_reset_check_01")
    parser.add_argument("--build-only", action="store_true")
    args = parser.parse_args()
    if args.device < 0 or args.period_ms < 10:
        parser.error("--device must be nonnegative and --period-ms >= 10")
    out_dir = Path(args.out).resolve()
    if out_dir == ROOT or ROOT not in out_dir.parents:
        parser.error("--out must be a child directory of the repository")
    if out_dir.exists():
        parser.error(f"output already exists; choose a new directory: {out_dir}")
    out_dir.mkdir(parents=True)
    write_json(out_dir / "plan.json", {
        "experiment": "TCC counter reset check",
        "counter": COUNTER,
        "device": args.device,
        "independent_fresh_sessions": RUNS,
        "period_ms": args.period_ms,
        "schedule_labels": list(SLOT_LABELS),
        "slot_seconds": SLOT_SECONDS,
        "active_workload": "same-process 64 MiB repeated read kernel",
        "readout": "sum of all returned TCC_BUSY records; record coordinates are not interpreted",
        "interpretation": {
            "within_session": "nondecreasing raw snapshots indicate sampling does not clear the counter",
            "between_sessions": "compare each new first snapshot with the preceding session's last snapshot; a large drop suggests a fresh-session reset/rebase",
        },
        "utc_epoch": time.time(),
        "hostname": socket.gethostname(),
    })
    try:
        hipcc = Path(os.environ.get("HIPCC", "/opt/rocm/bin/hipcc"))
        binary = build(out_dir, hipcc)
        if args.build_only:
            print(f"BUILD_COMPLETE: {out_dir / 'build.log'}")
            return 0
        summaries = []
        all_samples = []
        for run_index in range(1, RUNS + 1):
            samples, summary = run_session(binary, out_dir, args.device,
                                           args.period_ms, run_index)
            summaries.append(summary)
            all_samples.extend(samples)
            print(f"[{run_index}/{RUNS}] {summary['run_id']}: "
                  f"first={summary['first_sample_sum']} "
                  f"last={summary['last_sample_sum']} "
                  f"nondecreasing={summary['within_session_non_decreasing']}",
                  flush=True)
        for index in range(1, len(summaries)):
            previous = summaries[index - 1]
            current = summaries[index]
            current["previous_session_last"] = previous["last_sample_sum"]
            current["first_to_previous_last_ratio"] = (
                current["first_sample_sum"] / previous["last_sample_sum"]
                if previous["last_sample_sum"] else None)
        with (out_dir / "session_summary.csv").open("w", newline="", encoding="utf-8") as stream:
            fields = list(dict.fromkeys(key for row in summaries for key in row))
            writer = csv.DictWriter(stream, fieldnames=fields)
            writer.writeheader()
            writer.writerows(summaries)
        with (out_dir / "all_samples.csv").open("w", newline="", encoding="utf-8") as stream:
            writer = csv.DictWriter(stream, fieldnames=list(all_samples[0]))
            writer.writeheader()
            writer.writerows(all_samples)
        write_json(out_dir / "complete.json", {
            "status": "complete", "sessions": len(summaries),
            "git_commit": summaries[0]["git_commit"],
        })
        print(f"Complete: {out_dir}", flush=True)
    except Exception as exc:
        write_json(out_dir / "failed.json", {"status": "partial", "error": str(exc)})
        archive_path = archive(out_dir)
        print(f"FAILED: {exc}\nPartial archive: {archive_path}", file=sys.stderr)
        return 1
    archive_path = archive(out_dir)
    print(f"Archive: {archive_path}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
