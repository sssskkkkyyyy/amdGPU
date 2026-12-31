#!/usr/bin/env python3
"""Create publication-style figures for the TCC token-window experiments."""

from __future__ import annotations

import argparse
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from scipy.signal import find_peaks
from scipy.ndimage import uniform_filter1d


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DATA = ROOT.parent / "amd页表逆向" / "results"
OUT_DIR = ROOT / "figures" / "token_window"

BLUE = "#0072B2"
ORANGE = "#D55E00"
GREEN = "#009E73"
GREY = "#777777"
LIGHTGREY = "#B8B8B8"
RED = "#B22222"


def load_total_rate(dataset: Path, run: str):
    frame = pd.read_csv(dataset / "runs" / run / "trace_busy.csv")
    slots = [column for column in frame.columns if column.startswith("slot")]
    values = frame[slots].apply(pd.to_numeric, errors="coerce").fillna(0.0).to_numpy(float).sum(axis=1)
    timestamps = frame["epoch_ns"].to_numpy(dtype=np.int64)
    dt = float(np.median(np.diff(timestamps))) / 1e9
    rate = np.diff(values) / dt
    windows = pd.read_csv(dataset / "runs" / run / "token_windows.csv")
    return timestamps, rate, dt, windows


def steady_windows(windows: pd.DataFrame):
    return windows[(windows["phase"] == "decode") & (windows["window_index"] >= 3)]


def count_samples(dataset: Path):
    details = []
    for run_dir in sorted((dataset / "runs").iterdir()):
        frame = pd.read_csv(run_dir / "trace_busy.csv")
        slots = [column for column in frame.columns if column.startswith("slot")]
        values = frame[slots].apply(pd.to_numeric, errors="coerce").fillna(0.0).to_numpy(float).sum(axis=1)
        timestamps = frame["epoch_ns"].to_numpy(dtype=np.int64)
        dt_ms = float(np.median(np.diff(timestamps))) / 1e6
        windows = pd.read_csv(run_dir / "token_windows.csv")
        steady = steady_windows(windows)
        tm = timestamps[1:]
        ns = np.asarray([int(((tm >= row.start_epoch_ns) & (tm <= row.end_epoch_ns)).sum())
                         for _, row in steady.iterrows()])
        details.append({
            "run": run_dir.name, "dt_ms": dt_ms,
            "mean_samples": float(ns.mean()), "zero_fraction": float((ns == 0).mean()),
        })
    return pd.DataFrame(details)


def make_example(dataset: Path, out_path: Path):
    run = "r01"
    timestamps, rate, dt, windows = load_total_rate(dataset, run)
    t0 = int(windows["start_epoch_ns"].iloc[0])
    times_ms = (timestamps[1:] - t0) / 1e6
    rate_b = rate / 1e9
    prefill = windows.iloc[0]
    decode = windows[windows["phase"] == "decode"]
    prefill_end = float(prefill["end_epoch_ns"] - t0) / 1e6
    decode_start = float(decode["start_epoch_ns"].iloc[0] - t0) / 1e6
    decode_end = float(decode["end_epoch_ns"].iloc[-1] - t0) / 1e6

    fig, axes = plt.subplots(2, 1, figsize=(13, 8.2), gridspec_kw={"height_ratios": [0.9, 1.0]})
    ax = axes[0]
    ax.axvspan(0, prefill_end, color="#9ECAE1", alpha=0.45)
    ax.axvspan(decode_start, decode_end, color="#FDAE6B", alpha=0.22)
    ax.plot(times_ms, rate_b, color=BLUE, linewidth=0.75)
    ax.set_xlim(-5, 760)
    ax.set_ylim(-1, 52)
    ax.set_ylabel("TCC_BUSY rate ($10^9$ counts/s)")
    ax.set_xlabel("time since labelled prefill start (ms)")
    ax.set_title("a  Full recorded generation trace (formal run r01)", loc="left", fontweight="bold")
    ax.text(7, 46, "prefill", fontsize=9, color="#1F5A78")
    ax.text(350, 46, "decode plateau (127 windows)", ha="center", fontsize=9, color="#9A4E00")
    ax.text(0.985, 0.72, "steady decode mean ≈ 33 × 10$^9$/s\nidle floor ≈ 0.2 × 10$^9$/s",
            transform=ax.transAxes, ha="right", va="top", fontsize=10,
            bbox=dict(facecolor="white", edgecolor="none", alpha=0.85))

    ax = axes[1]
    x0, x1 = 100.0, 135.0
    sel = (times_ms >= x0) & (times_ms <= x1)
    zoom_windows = windows[
        ((windows["start_epoch_ns"] - t0) / 1e6 >= x0 - 6) &
        ((windows["start_epoch_ns"] - t0) / 1e6 <= x1 + 6)
    ]
    for i, (_, row) in enumerate(zoom_windows.iterrows()):
        a = float(row["start_epoch_ns"] - t0) / 1e6
        b = float(row["end_epoch_ns"] - t0) / 1e6
        ax.axvspan(a, b, color=("#BCE4C9" if i % 2 == 0 else "#E6F4EA"), alpha=0.65, zorder=0)
        ax.axvline(a, color=GREY, linewidth=0.8, linestyle="--", zorder=1)
    valleys = pd.read_csv(dataset / "token_window_analysis" / f"{run}_valleys.csv")
    vt = (valleys["valley_epoch_ns"].to_numpy() - t0) / 1e6
    vv = np.interp(vt, times_ms, rate_b)
    in_zoom = (vt >= x0) & (vt <= x1)
    ax.plot(times_ms[sel], rate_b[sel], color=BLUE, linewidth=1.6, zorder=3)
    ax.scatter(times_ms[sel], rate_b[sel], color=BLUE, s=9, zorder=4)
    ax.scatter(vt[in_zoom], vv[in_zoom], marker="v", color=RED, s=35, zorder=5,
               label="detected valley")
    ax.set_xlim(x0, x1)
    ax.set_ylim(12, 46)
    ax.set_ylabel("TCC_BUSY rate ($10^9$ counts/s)")
    ax.set_xlabel("time since labelled prefill start (ms)")
    ax.set_title("b  Zoom: one periodic valley per decode token", loc="left", fontweight="bold")
    from matplotlib.patches import Patch
    ax.legend(
        [Patch(facecolor="#BCE4C9", alpha=0.65), Patch(facecolor="#FDAE6B", alpha=0.22),
         plt.Line2D([], [], color=GREY, linestyle="--", label="_"),
         plt.Line2D([], [], marker="v", color=RED, linestyle="None")],
        ["ground-truth token window", "steady decode", "window start (ground truth)", "detected valley"],
        loc="upper center", bbox_to_anchor=(0.5, -0.24), frameon=False, fontsize=8.5, ncol=4,
    )
    fig.suptitle("Single-GPU Llama-3.2-3B Q8: TCC_BUSY exposes token timing", fontsize=15, y=0.995)
    fig.tight_layout(rect=(0, 0.06, 1, 0.985))
    fig.savefig(out_path, dpi=220, bbox_inches="tight")
    plt.close(fig)


def make_sampling(data_root: Path, out_path: Path):
    specs = [
        ("token_window_08_3b_single_gpu_1ms_t4_128", "3 counters\n1.0 ms", "#7F7F7F"),
        ("token_window_07_3b_single_gpu_500us_warmup", "3 counters\n0.5 ms", "#B5B5B5"),
        ("token_window_09_3b_single_gpu_busy_fast500us", "aggregate\n0.5 ms", GREEN),
        ("token_window_12_3b_single_gpu_busy_fast400us_10runs", "aggregate\n0.4 ms", BLUE),
    ]
    all_stats = []
    for dataset_name, label, color in specs:
        stats = count_samples(data_root / dataset_name)
        all_stats.append((label, color, stats))

    fig, axes = plt.subplots(1, 3, figsize=(15, 4.8))
    panel_titles = [
        "Actual median sample interval (ms)",
        "Mean samples per steady token window",
        "Steady windows with zero samples (%)",
    ]
    columns = ["dt_ms", "mean_samples", "zero_fraction"]
    for ax, title, column in zip(axes, panel_titles, columns):
        for i, (label, color, stats) in enumerate(all_stats):
            values = stats[column].to_numpy()
            if column == "zero_fraction":
                values = values * 100.0
            mean = values.mean()
            ax.bar(i, mean, color=color, width=0.64, zorder=2)
            jitter = np.linspace(-0.14, 0.14, len(values))
            ax.scatter(np.full(len(values), i) + jitter, values, color="black", s=16, zorder=3)
            top = max(float(values.max()), float(mean))
            if column == "zero_fraction":
                ax.text(i, top + 2.0, f"{mean:.1f}%", ha="center", va="bottom", fontsize=9)
            else:
                ax.text(i, top + max(float(values.max()), 0.1) * 0.04, f"{mean:.2f}",
                        ha="center", va="bottom", fontsize=9)
        ax.set_xticks(range(len(all_stats)))
        ax.set_xticklabels([item[0] for item in all_stats], fontsize=9)
        ax.set_title(title, fontsize=10.5)
        ax.grid(axis="y", alpha=0.25, zorder=0)
        ax.set_axisbelow(True)
        ax.set_ylim(bottom=0)
        ax.spines[["top", "right"]].set_visible(False)
    axes[0].set_ylabel("ms")
    axes[1].set_ylabel("samples")
    axes[2].set_ylabel("% of steady windows")
    fig.suptitle(
        "Solving the monitor bottleneck: aggregate one-counter output, not just a shorter nominal period",
        fontsize=14, y=1.02,
    )
    fig.tight_layout()
    fig.savefig(out_path, dpi=220, bbox_inches="tight")
    plt.close(fig)
    result = []
    for label, color, stats in all_stats:
        result.append({
            "mode": label.replace("\n", " / "),
            "runs": len(stats),
            "actual_dt_ms_range": [float(stats.dt_ms.min()), float(stats.dt_ms.max())],
            "mean_samples_per_window_range": [float(stats.mean_samples.min()), float(stats.mean_samples.max())],
            "zero_window_percent_mean": float(stats.zero_fraction.mean() * 100),
        })
    return result


def autocorrelation_for_run(dataset: Path, run: str):
    timestamps, rate, dt, _ = load_total_rate(dataset, run)
    p90 = float(np.percentile(rate, 90))
    median = float(np.median(rate))
    threshold = max(10.0 * median, 0.2 * p90)
    active = np.where(rate > threshold)[0]
    segment = rate[int(active[0]): int(active[-1]) + 1]
    centered = segment - segment.mean()
    lags = np.arange(1, 26)
    ac = np.asarray([np.corrcoef(centered[:-lag], centered[lag:])[0, 1] for lag in lags])
    return lags * dt * 1e3, np.nan_to_num(ac), dt


def make_periodicity(dataset: Path, out_path: Path):
    fig, axes = plt.subplots(1, 2, figsize=(14.5, 5.1), gridspec_kw={"width_ratios": [1.35, 1.0]})
    ax = axes[0]
    grid = np.linspace(0.5, 12.0, 500)
    curves = []
    colors = plt.cm.tab10(np.linspace(0, 1, 10))
    periods_gt = []
    for i, run_dir in enumerate(sorted((dataset / "runs").iterdir())):
        lags_ms, ac, dt = autocorrelation_for_run(dataset, run_dir.name)
        window = pd.read_csv(run_dir / "token_windows.csv")
        decode = window[window["phase"] == "decode"]
        periods_gt.append(float(np.median(np.diff(decode["start_epoch_ns"].to_numpy()))) / 1e6)
        curve = np.interp(grid, lags_ms, ac)
        curves.append(curve)
        ax.plot(lags_ms, ac, color=colors[i], linewidth=1.1, alpha=0.55,
                label=f"r{i + 1:02d}")
    mean_curve = np.mean(curves, axis=0)
    ax.plot(grid, mean_curve, color="black", linewidth=2.8, label="mean (10 runs)", zorder=5)
    ax.axvline(np.median(periods_gt), color=ORANGE, linestyle="--", linewidth=1.6,
               label=f"GT token period ≈ {np.median(periods_gt):.2f} ms")
    ax.set_xlim(0.5, 12.0)
    ax.set_ylim(-0.45, 0.95)
    ax.set_xlabel("autocorrelation lag (ms)")
    ax.set_ylabel("autocorrelation")
    ax.set_title("a  Token period is recovered in all 10 formal runs", loc="left", fontweight="bold")
    ax.grid(alpha=0.2)
    ax.legend(loc="upper right", ncol=2, fontsize=7.5, frameon=False)

    ax = axes[1]
    summary = pd.read_csv(dataset / "token_window_analysis" / "token_window_detection_summary.csv")
    runs = summary["run"].tolist()
    detected = summary["detected_valleys"].to_numpy()
    expected = summary["decoded_windows"].to_numpy()
    count_error = detected - expected
    bars = ax.bar(np.arange(len(runs)), count_error, color=[GREEN if x == 0 else ORANGE for x in count_error],
                  width=0.68)
    for i, value in enumerate(count_error):
        ax.text(i, max(value, 0) + 0.06, f"{value:+d}" if value else "0",
                ha="center", va="bottom", fontsize=9)
    ax.set_xticks(np.arange(len(runs)))
    ax.set_xticklabels([f"{run}\n{det}" for run, det in zip(runs, detected)], rotation=0, fontsize=9)
    ax.set_xlabel("run / detected decode windows")
    ax.set_ylim(-0.25, 2.15)
    ax.set_yticks([0, 1])
    ax.set_yticklabels(["exact", "+1 extra"])
    ax.set_ylabel("detected - ground-truth decode windows")
    ax.set_title("b  Token count per run (127 expected)", loc="left", fontweight="bold")
    ax.text(0.5, 0.97,
            f"mean precision = {summary.precision.mean():.4f}   mean recall = {summary.recall.mean():.4f}\n"
            f"mean F1 = {summary.f1.mean():.4f}   mean count error = {summary.count_error.mean():+.1f}\n"
            f"median boundary error = {summary.boundary_median_abs_us.median():.0f} µs",
            transform=ax.transAxes, ha="center", va="top", fontsize=9.5,
            bbox=dict(facecolor="white", edgecolor="#CCCCCC", boxstyle="round,pad=0.35"))
    ax.grid(axis="y", alpha=0.2)
    ax.set_axisbelow(True)
    ax.spines[["top", "right"]].set_visible(False)

    fig.suptitle("Blind TCC_BUSY token-window detector: periodicity and count accuracy",
                 fontsize=14, y=1.02)
    fig.tight_layout()
    fig.savefig(out_path, dpi=220, bbox_inches="tight")
    plt.close(fig)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-root", type=Path, default=DEFAULT_DATA)
    parser.add_argument("--out", type=Path, default=OUT_DIR)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    formal = args.data_root / "token_window_12_3b_single_gpu_busy_fast400us_10runs"
    make_example(formal, args.out / "fig01_trace_and_detection_example.png")
    stats = make_sampling(args.data_root, args.out / "fig02_sampling_density.png")
    make_periodicity(formal, args.out / "fig03_periodicity_and_detection.png")
    import json
    (args.out / "figure_data_summary.json").write_text(json.dumps(stats, indent=2) + "\n", encoding="utf-8")
    print("saved:")
    for path in sorted(args.out.glob("*.png")):
        print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
