#!/usr/bin/env python3
"""Blind TCC_BUSY valley detector for llama.cpp token-window ground truth.

Detection uses only trace_busy.csv:
  1. TCC_BUSY aggregate -> per-second rate;
  2. adaptive high-activity threshold -> active generation span;
  3. autocorrelation fundamental period (smallest strong lag 5..18);
  4. smoothed valley detection with minimum spacing 0.7 period and prominence
     0.5 sigma.

token_windows.csv is used only after detection to evaluate matched decode
windows (never by the detector).
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd
from scipy.ndimage import uniform_filter1d
from scipy.signal import find_peaks


def load_busy_rate(path: Path) -> tuple[np.ndarray, np.ndarray, float]:
    frame = pd.read_csv(path)
    slots = [column for column in frame.columns if column.startswith("slot")]
    values = frame[slots].apply(pd.to_numeric, errors="coerce").fillna(0.0).to_numpy(float)
    total = values.sum(axis=1)
    timestamps = frame["epoch_ns"].to_numpy(dtype=np.int64)
    dt = float(np.median(np.diff(timestamps))) / 1e9
    if not np.isfinite(dt) or dt <= 0:
        raise ValueError(f"invalid sampling interval in {path}")
    rate = np.diff(total) / dt
    return timestamps[1:], rate, dt


def detect(timestamps: np.ndarray, rate: np.ndarray) -> dict:
    p90 = float(np.percentile(rate, 90))
    median = float(np.median(rate))
    threshold = max(10.0 * median, 0.2 * p90)
    active = np.where(rate > threshold)[0]
    if len(active) < 20:
        raise ValueError("too few high-activity samples")
    begin, end = int(active[0]), int(active[-1])
    segment = rate[begin:end + 1]
    times = timestamps[begin:end + 1]
    centered = segment - segment.mean()
    max_lag = min(18, len(centered) // 4)
    lags = np.arange(1, max_lag + 1)
    autocorr = np.asarray([
        np.corrcoef(centered[:-lag], centered[lag:])[0, 1] if lag < len(centered) else 0.0
        for lag in range(1, max_lag + 1)
    ])
    autocorr = np.nan_to_num(autocorr)
    candidate = np.where((lags >= 5) & (autocorr >= max(0.30, 0.5 * float(autocorr.max()))))[0]
    if len(candidate):
        period_samples = int(lags[candidate[0]])
    else:
        period_samples = int(lags[int(np.argmax(autocorr))])
    distance = max(3, int(round(0.7 * period_samples)))
    smoothed = uniform_filter1d(segment, 3, mode="nearest")
    peaks, properties = find_peaks(
        -smoothed, distance=distance, prominence=0.5 * float(np.std(smoothed))
    )
    detected = times[peaks]
    return {
        "threshold": threshold, "active_samples": len(segment),
        "active_begin": begin, "active_end": end,
        "period_samples": period_samples,
        "period_ms": float(period_samples * np.median(np.diff(timestamps)) / 1e6),
        "distance": distance, "valley_indices": peaks,
        "valley_prominence": properties.get("prominences", np.asarray([])),
        "detected_times": detected,
    }


def evaluate(detected: np.ndarray, decode_starts: np.ndarray, tolerance: float) -> dict:
    used: set[int] = set()
    errors: list[float] = []
    for time in detected:
        nearest = int(np.argmin(np.abs(decode_starts - time)))
        if nearest not in used and abs(decode_starts[nearest] - time) <= tolerance:
            used.add(nearest)
            errors.append(float(time - decode_starts[nearest]))
    true_positive = len(used)
    precision = true_positive / max(len(detected), 1)
    recall = true_positive / len(decode_starts)
    f1 = 2 * precision * recall / max(precision + recall, 1e-12)
    return {
        "decoded_windows": len(decode_starts), "detected_valleys": len(detected),
        "true_positive": true_positive, "precision": precision, "recall": recall,
        "f1": f1, "count_error": len(detected) - len(decode_starts),
        "boundary_median_abs_us": (
            float(np.median(np.abs(errors))) / 1e3 if errors else None
        ),
        "boundary_p90_abs_us": (
            float(np.percentile(np.abs(errors), 90)) / 1e3 if errors else None
        ),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset_dir", type=Path)
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args()
    root = args.dataset_dir.resolve()
    out_dir = (args.out or (root / "token_window_analysis")).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    rows = []
    for run_dir in sorted((root / "runs").iterdir()):
        busy = run_dir / "trace_busy.csv"
        truth = run_dir / "token_windows.csv"
        if not (busy.is_file() and truth.is_file()):
            continue
        timestamps, rate, dt = load_busy_rate(busy)
        detection = detect(timestamps, rate)
        windows = pd.read_csv(truth)
        decode = windows[windows["phase"] == "decode"]
        decode_starts = decode["start_epoch_ns"].to_numpy(dtype=np.int64)
        tolerance = float(np.median(np.diff(decode_starts))) / 2.0
        result = evaluate(detection["detected_times"], decode_starts, tolerance)
        result.update({
            "run": run_dir.name, "dt_ms": dt * 1e3,
            "threshold": detection["threshold"],
            "active_samples": detection["active_samples"],
            "period_samples": detection["period_samples"],
            "period_ms": detection["period_ms"],
            "distance_samples": detection["distance"],
        })
        rows.append(result)
        pd.DataFrame({"valley_epoch_ns": detection["detected_times"]}).to_csv(
            out_dir / f"{run_dir.name}_valleys.csv", index=False)
    if not rows:
        raise SystemExit("no valid runs found")
    frame = pd.DataFrame(rows)
    frame.to_csv(out_dir / "token_window_detection_summary.csv", index=False)
    summary = {
        "dataset": str(root), "runs": len(frame),
        "mean_precision": float(frame.precision.mean()),
        "mean_recall": float(frame.recall.mean()),
        "mean_f1": float(frame.f1.mean()),
        "mean_count_error": float(frame.count_error.mean()),
        "exact_count_runs": int((frame.count_error == 0).sum()),
        "median_boundary_abs_us": float(frame.boundary_median_abs_us.median()),
        "per_run": rows,
    }
    (out_dir / "results.json").write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n",
                                          encoding="utf-8")
    lines = [
        "Blind TCC-only token-window valley detector",
        f"runs={len(frame)} window=fast aggregate TCC_BUSY; ground truth only for evaluation",
        f"mean precision={summary['mean_precision']:.6f} recall={summary['mean_recall']:.6f} "
        f"F1={summary['mean_f1']:.6f} count_error={summary['mean_count_error']:.3f} "
        f"exact-count runs={summary['exact_count_runs']}/{len(frame)}",
        f"median boundary abs error={summary['median_boundary_abs_us']:.1f} us",
        "",
        "run, period_samples, dt_ms, detected, true_positive, precision, recall, f1, count_error, boundary_median_abs_us",
    ]
    for r in rows:
        lines.append(
            f"{r['run']}, {r['period_samples']}, {r['dt_ms']:.4f}, {r['detected_valleys']}, "
            f"{r['true_positive']}, {r['precision']:.4f}, {r['recall']:.4f}, {r['f1']:.4f}, "
            f"{r['count_error']}, {r['boundary_median_abs_us']:.1f}")
    (out_dir / "report.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
