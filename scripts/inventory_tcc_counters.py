#!/usr/bin/env python3
"""Record TCC counter names and metadata from the installed ROCm SDK."""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import shutil
import subprocess
import tarfile
from pathlib import Path


COUNTER_PATTERN = re.compile(r"\bTCC_[A-Z][A-Z0-9_]*\b")
GROUPS = {
    "activity": ("TCC_BUSY", "TCC_CYCLE", "TCC_REQ"),
    "cache": ("TCC_BUSY", "TCC_CYCLE", "TCC_HIT", "TCC_MISS"),
    "tag": ("TCC_BUSY", "TCC_REQ", "TCC_TAG_STALL"),
    "fabric": ("TCC_BUSY", "TCC_EA_RDREQ", "TCC_EA_WRREQ"),
}


def run_command(command: list[str], timeout: int = 60) -> dict:
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
        return {
            "command": command,
            "exit_code": result.returncode,
            "stdout": result.stdout,
            "stderr": result.stderr,
        }
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"command": command, "exit_code": None, "stdout": "",
                "stderr": str(exc)}


def combined_output(result: dict) -> str:
    """Some ROCm builds write diagnostics and command output to stderr."""
    return "\n".join(part for part in
                     (result.get("stdout", ""), result.get("stderr", ""))
                     if part)


def archive_results(output: Path) -> Path:
    archive_path = output.with_suffix(".tar.gz")
    with tarfile.open(archive_path, "w:gz") as archive:
        archive.add(output, arcname=output.name)
    return archive_path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", type=int, default=0)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if args.device < 0:
        parser.error("--device must be nonnegative")
    output = args.out.resolve()
    if output.exists():
        parser.error(f"output already exists: {output}")
    output.mkdir(parents=True)

    avail = shutil.which("rocprofv3-avail") or "/opt/rocm/bin/rocprofv3-avail"
    profiler = shutil.which("rocprofv3") or "/opt/rocm/bin/rocprofv3"
    rocm_root = os.environ.get("ROCM_ROOT", "/opt/rocm")
    hipcc = os.environ.get("HIPCC", f"{rocm_root}/bin/hipcc")
    if not os.path.isfile(hipcc):
        hipcc = shutil.which("hipcc") or hipcc
    binaries = {
        "rocprofv3_avail": {"path": avail, "exists": os.path.isfile(avail),
                             "executable": os.access(avail, os.X_OK)},
        "rocprofv3": {"path": profiler, "exists": os.path.isfile(profiler),
                      "executable": os.access(profiler, os.X_OK)},
        "hipcc": {"path": hipcc, "exists": os.path.isfile(hipcc),
                  "executable": os.access(hipcc, os.X_OK)},
    }
    (output / "tool_paths.json").write_text(
        json.dumps(binaries, indent=2) + "\n", encoding="utf-8")

    # `list --pmc` is the command used by the repository's existing ROCm 6.3
    # smoke script. Keep `info --pmc` and the older rocprofv3 fallback too.
    inventory_attempts = [
        [avail, "list", "--pmc", "-d", str(args.device)],
        [avail, "info", "--pmc", "-d", str(args.device)],
        [profiler, "--list-avail"],
    ]
    attempts = []
    inventory = None
    for command in inventory_attempts:
        result = run_command(command)
        attempts.append(result)
        # Accept a nonzero exit only when it still emitted a recognizable
        # counter catalog. This handles builds that print useful output plus
        # a warning on stderr; both streams are preserved for review.
        if COUNTER_PATTERN.search(combined_output(result)):
            inventory = result
            break

    inventory_method = "cli"
    sdk_catalog_path = output / "sdk_counter_catalog.csv"
    if inventory is None and binaries["hipcc"]["executable"]:
        source = Path(__file__).resolve().parents[1] / "src" / "tcc_counter_inventory.cpp"
        binary = output / "tcc_counter_inventory"
        build_command = [hipcc, "-O2", "-std=c++17", str(source),
                         "-lrocprofiler-sdk", "-lhsa-runtime64", "-o", str(binary)]
        build_result = run_command(build_command, timeout=180)
        build_result["stage"] = "sdk_api_build"
        attempts.append(build_result)
        (output / "build.log").write_text(
            combined_output(build_result), encoding="utf-8")
        if build_result["exit_code"] == 0:
            api_command = [str(binary), "--device", str(args.device),
                           "--out", str(sdk_catalog_path)]
            api_result = run_command(api_command)
            api_result["stage"] = "sdk_api_inventory"
            attempts.append(api_result)
            if api_result["exit_code"] == 0 and sdk_catalog_path.is_file():
                with sdk_catalog_path.open(newline="", encoding="utf-8") as stream:
                    sdk_rows = list(csv.DictReader(stream))
                if sdk_rows:
                    names_from_api = [row["counter_name"] for row in sdk_rows]
                    inventory = {
                        "command": api_command,
                        "exit_code": api_result["exit_code"],
                        "stdout": "\n".join(names_from_api),
                        "stderr": api_result["stderr"],
                    }
                    inventory_method = "rocprofiler_sdk_api"

    (output / "inventory_attempts.json").write_text(
        json.dumps(attempts, indent=2) + "\n", encoding="utf-8")
    if inventory is None:
        (output / "status.json").write_text(
            json.dumps({"status": "no_counter_inventory",
                        "device": args.device,
                        "tool_paths": binaries,
                        "attempt_count": len(attempts)}, indent=2) + "\n",
            encoding="utf-8")
        archive_path = archive_results(output)
        print(f"No TCC inventory found. Diagnostics: {output / 'inventory_attempts.json'}")
        print(f"Tool paths: {output / 'tool_paths.json'}")
        print(f"Archive: {archive_path}")
        return 1

    raw = combined_output(inventory)
    (output / "available_raw.txt").write_text(raw, encoding="utf-8")
    names = sorted(set(COUNTER_PATTERN.findall(raw)))
    with (output / "tcc_catalog.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        metadata_fields = ("counter_id", "instance_count", "block", "description",
                           "expression", "is_derived", "is_constant", "dimensions")
        writer.writerow(("counter_name", *metadata_fields))
        api_rows = {}
        if sdk_catalog_path.is_file():
            with sdk_catalog_path.open(newline="", encoding="utf-8") as api_stream:
                api_rows = {row["counter_name"]: row
                            for row in csv.DictReader(api_stream)}
        for name in names:
            row = api_rows.get(name, {})
            writer.writerow((name, *(row.get(field, "") for field in metadata_fields)))

    checks = []
    help_result = run_command([avail, "--help"])
    if "pmc-check" in help_result["stdout"] + help_result["stderr"]:
        for label, group in GROUPS.items():
            if all(name in names for name in group):
                result = run_command(
                    [avail, "pmc-check", "-d", str(args.device), *group])
                checks.append({"label": label, "counters": group, **result})
            else:
                checks.append({
                    "label": label, "counters": group, "status": "not_advertised",
                    "missing": sorted(set(group) - set(names)),
                })
    else:
        checks.append({"status": "pmc_check_unavailable",
                       "help_stdout": help_result["stdout"],
                       "help_stderr": help_result["stderr"]})
    (output / "group_checks.json").write_text(
        json.dumps(checks, indent=2) + "\n", encoding="utf-8")
    (output / "status.json").write_text(
        json.dumps({"status": "complete", "device": args.device,
                    "counter_count": len(names),
                    "inventory_method": inventory_method,
                    "inventory_command": inventory["command"]}, indent=2) + "\n",
        encoding="utf-8")
    archive_path = archive_results(output)
    print(f"Available TCC counters found: {len(names)}")
    print(f"Catalog: {output / 'tcc_catalog.csv'}")
    print(f"Archive: {archive_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
