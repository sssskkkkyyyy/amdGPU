#!/usr/bin/env python3
"""Run one baseline or a controlled pair. Each role gets separate CSV and log files."""
import argparse
import datetime
import json
import os
from pathlib import Path
import subprocess
import sys
import time

def main():
    p = argparse.ArgumentParser()
    p.add_argument("--binary", default="build/transfer_bench")
    p.add_argument("--device", type=int, default=0)
    p.add_argument("--peer", type=int, help="Add a second process on this HIP device index")
    p.add_argument("--direction", choices=["h2d", "d2h"], default="h2d")
    p.add_argument("--peer-direction", choices=["h2d", "d2h"], default="h2d")
    p.add_argument("--memory", choices=["pinned", "pageable"], default="pinned")
    p.add_argument("--bytes", type=int, default=16 * 1024 * 1024)
    p.add_argument("--seconds", type=float, default=20)
    p.add_argument("--sdma", choices=["default", "0", "1"], default="default")
    p.add_argument("--out", required=True, help="New output directory")
    args = p.parse_args()
    if args.bytes <= 0 or args.bytes > 2**30 or not 0 < args.seconds <= 3600:
        p.error("Invalid bytes or duration")
    binary = Path(args.binary).resolve()
    if not binary.is_file():
        p.error("Build the benchmark first")
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=False)
    env = os.environ.copy()
    if args.sdma == "default":
        env.pop("HSA_ENABLE_SDMA", None)
    else:
        env["HSA_ENABLE_SDMA"] = args.sdma
    # Setup/warmup occurs before this shared wall-clock deadline. Actual timestamps
    # in the CSV must still be checked for overlap on slow-starting machines.
    start_at = time.time() + 10
    roles = [("probe", args.device, args.direction)]
    if args.peer is not None:
        roles.append(("peer", args.peer, args.peer_direction))
    processes, streams, commands = [], [], []
    try:
        for name, device, direction in roles:
            command = [str(binary), "--device", str(device), "--direction", direction,
                       "--memory", args.memory, "--bytes", str(args.bytes),
                       "--seconds", str(args.seconds), "--start-at", str(start_at)]
            commands.append(command)
            stdout = (out / (name + ".csv")).open("w", encoding="utf-8")
            stderr = (out / (name + ".log")).open("w", encoding="utf-8")
            streams.extend([stdout, stderr])
            processes.append(subprocess.Popen(command, stdout=stdout, stderr=stderr, env=env))
        codes = [process.wait(timeout=args.seconds + 120) for process in processes]
        metadata = {"utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                    "arguments": vars(args), "commands": commands, "exit_codes": codes,
                    "start_at": start_at,
                    "visibility": {k: env.get(k) for k in ["HIP_VISIBLE_DEVICES", "ROCR_VISIBLE_DEVICES"]}}
        (out / "run.json").write_text(json.dumps(metadata, indent=2), encoding="utf-8")
        if any(codes):
            for (name, device, direction), code in zip(roles, codes):
                if code:
                    log = out / (name + ".log")
                    print(f"{name}: device={device} direction={direction} exit_code={code}",
                          file=sys.stderr)
                    print(f"Log: {log.resolve()}", file=sys.stderr)
                    print(log.read_text(encoding="utf-8", errors="replace")[-12000:]
                          or "(empty stderr; process may have terminated before reporting an error)",
                          file=sys.stderr)
            raise SystemExit("Benchmark failed; do not summarize this run. See errors above.")
        print(out)
    finally:
        for process in processes:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
        for stream in streams:
            stream.close()

if __name__ == "__main__":
    main()
