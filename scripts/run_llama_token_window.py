#!/usr/bin/env python3
"""Collect TCC traces during manual per-token llama.cpp decode with ground truth."""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
COUNTERS = ("TCC_BUSY", "TCC_CYCLE", "TCC_EA_RDREQ_LEVEL")
TRACE_NAMES = {
    "TCC_BUSY": "trace_busy.csv",
    "TCC_CYCLE": "trace_cycle.csv",
    "TCC_EA_RDREQ_LEVEL": "trace_ea_level.csv",
}
DEFAULT_LLAMA_ROOT = Path.home() / "zht" / "amdGPU" / "llama.cpp-tcc"
DEFAULT_MODEL = Path.home() / "zihao" / "models" / "Llama-3.2-3B-Instruct-Q8_0.gguf"
DEFAULT_PROMPT = "Write a detailed explanation of how a GPU cache hierarchy works."
DEFAULT_WORKLOADS = None


def write_json(path: Path, value: object) -> None:
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def wait_ready(path: Path, process: subprocess.Popen, timeout_s: float, label: str) -> None:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if path.is_file():
            return
        code = process.poll()
        if code is not None:
            raise RuntimeError(f"{label} exited {code} before ready")
        time.sleep(0.02)
    raise RuntimeError(f"timed out waiting for {label} ready file {path}")


def terminate(process: subprocess.Popen | None) -> None:
    if process is None or process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)


def compact_traces(samples_path: Path, run_dir: Path, counters: list[str]) -> None:
    """Convert monitor rows into one compact trace per requested counter.

    For a single-counter --fast-sample run the monitor writes one aggregate row
    per sample (record_index=-1). Store that aggregate in slot0 so the trace
    still has the same 32-column schema; for ordinary per-instance runs keep
    all 32 records ordered by record_index.
    """
    data: dict[str, dict[int, tuple[int, dict[int, float]]]] = {name: {} for name in counters}
    with samples_path.open(newline="", encoding="utf-8") as stream:
        for row in csv.DictReader(stream):
            name = row.get("counter")
            if name not in data:
                continue
            sample = int(row["sample"])
            epoch_ns = int(row["epoch_ns"])
            value = float(row["value"])
            dimensions = row.get("dimensions", "")
            record_index = int(row["record_index"])
            entry = data[name].setdefault(sample, (epoch_ns, {}))
            if record_index == -1 or dimensions.startswith("aggregate_records="):
                entry[1][0] = value
            else:
                entry[1][record_index] = value
    for name in counters:
        fields = ["sample", "epoch_ns"] + [f"slot{slot}" for slot in range(32)]
        with (run_dir / TRACE_NAMES[name]).open("w", newline="", encoding="utf-8") as stream:
            writer = csv.DictWriter(stream, fieldnames=fields, lineterminator="\n")
            writer.writeheader()
            for sample in sorted(data[name]):
                epoch_ns, values = data[name][sample]
                row = {"sample": sample, "epoch_ns": epoch_ns}
                for slot in range(32):
                    row[f"slot{slot}"] = values.get(slot, "")
                writer.writerow(row)


def build(out_dir: Path, llama_root: Path) -> tuple[Path, Path]:
    build_dir = ROOT / "build"
    build_dir.mkdir(exist_ok=True)
    monitor = build_dir / "tcc_device_counter_probe"
    victim = build_dir / "llama_token_window_victim"
    hipcc = Path(os.environ.get("HIPCC", "/opt/rocm/bin/hipcc"))
    gxx = Path(os.environ.get("CXX", "/usr/bin/g++"))
    lib_dir = llama_root / "build-hip" / "bin"
    include_dir = llama_root / "include"
    commands = [
        [str(hipcc), "-O2", "-std=c++17",
         str(ROOT / "src" / "tcc_device_counter_probe.cpp"),
         "-lrocprofiler-sdk", "-lhsa-runtime64", "-o", str(monitor)],
        [str(gxx), "-O3", "-std=c++17", "-pthread",
         f"-I{include_dir}", f"-I{llama_root / 'ggml' / 'include'}",
         str(ROOT / "src" / "llama_token_window_victim.cpp"),
         f"-Wl,-rpath,{lib_dir}",
         str(lib_dir / "libllama.so"),
         str(lib_dir / "libggml.so"),
         str(lib_dir / "libggml-base.so"),
         str(lib_dir / "libggml-cpu.so"),
         str(lib_dir / "libggml-hip.so"),
         "-o", str(victim)],
    ]
    with (out_dir / "build.log").open("w", encoding="utf-8") as log:
        for command in commands:
            log.write("$ " + " ".join(command) + "\n")
            log.flush()
            result = subprocess.run(command, cwd=ROOT, stdout=log,
                                    stderr=subprocess.STDOUT, text=True)
            if result.returncode:
                raise RuntimeError(f"build exited {result.returncode}; see {out_dir / 'build.log'}")
    return monitor, victim


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", type=int, default=0)
    parser.add_argument("--counters", default=",".join(COUNTERS),
                        help="comma-separated subset of TCC_BUSY,TCC_CYCLE,TCC_EA_RDREQ_LEVEL")
    parser.add_argument("--fast-sample", action="store_true",
                        help="single-counter aggregate monitor output (required when testing short sample periods)")
    parser.add_argument("--llama-root", type=Path, default=DEFAULT_LLAMA_ROOT)
    parser.add_argument("--model", type=Path, default=DEFAULT_MODEL)
    parser.add_argument("--prompt", default=DEFAULT_PROMPT)
    parser.add_argument("--n-predict", type=int, default=64)
    parser.add_argument("--ngl", type=int, default=99)
    parser.add_argument("--warmup", type=int, default=4,
                        help="warmup prefill+decode tokens before the labelled window; KV cache is cleared")
    parser.add_argument("--threads", type=int, default=4,
                        help="llama.cpp CPU threads (0=llama default); lower values leave CPU for the monitor")
    parser.add_argument("--victim-gpus", default="0",
                        help="ROCm visibility for the llama victim only, e.g. 0 (default) or 0,1; empty = all devices")
    parser.add_argument("--runs", type=int, default=10)
    parser.add_argument("--monitor-seconds", type=float, default=3.0)
    parser.add_argument("--period-us", type=int, default=1000)
    parser.add_argument("--start-lead-seconds", type=float, default=3.0)
    parser.add_argument("--out", default="results/token_window_01")
    parser.add_argument("--plan-only", action="store_true")
    parser.add_argument("--build-only", action="store_true")
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()
    counters = [item.strip() for item in args.counters.split(",") if item.strip()]
    if not counters or any(name not in COUNTERS for name in counters) or len(set(counters)) != len(counters):
        parser.error("--counters must be a unique subset of TCC_BUSY,TCC_CYCLE,TCC_EA_RDREQ_LEVEL")
    if args.fast_sample and len(counters) != 1:
        parser.error("--fast-sample requires exactly one counter")
    llama_root = args.llama_root.expanduser().resolve()
    model_path = args.model.expanduser().resolve()
    out_dir = Path(args.out).resolve()
    if out_dir == ROOT or ROOT not in out_dir.parents:
        parser.error("--out must be a child of the repository")
    if args.runs < 1 or args.n_predict < 2 or args.monitor_seconds <= 0:
        parser.error("runs>=1, n_predict>=2, monitor_seconds>0 required")
    if args.period_us < 100 or args.start_lead_seconds <= 0:
        parser.error("period_us>=100 and start_lead_seconds>0 required")
    if not (llama_root / "include" / "llama.h").is_file():
        parser.error(f"llama.h not found under {llama_root}")
    if not model_path.is_file():
        parser.error(f"model not found: {model_path}")
    plan = {
        "experiment": out_dir.name,
        "device": args.device,
        "llama_root": str(llama_root),
        "model": str(model_path),
        "prompt": args.prompt,
        "n_predict": args.n_predict,
        "ngl": args.ngl,
        "warmup_tokens": args.warmup,
        "threads": args.threads,
        "victim_gpus": args.victim_gpus,
        "runs": args.runs,
        "monitor_seconds": args.monitor_seconds,
        "period_us": args.period_us,
        "start_lead_seconds": args.start_lead_seconds,
        "counters": counters,
        "fast_sample": args.fast_sample,
        "victim": "manual llama.cpp prefill + greedy one-token decode; timestamps around llama_process + llama_synchronize",
        "ground_truth": "token_windows.csv: window index/phase/start/end ns/output token id/piece/EOS",
        "threat_model": "same-host same-account device counter monitor; device-level counters, not per-process attribution",
        "git_commit": subprocess.run(["git", "-C", str(ROOT), "rev-parse", "HEAD"],
                                     check=True, capture_output=True, text=True).stdout.strip(),
    }
    if args.plan_only:
        print(json.dumps(plan, indent=2, sort_keys=True))
        return 0
    if os.name != "posix":
        print("collection requires the Linux ROCm server", file=sys.stderr)
        return 2
    if out_dir.exists() and not args.resume:
        print(f"output exists; use --resume or a new directory: {out_dir}", file=sys.stderr)
        return 2
    out_dir.mkdir(parents=True, exist_ok=True)
    plan_path = out_dir / "plan.json"
    if args.resume and plan_path.exists():
        previous = json.loads(plan_path.read_text(encoding="utf-8"))
        for key in ("device", "model", "prompt", "n_predict", "ngl", "warmup_tokens",
                    "threads", "runs", "monitor_seconds", "period_us", "victim_gpus",
                    "counters", "fast_sample"):
            if previous.get(key) != plan.get(key):
                print(f"RESUME_MISMATCH: {key}", file=sys.stderr)
                return 2
    else:
        write_json(plan_path, plan)
    try:
        monitor_bin, victim_bin = build(out_dir, llama_root)
    except Exception as exc:
        print(f"BUILD_FAILED: {exc}", file=sys.stderr)
        return 1
    if args.build_only:
        print(f"BUILD_COMPLETE: {out_dir / 'build.log'}")
        return 0

    results = []
    for index in range(1, args.runs + 1):
        run_id = f"r{index:02d}"
        run_dir = out_dir / "runs" / run_id
        complete_path = run_dir / "complete.json"
        if args.resume and complete_path.is_file():
            results.append(json.loads(complete_path.read_text(encoding="utf-8")))
            continue
        run_dir.mkdir(parents=True, exist_ok=True)
        start_path = run_dir / "start_at.txt"
        monitor_ready = run_dir / "monitor.ready"
        victim_ready = run_dir / "victim.ready"
        monitor_cmd = [
            str(monitor_bin), "--device", str(args.device),
            "--seconds", f"{args.monitor_seconds:.6f}", "--period-us", str(args.period_us),
            *(["--fast-sample"] if args.fast_sample else []),
            "--counters", ",".join(counters), "--out", str(run_dir / "samples.csv"),
            "--ready-file", str(monitor_ready), "--start-file", str(start_path),
        ]
        victim_cmd = [str(victim_bin), str(model_path), str(start_path),
                      str(victim_ready), str(run_dir / "token_windows.csv"),
                      args.prompt, str(args.n_predict), str(args.ngl), str(args.warmup),
                      str(args.threads)]
        monitor = victim = None
        try:
            with (run_dir / "monitor.log").open("w", encoding="utf-8") as monitor_log, \
                 (run_dir / "victim.log").open("w", encoding="utf-8") as victim_log:
                monitor_env = os.environ.copy()
                monitor_env["TCC_COUNTERS"] = ",".join(counters)
                monitor_env["TCC_DEVICE_ORDINAL"] = str(args.device)
                monitor = subprocess.Popen(monitor_cmd, cwd=run_dir,
                                           stdout=monitor_log, stderr=subprocess.STDOUT,
                                           env=monitor_env)
                wait_ready(monitor_ready, monitor, 180, "monitor")
                victim_env = os.environ.copy()
                for key in ("ROCR_VISIBLE_DEVICES", "HIP_VISIBLE_DEVICES", "GPU_DEVICE_ORDINAL"):
                    victim_env.pop(key, None)
                if args.victim_gpus:
                    victim_env["ROCR_VISIBLE_DEVICES"] = args.victim_gpus
                    victim_env["HIP_VISIBLE_DEVICES"] = args.victim_gpus
                victim = subprocess.Popen(victim_cmd, cwd=run_dir,
                                          stdout=victim_log, stderr=subprocess.STDOUT,
                                          env=victim_env)
                wait_ready(victim_ready, victim, 600, "LLM victim")
                wall_now = time.time()
                steady_now = time.monotonic()
                start_epoch = wall_now + args.start_lead_seconds
                start_steady = steady_now + args.start_lead_seconds
                start_path.write_text(f"{start_epoch:.9f} {start_steady:.9f}\n",
                                      encoding="utf-8")
                timeout = args.monitor_seconds + 120.0
                monitor_code = monitor.wait(timeout=timeout)
                victim_code = victim.wait(timeout=timeout)
                if monitor_code or victim_code:
                    raise RuntimeError(f"monitor_exit={monitor_code}, victim_exit={victim_code}")
            monitor_text = (run_dir / "monitor.log").read_text(encoding="utf-8", errors="replace")
            selected = re.search(r"device_counter_ready device=(\d+)", monitor_text)
            if selected is None:
                raise RuntimeError("monitor log has no device_counter_ready line")
            if int(selected.group(1)) != args.device:
                raise RuntimeError(
                    f"monitor selected device={selected.group(1)} but requested device={args.device}")
            if not (run_dir / "token_windows.csv").is_file():
                raise RuntimeError("victim did not write token_windows.csv")
            compact_traces(run_dir / "samples.csv", run_dir, counters)
            metadata = {
                "run_id": run_id, "device": args.device,
                "model": str(model_path), "prompt": args.prompt,
                "n_predict": args.n_predict, "ngl": args.ngl,
                "warmup_tokens": args.warmup, "threads": args.threads,
                "victim_gpus": args.victim_gpus,
                "monitor_seconds": args.monitor_seconds,
                "period_us": args.period_us, "status": "complete",
            }
            write_json(complete_path, metadata)
            results.append(metadata)
            print(f"[{index}/{args.runs}] {run_id}: complete", flush=True)
        except Exception as exc:
            write_json(run_dir / "failed.json", {"run_id": run_id, "error": str(exc)})
            print(f"[{index}/{args.runs}] {run_id}: FAILED {exc}", file=sys.stderr, flush=True)
        finally:
            terminate(victim)
            terminate(monitor)

    summary = {
        "experiment": out_dir.name, "model": str(model_path),
        "runs": args.runs, "completed_runs": len(results),
        "expected_runs": args.runs,
        "status": "complete" if len(results) == args.runs else "partial",
    }
    write_json(out_dir / "dataset_summary.json", summary)
    print(f"DATASET_COMPLETE {len(results)}/{args.runs}", flush=True)
    return 0 if len(results) == args.runs else 3


if __name__ == "__main__":
    raise SystemExit(main())
