#!/usr/bin/env python3
"""Sequential, resumable transfer characterization campaign. Run from repo root."""
import argparse
import csv
import hashlib
import itertools
import json
import math
from pathlib import Path
import random
import subprocess
import sys
import tarfile
import time


def atomic_json(path, value):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, indent=2), encoding="utf-8")
    temporary.replace(path)


def bounds(path):
    first = last = None
    with path.open(newline="", encoding="utf-8") as stream:
        for row in csv.DictReader(stream):
            timestamp = float(row["unix_start"])
            if first is None:
                first = timestamp
            last = timestamp
    if first is None:
        raise RuntimeError(f"Empty samples: {path}")
    return first, last


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--out", required=True)
    p.add_argument("--binary", default="build/transfer_bench")
    p.add_argument("--device", type=int, default=0)
    p.add_argument("--same-group", type=int, default=1)
    p.add_argument("--cross-group", type=int, default=2)
    p.add_argument("--seconds", type=float, default=60)
    p.add_argument("--repeats", type=int, default=2)
    p.add_argument("--resume", action="store_true")
    p.add_argument("--plan-only", action="store_true")
    args = p.parse_args()
    if not math.isfinite(args.seconds) or not 5 <= args.seconds <= 3600:
        p.error("seconds must be finite and 5..3600")
    if not 1 <= args.repeats <= 20:
        p.error("repeats must be 1..20")
    if len({args.device, args.same_group, args.cross_group}) != 3:
        p.error("device, same-group, and cross-group must be distinct")
    cases = [("baseline", None, False), ("same_gpu", args.device, False),
             ("same_group", args.same_group, False),
             ("cross_group", args.cross_group, False),
             ("same_group_opposite", args.same_group, True)]
    plan = []
    for repeat, sdma, direction, size in itertools.product(
            range(1, args.repeats + 1), ["1", "0"], ["h2d", "d2h"],
            [4 * 1024**2, 64 * 1024**2]):
        block = []
        for case, peer, opposite in cases:
            block.append({"repeat": repeat, "sdma": sdma, "direction": direction,
                          "bytes": size, "case": case, "peer": peer,
                          "peer_direction": ("d2h" if direction == "h2d" else "h2d")
                          if opposite else direction})
        random.Random(f"{repeat}-{sdma}-{direction}-{size}").shuffle(block)
        plan.extend(block)
    for index, item in enumerate(plan):
        item["id"] = f"{index:03d}_{item['case']}_r{item['repeat']}"
    print(f"{len(plan)} runs; approximately {len(plan) * (args.seconds + 10) / 60:.0f} minutes "
          "plus setup, cooldown and archiving", flush=True)
    if args.plan_only:
        print(json.dumps(plan, indent=2))
        return
    root = Path(__file__).resolve().parent.parent
    if Path.cwd().resolve() != root:
        p.error("Run from the repository root")
    binary = Path(args.binary).resolve()
    if not binary.is_file():
        p.error("Build transfer_bench first")
    fingerprint = hashlib.sha256(binary.read_bytes()).hexdigest()
    scripts_hash = hashlib.sha256()
    for name in ["run_campaign.py", "run.py", "summarize.py"]:
        scripts_hash.update((root / "scripts" / name).read_bytes())
    config = {"device": args.device, "seconds": args.seconds, "plan": plan,
              "binary_sha256": fingerprint, "scripts_sha256": scripts_hash.hexdigest()}
    out = Path(args.out).resolve()
    if args.resume:
        if json.loads((out / "plan.json").read_text()) != config:
            p.error("Resume configuration or executable/scripts changed; use a new directory")
    else:
        out.mkdir(parents=True, exist_ok=False)
        atomic_json(out / "plan.json", config)
    # Keep a fresh environment snapshot for each invocation, including resumed runs.
    snapshot = out / f"environment_{time.time_ns()}.json"
    subprocess.run([sys.executable, "scripts/collect_env.py", "--out", str(snapshot)], check=True)
    listing = subprocess.run([str(binary), "--list"], capture_output=True, text=True, check=True)
    (out / "devices.txt").write_text(listing.stdout + listing.stderr, encoding="utf-8")
    summary = []
    for index, item in enumerate(plan):
        trial = out / item["id"]
        marker = trial / "complete.json"
        if marker.exists():
            summary.append(json.loads(marker.read_text()))
            print(f"[{index + 1}/{len(plan)}] resume skip {item['id']}", flush=True)
            continue
        # Preserve interrupted/failed raw data; retry into a new attempt directory.
        trial.mkdir(exist_ok=True)
        attempt = len(list(trial.glob("attempt_*"))) + 1
        run_dir = trial / f"attempt_{attempt:03d}"
        command = [sys.executable, "scripts/run.py", "--binary", str(binary),
                   "--device", str(args.device), "--seconds", str(args.seconds),
                   "--bytes", str(item["bytes"]), "--direction", item["direction"],
                   "--sdma", item["sdma"], "--out", str(run_dir)]
        if item["peer"] is not None:
            command += ["--peer", str(item["peer"]), "--peer-direction", item["peer_direction"]]
        print(f"[{index + 1}/{len(plan)}] {item}", flush=True)
        with (trial / f"attempt_{attempt:03d}.log").open("w", encoding="utf-8") as log:
            subprocess.run(command, stdout=log, stderr=subprocess.STDOUT, check=True)
        roles = ["probe"] if item["peer"] is None else ["probe", "peer"]
        intervals = [bounds(run_dir / f"{role}.csv") for role in roles]
        start = max(interval[0] for interval in intervals) + 1
        end = min(interval[1] for interval in intervals) - 1
        if end - start < args.seconds * .5:
            raise RuntimeError(f"Insufficient common measurement interval in {run_dir}")
        record = dict(item, start=start, end=end, run_directory=str(run_dir.relative_to(out)))
        for role in roles:
            report = subprocess.run([sys.executable, "scripts/summarize.py",
                                     str(run_dir / f"{role}.csv"), "--start", str(start),
                                     "--end", str(end)], capture_output=True, text=True, check=True)
            # Keep the peer device ID from the experiment plan.
            record["peer_summary" if role == "peer" else role] = report.stdout.strip()
        atomic_json(marker, record)
        summary.append(record)
        atomic_json(out / "summary.json", summary)
        print(record["probe"], flush=True)
        time.sleep(2)
    atomic_json(out / "summary.json", summary)
    report_lines = [json.dumps(item, ensure_ascii=False) for item in summary]
    (out / "summary.txt").write_text("\n".join(report_lines) + "\n", encoding="utf-8")
    archive = out.with_name(out.name + ".tar.gz")
    temporary_archive = archive.with_name(archive.name + ".partial")
    print(f"Archiving raw data to {archive}", flush=True)
    with tarfile.open(temporary_archive, "w:gz") as package:
        package.add(out, arcname=out.name)
    temporary_archive.replace(archive)
    print(f"Complete: {out / 'summary.txt'}; archive: {archive}", flush=True)


if __name__ == "__main__":
    main()
