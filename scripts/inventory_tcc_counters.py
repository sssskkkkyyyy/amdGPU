#!/usr/bin/env python3
"""Record the TCC counters advertised by the installed ROCm profiler."""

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


def run_command(command: list[str]) -> dict:
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=60)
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
    binaries = {
        "rocprofv3_avail": {"path": avail, "exists": os.path.isfile(avail),
                             "executable": os.access(avail, os.X_OK)},
        "rocprofv3": {"path": profiler, "exists": os.path.isfile(profiler),
                      "executable": os.access(profiler, os.X_OK)},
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
        writer.writerow(("counter_name",))
        writer.writerows((name,) for name in names)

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
                    "inventory_command": inventory["command"]}, indent=2) + "\n",
        encoding="utf-8")
    archive_path = archive_results(output)
    print(f"TCC counters advertised: {len(names)}")
    print(f"Catalog: {output / 'tcc_catalog.csv'}")
    print(f"Archive: {archive_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
