#!/usr/bin/env python3
"""Check root profiling access and test a bounded HIP allocation."""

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


def kernel_gpu_health() -> dict:
    dmesg = run_capture(["dmesg", "-T"], 10)
    ps = run_capture(["ps", "-eo", "pid=,stat=,comm="], 5)
    oops_lines = [line for line in dmesg.get("output", "").splitlines()
                  if "amdgpu_debugfs_vm_info_show" in line
                  or "amdgpu_bo_print_info" in line
                  or "Failed to reserve buffers in ttm" in line]
    stuck_processes = []
    for line in ps.get("output", "").splitlines():
        fields = line.split()
        if len(fields) >= 3 and fields[1].startswith("D") and fields[2] in {
                "tcc_gpuvm_hold", "rocminfo"}:
            stuck_processes.append({"pid": fields[0], "state": fields[1],
                                    "command": fields[2]})
    return {"dmesg_oops_matches": oops_lines[-20:],
            "stuck_gpu_processes": stuck_processes,
            "dmesg_read_error": dmesg.get("error"),
            "ps_read_error": ps.get("error")}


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

    health = kernel_gpu_health()
    if health["dmesg_oops_matches"] or health["stuck_gpu_processes"]:
        write_json(out_dir / "preflight.json", {
            "status": "blocked_amdgpu_kernel_state",
            "kernel_gpu_health": health,
            "note": "No HIP helper or AMDGPU debugfs file was accessed.",
        })
        print(f"PREFLIGHT_BLOCKED: AMDGPU Oops or stuck GPU process detected. "
              f"See {out_dir / 'preflight.json'}", flush=True)
        return 2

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
        "amdgpu_debugfs_accessed": False,
    }
    write_json(out_dir / "preflight.json", report)
    print("[2/4] Collecting host, kernel, capabilities, and rocprofv3 version",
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
        # Do not read AMDGPU debugfs. On the server, reading amdgpu_vm_info
        # triggered a NULL dereference in amdgpu_bo_print_info.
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
