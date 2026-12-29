#!/usr/bin/env python3
"""Train a baseline classifier on labeled TCC_BUSY workload-fingerprint traces."""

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


SLOTS = [f"slot{i}" for i in range(32)]


def safe_autocorr(x: np.ndarray, lag: int) -> float:
    if len(x) <= lag:
        return 0.0
    a = x[:-lag]
    b = x[lag:]
    if np.std(a) < 1e-12 or np.std(b) < 1e-12:
        return 0.0
    return float(np.corrcoef(a, b)[0, 1])


def gini(values: np.ndarray) -> float:
    values = np.sort(np.maximum(values, 0.0))
    total = values.sum()
    if total <= 0 or len(values) == 0:
        return 0.0
    n = len(values)
    return float((2 * np.sum((np.arange(1, n + 1)) * values) / (n * total)) - (n + 1) / n)


def feature_vector(channels: np.ndarray) -> tuple[np.ndarray, list[str]]:
    """Window features invariant to a permutation of the 32 channel indices."""
    x = np.maximum(channels, 0.0)
    total = x.sum(axis=1)
    means = x.mean(axis=0)
    sorted_means = np.sort(means)
    total_mean = float(total.mean())
    total_std = float(total.std())
    total_scale = float(np.mean(total))
    eps = 1e-9
    p = means / (means.sum() + eps)
    entropy = float(-np.sum(p * np.log(p + eps)))
    corr_eigs = np.zeros(4)
    if x.shape[1] > 1 and x.shape[0] > 2:
        centered = x - x.mean(axis=0, keepdims=True)
        std = centered.std(axis=0)
        good = std > 1e-9
        if good.sum() >= 2:
            corr = np.corrcoef(centered[:, good], rowvar=False)
            corr = np.nan_to_num(corr)
            eig = np.sort(np.maximum(np.linalg.eigvalsh(corr), 0.0))[::-1]
            eig = eig / (eig.sum() + eps)
            corr_eigs[: min(4, len(eig))] = eig[:4]
    spectrum = np.abs(np.fft.rfft(total - total.mean())) ** 2
    spec_sum = float(spectrum.sum())
    if spec_sum > 0 and len(spectrum) > 1:
        q = spectrum / spec_sum
        spectral_entropy = float(-np.sum(q * np.log(q + eps)))
        spectral_peak = float(np.argmax(spectrum[1:]) + 1)
    else:
        spectral_entropy = 0.0
        spectral_peak = 0.0
    names = [
        "total_mean", "total_std", "total_cv", "total_q10", "total_q50", "total_q90",
        "total_zero_frac", "channel_mean", "channel_cv", "channel_entropy",
        "effective_channels", "gini", "top1_share", "top4_share", "top8_share",
        "top16_share", "active_channels", "autocorr1", "autocorr2", "autocorr5",
        "autocorr10", "spectral_entropy", "spectral_peak", "corr_eig1", "corr_eig2",
        "corr_eig3", "corr_eig4",
    ]
    values = [
        total_mean, total_std, total_std / (total_scale + eps),
        float(np.quantile(total, 0.1)), float(np.quantile(total, 0.5)),
        float(np.quantile(total, 0.9)), float(np.mean(total <= eps)),
        float(means.mean()), float(means.std() / (means.mean() + eps)),
        entropy, float(np.exp(entropy)), gini(means),
        float(sorted_means[-1] / (means.sum() + eps)),
        float(sorted_means[-4:].sum() / (means.sum() + eps)),
        float(sorted_means[-8:].sum() / (means.sum() + eps)),
        float(sorted_means[-16:].sum() / (means.sum() + eps)),
        float(np.mean(means > 0.1 * max(float(means.max()), eps))),
        safe_autocorr(total, 1), safe_autocorr(total, 2),
        safe_autocorr(total, 5), safe_autocorr(total, 10),
        spectral_entropy, spectral_peak,
        float(corr_eigs[0]), float(corr_eigs[1]), float(corr_eigs[2]),
        float(corr_eigs[3]),
    ]
    return np.asarray(values, dtype=float), names


def load_run(trace_path: Path, period_ms: float, trim_ms: float,
             window_ms: float, step_ms: float) -> list[tuple[np.ndarray, int, int]]:
    frame = pd.read_csv(trace_path)
    if not set(SLOTS).issubset(frame.columns):
        raise ValueError(f"trace lacks slot columns: {trace_path}")
    values = frame[SLOTS].apply(pd.to_numeric, errors="coerce").interpolate().bfill().ffill()
    matrix = np.nan_to_num(values.to_numpy(dtype=float), nan=0.0)
    if len(matrix) < 3:
        return []
    dt = float(np.median(np.diff(frame["epoch_ns"].to_numpy(dtype=np.int64)))) / 1e9
    if not np.isfinite(dt) or dt <= 0:
        dt = period_ms / 1000.0
    delta = np.diff(matrix, axis=0)
    delta[delta < 0] = 0.0
    rates = delta / dt
    trim = int(round(trim_ms / period_ms))
    if trim:
        rates = rates[trim:-trim] if len(rates) > 2 * trim else rates
    window = int(round(window_ms / period_ms))
    step = max(1, int(round(step_ms / period_ms)))
    if len(rates) < window:
        return []
    windows = []
    for start in range(0, len(rates) - window + 1, step):
        chunk = rates[start:start + window]
        windows.append((chunk, start, start + window))
    return windows


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset_dir", type=Path)
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--window-ms", type=float, default=200.0)
    parser.add_argument("--step-ms", type=float, default=100.0)
    parser.add_argument("--trim-ms", type=float, default=50.0)
    parser.add_argument("--folds", type=int, default=5)
    args = parser.parse_args()
    root = args.dataset_dir.resolve()
    out_dir = (args.out or (root / "fingerprint_analysis")).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    plan = json.loads((root / "plan.json").read_text(encoding="utf-8"))
    period_ms = float(plan["period_us"]) / 1000.0
    runs = []
    for workload_dir in sorted((root / "runs").iterdir()):
        if not workload_dir.is_dir():
            continue
        for run_dir in sorted(workload_dir.iterdir()):
            trace = run_dir / "trace.csv"
            complete = run_dir / "complete.json"
            if trace.is_file() and complete.is_file():
                runs.append((workload_dir.name, run_dir.name, trace))
    if not runs:
        parser.error(f"no completed trace.csv runs under {root / 'runs'}")
    rows = []
    feature_names = None
    for workload, run_id, trace in runs:
        windows = load_run(trace, period_ms, args.trim_ms, args.window_ms, args.step_ms)
        for chunk, start, end in windows:
            vector, feature_names = feature_vector(chunk)
            rows.append({
                "workload": workload, "run_id": f"{workload}/{run_id}",
                "window_start": start, "window_end": end,
                **{name: float(value) for name, value in zip(feature_names, vector)},
            })
    if not rows:
        parser.error("traces produced no valid analysis windows")
    frame = pd.DataFrame(rows)
    frame.to_csv(out_dir / "window_features.csv", index=False)
    groups = frame["run_id"].to_numpy()
    y = frame["workload"].to_numpy()
    X = frame[feature_names].to_numpy(dtype=float)
    groups_per_class = [len(set(frame.loc[y == label, "run_id"])) for label in np.unique(y)]
    folds = max(2, min(args.folds, min(groups_per_class)))
    splitter = StratifiedGroupKFold(n_splits=folds, shuffle=True, random_state=20261229)
    oof = np.empty(len(frame), dtype=object)
    model = RandomForestClassifier(n_estimators=500, random_state=20261229,
                                   class_weight="balanced_subsample", n_jobs=-1)
    for train, test in splitter.split(X, y, groups):
        model.fit(X[train], y[train])
        oof[test] = model.predict(X[test])
    accuracy = float(accuracy_score(y, oof))
    balanced_accuracy = float(balanced_accuracy_score(y, oof))
    macro_f1 = float(f1_score(y, oof, average="macro"))
    labels = sorted(np.unique(y).tolist())
    report = classification_report(y, oof, labels=labels, digits=4, zero_division=0)
    confusion = confusion_matrix(y, oof, labels=labels)
    pd.DataFrame(confusion, index=labels, columns=labels).to_csv(
        out_dir / "confusion_matrix.csv")
    # Run-level majority vote from out-of-fold window predictions.
    run_votes: dict[str, list[str]] = {}
    for run_id, prediction in zip(frame["run_id"], oof):
        run_votes.setdefault(run_id, []).append(prediction)
    run_rows = []
    for run_id, votes in run_votes.items():
        true_label = run_id.split("/", 1)[0]
        predicted = max(set(votes), key=votes.count)
        run_rows.append({"run_id": run_id, "true": true_label, "predicted": predicted})
    run_frame = pd.DataFrame(run_rows)
    run_frame.to_csv(out_dir / "run_predictions.csv", index=False)
    run_accuracy = float(np.mean(run_frame["true"] == run_frame["predicted"]))
    run_balanced_accuracy = float(balanced_accuracy_score(run_frame["true"], run_frame["predicted"]))
    model.fit(X, y)
    importance = pd.DataFrame({"feature": feature_names, "importance": model.feature_importances_})
    importance.sort_values("importance", ascending=False).to_csv(
        out_dir / "feature_importance.csv", index=False)
    summary = {
        "dataset": str(root), "completed_runs": len(runs), "classes": labels,
        "window_ms": args.window_ms, "step_ms": args.step_ms, "trim_ms": args.trim_ms,
        "folds": folds, "windows": len(frame), "window_accuracy": accuracy,
        "window_balanced_accuracy": balanced_accuracy, "window_macro_f1": macro_f1,
        "run_accuracy": run_accuracy, "run_balanced_accuracy": run_balanced_accuracy,
        "runs_evaluated": len(run_frame),
    }
    (out_dir / "results.json").write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n",
                                          encoding="utf-8")
    text = [
        "TCC_BUSY workload fingerprint baseline (RandomForest, StratifiedGroupKFold)",
        json.dumps(summary, indent=2, sort_keys=True),
        "", "Classification report (out-of-fold windows):", report,
        "Confusion matrix (rows=true, columns=predicted):",
        "labels: " + ", ".join(labels),
        np.array2string(confusion),
        "", "Top feature importances:",
        importance.sort_values("importance", ascending=False).head(20).to_string(index=False),
    ]
    (out_dir / "report.txt").write_text("\n".join(text) + "\n", encoding="utf-8")
    print("\n".join(text[:30]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
