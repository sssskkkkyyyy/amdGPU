#!/usr/bin/env python3
"""Collect non-secret platform metadata. Missing optional commands are recorded."""
import argparse
import datetime
import json
import os
from pathlib import Path
import platform
import subprocess

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default="results/environment.json")
    args = parser.parse_args()
    commands = [
        ["uname", "-a"], ["lscpu"], ["lspci", "-Dnn"], ["lspci", "-tv"],
        ["numactl", "--hardware"], ["hipcc", "--version"], ["rocminfo"],
        ["amd-smi", "topology"], ["rocm-smi", "--showtopo"],
        ["git", "rev-parse", "HEAD"], ["git", "status", "--porcelain"],
    ]
    result = {"utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
              "platform": platform.platform(),
              "environment": {key: os.environ.get(key) for key in [
                  "HSA_ENABLE_SDMA", "HSA_ENABLE_PEER_SDMA", "HIP_VISIBLE_DEVICES",
                  "ROCR_VISIBLE_DEVICES"]}, "commands": []}
    for command in commands:
        try:
            run = subprocess.run(command, capture_output=True, text=True, timeout=30)
            item = {"command": command, "code": run.returncode,
                    "stdout": run.stdout, "stderr": run.stderr}
        except (OSError, subprocess.TimeoutExpired) as error:
            item = {"command": command, "error": str(error)}
        result["commands"].append(item)
    target = Path(args.out)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(target)

if __name__ == "__main__":
    main()
