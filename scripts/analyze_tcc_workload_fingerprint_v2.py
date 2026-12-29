#!/usr/bin/env python3
"""Evaluate TCC_BUSY plus TCC_CYCLE/read-level normalized workload fingerprints."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.ensemble import RandomForestClassifier
from sklearn.metrics import (accuracy_score, balanced_accuracy_score, classification_report,
                             confusion_matrix, f1_score)
from sklearn.model_selection import StratifiedGroupKFold

from analyze_tcc_workload_fingerprint import SLOTS, feature_vector


def read_trace(path: Path) -> pd.DataFrame:
    frame = pd.read_csv(path)
    frame = frame.sort_values("sample").set_index("sample")
    return frame


def matrix(frame: pd.DataFrame) -> np.ndarray:
    values = frame[SLOTS].apply(pd.to_numeric, errors="coerce").interpolate().bfill().ffill()
    return np.nan_to_num(values.to_numpy(dtype=float), nan=0.0)


def scalar_features(series: np.ndarray) -> tuple[np.ndarray, list[str]]:
    x = np.asarray(series, dtype=float)
    mean = float(np.mean(x))
    std = float(np.std(x))
    eps = 1e-9
    spectrum = np.abs(np.fft.rfft(x - mean)) ** 2
    total_spec = float(spectrum.sum())
    if total_spec > 0 and len(spectrum) > 1:
        q = spectrum / total_spec
        spec_entropy = float(-np.sum(q * np.log(q + eps)))
        spec_peak = float(np.argmax(spectrum[1:]) + 1)
    else:
        spec_entropy = 0.0
        spec_peak = 0.0
    names = ["mean", "std", "cv", "q10", "q50", "q90", "zero_frac",
             "autocorr1", "autocorr2", "autocorr5", "autocorr10",
             "spectral_entropy", "spectral_peak"]
    values = [
        mean, std, std / (abs(mean) + eps), float(np.quantile(x, 0.1)),
        float(np.quantile(x, 0.5)), float(np.quantile(x, 0.9)),
        float(np.mean(x <= eps)),
    ]
    for lag in (1, 2, 5, 10):
        if len(x) <= lag:
            values.append(0.0)
            continue
        a = x[:-lag]
        b = x[lag:]
        if np.std(a) < 1e-12 or np.std(b) < 1e-12:
            values.append(0.0)
        else:
            values.append(float(np.corrcoef(a, b)[0, 1]))
    values.extend([spec_entropy, spec_peak])
    return np.asarray(values, dtype=float), names


def load_run(run_dir: Path, period_ms: float, trim_ms: float,
             window_ms: float, step_ms: float) -> list[dict]:
    busy = matrix(read_trace(run_dir / "trace_busy.csv"))
    cycle = matrix(read_trace(run_dir / "trace_cycle.csv"))
    ea = matrix(read_trace(run_dir / "trace_ea_level.csv"))
    n = min(len(busy), len(cycle), len(ea))
    busy, cycle, ea = busy[:n], cycle[:n], ea[:n]
    timestamps = read_trace(run_dir / "trace_busy.csv")["epoch_ns"].to_numpy(dtype=np.int64)[:n]
    dt = float(np.median(np.diff(timestamps))) / 1e9
    if not np.isfinite(dt) or dt <= 0:
        dt = period_ms / 1000.0
    db = np.diff(busy, axis=0)
    dc = np.diff(cycle, axis=0)
    de = np.diff(ea, axis=0)
    db[db < 0] = 0.0
    dc[dc < 0] = 0.0
    de[de < 0] = 0.0
    trim = int(round(trim_ms / period_ms))
    if len(db) > 2 * trim + 2:
        db, dc, de = db[trim:-trim], dc[trim:-trim], de[trim:-trim]
        ea = ea[trim + 1:len(ea) - trim]
        busy = busy[trim + 1:len(busy) - trim]
    window = int(round(window_ms / period_ms))
    step = max(1, int(round(step_ms / period_ms)))
    if len(db) < window:
        return []
    rows: list[dict] = []
    for start in range(0, len(db) - window + 1, step):
        dbw = db[start:start + window]
        dcw = dc[start:start + window]
        dew = de[start:start + window]
        ebw = ea[start:start + window]
        bbw = busy[start:start + window]
        total_busy = dbw.sum(axis=1)
        total_cycle = dcw.sum(axis=1)
        total_ea = dew.sum(axis=1)
        # TCC_CYCLE occasionally returned an all-zero run in counter confirmation.
        # Do not form a huge busy fraction from a zero clock window; drop it.
        if float(total_cycle.sum()) <= 0.0:
            continue
        fraction = total_busy / np.maximum(total_cycle, 1.0)
        busy_vec, busy_names = feature_vector(dbw / dt)
        bf_vec, bf_names = scalar_features(fraction)
        cyc_vec, cyc_names = scalar_features(total_cycle / dt)
        ea_vec, ea_names = scalar_features(total_ea / dt)
        raw_ea_vec, raw_ea_names = scalar_features(ebw.sum(axis=1))
        busy_sum = float(total_busy.sum())
        cycle_sum = float(total_cycle.sum())
        ea_sum = float(total_ea.sum())
        ratio_names = ["ea_per_busy", "ea_per_cycle", "busy_per_ea"]
        ratio_values = [
            ea_sum / (busy_sum + 1.0), ea_sum / (cycle_sum + 1.0),
            busy_sum / (ea_sum + 1.0),
        ]
        row: dict[str, float] = {
            f"busy__{name}": float(value) for name, value in zip(busy_names, busy_vec)
        }
        row.update({f"bf__{name}": float(value) for name, value in zip(bf_names, bf_vec)})
        row.update({f"cyc__{name}": float(value) for name, value in zip(cyc_names, cyc_vec)})
        row.update({f"ea__{name}": float(value) for name, value in zip(ea_names, ea_vec)})
        row.update({f"ea_raw__{name}": float(value)
                    for name, value in zip(raw_ea_names, raw_ea_vec)})
        row.update({f"ratio__{name}": float(value)
                    for name, value in zip(ratio_names, ratio_values)})
        rows.append({"window_start": start, "window_end": start + window, **row})
    return rows


def run_cv(frame: pd.DataFrame, feature_cols: list[str], labels: np.ndarray,
           groups: np.ndarray) -> tuple[dict, np.ndarray]:
    X = frame[feature_cols].to_numpy(dtype=float)
    model = RandomForestClassifier(n_estimators=600, random_state=20261229,
                                   class_weight="balanced_subsample", n_jobs=-1)
    pred = np.empty(len(labels), dtype=object)
    splitter = StratifiedGroupKFold(n_splits=5, shuffle=True, random_state=20261229)
    for train, test in splitter.split(X, labels, groups):
        model.fit(X[train], labels[train])
        pred[test] = model.predict(X[test])
    result = {
        "accuracy": float(accuracy_score(labels, pred)),
        "balanced_accuracy": float(balanced_accuracy_score(labels, pred)),
        "macro_f1": float(f1_score(labels, pred, average="macro")),
        "windows": len(labels),
    }
    return result, pred


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset_dir", type=Path)
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--window-ms", type=float, default=200.0)
    parser.add_argument("--step-ms", type=float, default=100.0)
    parser.add_argument("--trim-ms", type=float, default=50.0)
    args = parser.parse_args()
    root = args.dataset_dir.resolve()
    out_dir = (args.out or (root / "fingerprint_analysis_v2")).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    plan = json.loads((root / "plan.json").read_text(encoding="utf-8"))
    period_ms = float(plan["period_us"]) / 1000.0
    rows: list[dict] = []
    groups: list[str] = []
    labels: list[str] = []
    for workload_dir in sorted((root / "runs").iterdir()):
        if not workload_dir.is_dir():
            continue
        for run_dir in sorted(workload_dir.iterdir()):
            if not run_dir.is_dir():
                continue
            required = ("trace_busy.csv", "trace_cycle.csv", "trace_ea_level.csv")
            if not all((run_dir / name).is_file() for name in required):
                continue
            for row in load_run(run_dir, period_ms, args.trim_ms,
                                args.window_ms, args.step_ms):
                rows.append(row)
                groups.append(f"{workload_dir.name}/{run_dir.name}")
                labels.append(workload_dir.name)
    if not rows:
        parser.error("no valid three-counter windows found")
    frame = pd.DataFrame(rows)
    frame.insert(0, "run_id", groups)
    frame.insert(0, "workload", labels)
    frame.to_csv(out_dir / "window_features_v2.csv", index=False)
    groups_array = np.asarray(groups)
    labels_array = np.asarray(labels)
    busy_cols = [c for c in frame.columns if c.startswith("busy__")]
    bf_cols = [c for c in frame.columns if c.startswith("bf__")]
    cyc_cols = [c for c in frame.columns if c.startswith("cyc__")]
    ea_cols = [c for c in frame.columns if c.startswith(("ea__", "ea_raw__", "ratio__"))]
    variants = {
        "busy_only": busy_cols,
        "busy_fraction": busy_cols + bf_cols,
        "busy_cycle": busy_cols + bf_cols + cyc_cols,
        "all3": busy_cols + bf_cols + cyc_cols + ea_cols,
    }
    results = []
    for task, task_labels in [
        ("nine_class", labels_array),
        ("atomic_vs_rest", np.where(labels_array == "atomic_hist", "atomic", "rest")),
        ("idle_vs_active", np.where(labels_array == "idle", "idle", "active")),
    ]:
        for variant, cols in variants.items():
            result, pred = run_cv(frame, cols, task_labels, groups_array)
            result.update({"task": task, "variant": variant, "features": len(cols)})
            results.append(result)
            if task == "nine_class" and variant == "all3":
                class_labels = sorted(set(labels_array.tolist()))
                cm = confusion_matrix(labels_array, pred, labels=class_labels)
                pd.DataFrame(cm, index=class_labels, columns=class_labels).to_csv(
                    out_dir / "confusion_matrix_nine_class_all3.csv")
                report = classification_report(labels_array, pred, labels=class_labels,
                                               digits=4, zero_division=0)
                (out_dir / "classification_report_nine_class_all3.txt").write_text(
                    report, encoding="utf-8")
    result_frame = pd.DataFrame(results)
    result_frame.to_csv(out_dir / "variant_comparison.csv", index=False)
    summary = {
        "dataset": str(root), "windows": len(frame), "runs": len(set(groups)),
        "window_ms": args.window_ms, "step_ms": args.step_ms, "trim_ms": args.trim_ms,
        "results": results,
    }
    (out_dir / "results.json").write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n",
                                          encoding="utf-8")
    lines = [
        "TCC fingerprint v2: TCC_BUSY + TCC_CYCLE + TCC_EA_RDREQ_LEVEL",
        f"windows={len(frame)} runs={len(set(groups))}",
        "Task, variant, features, accuracy, balanced_accuracy, macro_f1",
    ]
    for r in results:
        lines.append(
            f"{r['task']}, {r['variant']}, {r['features']}, "
            f"{r['accuracy']:.6f}, {r['balanced_accuracy']:.6f}, {r['macro_f1']:.6f}")
    (out_dir / "report.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
