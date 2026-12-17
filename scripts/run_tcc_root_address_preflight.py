#!/usr/bin/env python3
"""Check root profiling access and capture AMDGPU VM debugfs for a live HIP BO."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import select
import shutil
import subprocess
import sys
import time


def run_capture(command: list[str], timeout: int = 20) -> dict:
    process = None
    try:
        process = subprocess.Popen(command, text=True, stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT)
        output, _ = process.communicate(timeout=timeout)
        return {"command": command, "exit_code": process.returncode,
                "output": output}
    except subprocess.TimeoutExpired:
        if process is not None:
            process.kill()
            try:
                output, _ = process.communicate(timeout=2)
            except subprocess.TimeoutExpired:
                if process.stdout:
                    process.stdout.close()
                return {"command": command, "exit_code": None,
                        "timed_out": True, "kill_wait_timed_out": True,
                        "output": ""}
            return {"command": command, "exit_code": process.returncode,
                    "timed_out": True, "output": output}
        return {"command": command, "timed_out": True, "output": ""}
    except (OSError, KeyboardInterrupt) as exc:
        if process is not None and process.poll() is None:
            process.kill()
            try:
                process.communicate(timeout=2)
            except subprocess.TimeoutExpired:
                if process.stdout:
                    process.stdout.close()
        if isinstance(exc, KeyboardInterrupt):
            raise
        return {"command": command, "error": str(exc)}


def write_json(path: Path, value: dict) -> None:
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n",
                    encoding="utf-8")


def capabilities() -> dict:
    result = {"uid": os.getuid(), "euid": os.geteuid(),
              "cap_eff_hex": None, "cap_sys_admin": False,
              "cap_perfmon": False}
    try:
        for line in Path("/proc/self/status").read_text().splitlines():
            if line.startswith("CapEff:"):
                value = int(line.split()[1], 16)
                result["cap_eff_hex"] = f"{value:016x}"
                result["cap_sys_admin"] = bool(value & (1 << 21))
                result["cap_perfmon"] = bool(value & (1 << 38))
                break
    except OSError as exc:
        result["read_error"] = str(exc)
    return result


def capture_process_state(pid: int, out_dir: Path) -> dict:
    result = {"pid": pid}
    status_path = Path(f"/proc/{pid}/status")
    for name, path in (("status", status_path),
                       ("wchan", Path(f"/proc/{pid}/wchan")),
                       ("kernel_stack", Path(f"/proc/{pid}/stack"))):
        try:
            data = path.read_text(errors="replace")
            target = out_dir / f"allocation_{name}.txt"
            target.write_text(data, encoding="utf-8")
            result[name] = target.name
            if name == "status":
                state_line = next((line for line in data.splitlines()
                                   if line.startswith("State:")), None)
                result["state"] = state_line
            elif name == "wchan":
                result["wait_channel"] = data.strip()
        except OSError as exc:
            result[f"{name}_error"] = str(exc)
    return result


def capture_debugfs(out_dir: Path, pid: int) -> dict:
    root = Path("/sys/kernel/debug/dri")
    result = {"root": str(root), "exists": root.is_dir(), "cards": []}
    if not root.is_dir():
        return result
    for card_dir in sorted(root.iterdir()):
        if not card_dir.is_dir():
            continue
        print(f"[4/4] Inspecting {card_dir}", flush=True)
        card = {"directory": str(card_dir), "files": [], "captures": {}}
        try:
            card["files"] = sorted(p.name for p in card_dir.iterdir())
        except OSError as exc:
            card["list_error"] = str(exc)
        candidates = [card_dir / "amdgpu_vm_info", card_dir / "amdgpu_gem_info"]
        find_result = run_capture([
            "/usr/bin/timeout", "-k", "1s", "5s", "find", str(card_dir),
            "-maxdepth", "4", "-type", "f", "-name", "vm_pagetable_info", "-print"
        ], 8)
        if find_result.get("exit_code") == 0:
            candidates.extend(Path(line) for line in find_result.get("output", "").splitlines()
                              if line.strip())
        else:
            card["page_table_search"] = {
                "exit_code": find_result.get("exit_code"),
                "timed_out": find_result.get("timed_out", False),
                "error": find_result.get("error"),
                "output": find_result.get("output", "")[-1000:],
            }
        for path in candidates:
            if not path.is_file():
                continue
            name = path.name
            try:
                print(f"[4/4] Reading {path}", flush=True)
                read_result = run_capture([
                    "/usr/bin/timeout", "-k", "1s", "5s", "cat", str(path)
                ], 8)
                if read_result.get("exit_code") != 0:
                    card["captures"][name] = {
                        "error": read_result.get("error"),
                        "exit_code": read_result.get("exit_code"),
                        "timed_out": read_result.get("timed_out", False)
                                        or read_result.get("exit_code") == 124,
                        "output_tail": read_result.get("output", "")[-1000:],
                    }
                    continue
                data = read_result.get("output", "")
                lines = data.splitlines()
                pid_pattern = re.compile(rf"(?<!\d){pid}(?!\d)")
                process_header = re.compile(r"^\s*pid(?::\s*|\s+)\d+\b", re.IGNORECASE)
                matching = [i for i, line in enumerate(lines) if pid_pattern.search(line)]
                path_has_pid = str(pid) in str(path)
                selected = set()
                if path_has_pid:
                    selected.update(range(len(lines)))
                else:
                    for index in matching:
                        start = index
                        while start > 0 and not process_header.match(lines[start]):
                            start -= 1
                        end = index + 1
                        while end < len(lines) and not process_header.match(lines[end]):
                            end += 1
                        selected.update(range(start, end))
                target = None
                if selected:
                    target = out_dir / f"{card_dir.name}_{name}_{len(card['captures'])}.txt"
                    target.write_text("\n".join(lines[i] for i in sorted(selected)) + "\n",
                                      encoding="utf-8")
                card["captures"][name] = {
                    "saved": target.name if target else None,
                    "contains_probe_pid": bool(matching) or path_has_pid,
                    "relevant_lines_saved": len(selected),
                    "source_bytes": len(data.encode("utf-8", errors="replace")),
                }
            except OSError as exc:
                card["captures"][name] = {"error": str(exc)}
        result["cards"].append(card)
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", type=int, default=0)
    parser.add_argument("--bytes", type=int, default=64 * 1024 * 1024)
    parser.add_argument("--hold-seconds", type=int, default=20)
    parser.add_argument("--out", required=True)
    args = parser.parse_args()
    if args.device < 0 or args.bytes < 4096 or not 1 <= args.hold_seconds <= 300:
        parser.error("device must be nonnegative, bytes >= 4096, hold-seconds 1..300")

    repo = Path(__file__).resolve().parents[1]
    out_dir = Path(args.out).resolve()
    if out_dir == repo or repo not in out_dir.parents:
        parser.error("--out must be a child of the repository")
    if out_dir.exists():
        parser.error(f"output already exists: {out_dir}")
    out_dir.mkdir(parents=True)

    hipcc = Path(os.environ.get("HIPCC", "/opt/rocm/bin/hipcc"))
    binary = out_dir / "tcc_gpuvm_hold"
    print(f"[1/4] Building HIP allocation helper with {hipcc}", flush=True)
    build = run_capture([str(hipcc), "-O2", "-std=c++17",
                         str(repo / "src/tcc_gpuvm_hold.cpp"), "-o", str(binary)], 120)
    (out_dir / "build.log").write_text(build.get("output", "") + "\n",
                                        encoding="utf-8")
    if build.get("exit_code") != 0:
        write_json(out_dir / "preflight.json", {"status": "build_failed",
                    "build": build, "capabilities": capabilities()})
        print(f"BUILD_FAILED: see {out_dir / 'build.log'}")
        return 1
    print("[1/4] Build complete", flush=True)

    rocprof_path = shutil.which("rocprofv3") or "/opt/rocm/bin/rocprofv3"
    report = {
        "status": "running",
        "capabilities": capabilities(),
        "debugfs_mounted": Path("/sys/kernel/debug").is_dir(),
    }
    write_json(out_dir / "preflight.json", report)
    print("[2/4] Collecting host, kernel, capabilities, and rocprofv3 doctor output",
          flush=True)
    report["host"] = run_capture(["hostname"])
    report["kernel"] = run_capture(["uname", "-a"])
    report["rocprofv3_version"] = run_capture([rocprof_path, "--version"], 10)
    write_json(out_dir / "preflight.json", report)
    print("[2/4] Host and profiler version collection complete", flush=True)
    print(f"[3/4] Allocating {args.bytes} bytes on HIP device {args.device}", flush=True)
    child = subprocess.Popen([str(binary), str(args.device), str(args.bytes),
                              str(args.hold_seconds)], text=True,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             bufsize=1)
    report["allocation_helper_pid"] = child.pid
    write_json(out_dir / "preflight.json", report)
    print(f"[3/4] HIP helper pid={child.pid}", flush=True)
    try:
        ready_lines = []
        match = None
        deadline = time.monotonic() + 30
        if child.stdout:
            while time.monotonic() < deadline:
                readable, _, _ = select.select([child.stdout], [], [], 0.25)
                if readable:
                    line = child.stdout.readline()
                    if not line:
                        break
                    ready_lines.append(line)
                    print(f"  {line.rstrip()}", flush=True)
                    match = re.search(
                        r"READY pid=(\d+).*device_ptr=(\S+).*bytes=(\d+)", line)
                    if match:
                        break
                if child.poll() is not None:
                    break
        ready_output = "".join(ready_lines)
        (out_dir / "allocation_probe.log").write_text(ready_output, encoding="utf-8")
        if not match:
            report["allocation_process_state"] = capture_process_state(child.pid, out_dir)
            if child.poll() is None:
                child.kill()
            try:
                remainder = child.communicate(timeout=2)[0]
                kill_wait_timed_out = False
            except subprocess.TimeoutExpired:
                remainder = ""
                kill_wait_timed_out = True
                if child.stdout:
                    child.stdout.close()
            with (out_dir / "allocation_probe.log").open("a", encoding="utf-8") as stream:
                stream.write(remainder or "")
            report["status"] = ("allocation_timeout" if time.monotonic() >= deadline
                                 else "allocation_failed")
            report["allocation_probe_output"] = ready_output + (remainder or "")
            report["allocation_kill_wait_timed_out"] = kill_wait_timed_out
            write_json(out_dir / "preflight.json", report)
            print(f"{report['status'].upper()}: see {out_dir / 'allocation_probe.log'}")
            return 1
        pid = int(match.group(1))
        report["allocation_probe"] = {"pid": pid, "device_ptr": match.group(2),
                                       "bytes": int(match.group(3))}
        write_json(out_dir / "preflight.json", report)
        print(f"[3/4] Allocation ready pid={pid} device_ptr={match.group(2)}",
              flush=True)
        print("[4/4] Reading AMDGPU debugfs entries for the live allocation",
              flush=True)
        try:
            report["debugfs"] = capture_debugfs(out_dir, pid)
        except Exception as exc:
            report["debugfs_capture_error"] = f"{type(exc).__name__}: {exc}"
            report["status"] = "partial"
            write_json(out_dir / "preflight.json", report)
            print(f"PREFLIGHT_PARTIAL: see {out_dir / 'preflight.json'}")
            return 1
        write_json(out_dir / "preflight.json", report)
        try:
            remaining, _ = child.communicate(timeout=args.hold_seconds + 10)
        except subprocess.TimeoutExpired:
            report["status"] = "allocation_exit_timeout"
            child.kill()
            try:
                remaining, _ = child.communicate(timeout=2)
            except subprocess.TimeoutExpired:
                remaining = ""
                report["allocation_kill_wait_timed_out"] = True
                if child.stdout:
                    child.stdout.close()
            write_json(out_dir / "preflight.json", report)
            print(f"ALLOCATION_EXIT_TIMEOUT: see {out_dir / 'preflight.json'}")
            return 1
        if remaining:
            with (out_dir / "allocation_probe.log").open("a", encoding="utf-8") as stream:
                stream.write(remaining)
        report["allocation_exit_code"] = child.returncode
        report["status"] = "complete" if child.returncode == 0 else "allocation_failed"
    finally:
        if child.poll() is None:
            child.kill()
            try:
                child.wait(timeout=2)
            except subprocess.TimeoutExpired:
                if child.stdout:
                    child.stdout.close()

    write_json(out_dir / "preflight.json", report)
    print(f"PREFLIGHT_{report['status'].upper()}: {out_dir / 'preflight.json'}")
    return 0 if report["status"] == "complete" else 1


if __name__ == "__main__":
    raise SystemExit(main())
