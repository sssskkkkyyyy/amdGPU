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
    parser.add_argument("--cpu-only", action="store_true",
                        help="Collect static metadata without calling ROCm device tools")
    args = parser.parse_args()
    commands = [
        ["uname", "-a"], ["lscpu"], ["lspci", "-Dnn"], ["lspci", "-tv"],
        ["numactl", "--hardware"], ["hipcc", "--version"], ["rocminfo"],
        ["amd-smi", "topology"], ["rocm-smi", "--showtopo"],
        ["git", "rev-parse", "HEAD"], ["git", "status", "--porcelain"],
    ]
    if args.cpu_only:
        commands = [command for command in commands
                    if command[0] not in {"rocminfo", "amd-smi", "rocm-smi"}]
    commands.append(["id"])
    result = {"utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
              "platform": platform.platform(),
              "environment": {key: os.environ.get(key) for key in [
                  "HSA_ENABLE_SDMA", "HSA_ENABLE_PEER_SDMA", "HIP_VISIBLE_DEVICES",
                  "ROCR_VISIBLE_DEVICES", "CUDA_VISIBLE_DEVICES", "GPU_DEVICE_ORDINAL"]},
              "cpu_only": args.cpu_only, "commands": [], "pci_devices": []}
    for device in sorted(Path("/sys/bus/pci/devices").glob("*")):
        try:
            if (device / "vendor").read_text().strip() != "0x1002":
                continue
            item = {"bdf": device.name, "sysfs_path": str(device.resolve())}
            for field in ["device", "class", "numa_node", "local_cpulist",
                          "current_link_speed", "current_link_width",
                          "max_link_speed", "max_link_width"]:
                try:
                    item[field] = (device / field).read_text().strip()
                except OSError as error:
                    item[field] = {"error": str(error)}
            result["pci_devices"].append(item)
        except OSError as error:
            result["pci_devices"].append({"bdf": device.name, "error": str(error)})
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
