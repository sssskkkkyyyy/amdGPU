#!/usr/bin/env python3
"""Summarize and plot the TCC_BUSY lane-count x window preamble sweep."""

from __future__ import annotations

import argparse
import csv
import json
import math
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd


def read_json(path: Path) -> dict | None:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def read_csv(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    with path.open(newline="", encoding="utf-8") as stream:
        return list(csv.DictReader(stream))


def truthy(value: object) -> bool:
    return str(value).strip().lower() in ("true", "1", "yes")


def number(value: object) -> float | None:
    try:
        if value is None or value == "":
            return None
        result = float(value)
        return result if math.isfinite(result) else None
    except (TypeError, ValueError):
        return None


def sum_row_metrics(rows: list[dict]) -> dict:
    bit_errors = bit_decisions = 0.0
    symbol_errors = symbol_decisions = 0.0
    items = []
    for row in rows:
        lanes = int(row.get("lanes", 0))
        row_bit_errors = 0.0
        row_bit_decisions = 0.0
        for lane in range(lanes):
            slots = number(row.get(f"lane{lane}_payload_slots"))
            if not slots:
                continue
            errors = number(row.get(f"lane{lane}_payload_errors"))
            if errors is None:
                ber = number(row.get(f"lane{lane}_payload_BER"))
                if ber is None:
                    continue
                errors = ber * slots
            row_bit_errors += errors
            row_bit_decisions += slots
        symbol_slots = number(row.get("payload_symbol_slots"))
        if symbol_slots:
            symbol_err = number(row.get("payload_symbol_errors"))
            if symbol_err is None:
                accuracy = number(row.get("payload_symbol_accuracy"))
                if accuracy is not None:
                    symbol_err = (1.0 - accuracy) * symbol_slots
            if symbol_err is not None:
                symbol_errors += symbol_err
                symbol_decisions += symbol_slots
        bit_errors += row_bit_errors
        bit_decisions += row_bit_decisions
        items.append((row_bit_errors, row_bit_decisions, symbol_err or 0.0,
                      symbol_slots or 0.0))
    return {
        "bit_errors": bit_errors, "bit_decisions": bit_decisions,
        "bit_BER": bit_errors / bit_decisions if bit_decisions else None,
        "symbol_errors": symbol_errors,
        "symbol_decisions": symbol_decisions,
        "symbol_accuracy": (1.0 - symbol_errors / symbol_decisions
                            if symbol_decisions else None),
    }


def combo_summary(combo_dir: Path, plan: dict) -> dict:
    plan_path = combo_dir / "plan.json"
    if plan is None:
        plan = read_json(plan_path) or {}
    lanes = int(plan.get("lanes", 0) or 0)
    window_ms = int(plan.get("slot_ms", 0) or 0)
    preamble_slots = int(plan.get("preamble_slots", 0) or 0)
    payload_slots = int(plan.get("payload_slots", 0) or 0)
    rows = read_csv(combo_dir / "preamble_payload_decoder.csv")
    target_rows = [row for row in rows if row.get("group") == "target"]
    sham_rows = [row for row in rows if row.get("group") == "sham"]
    bijective_rows = [row for row in target_rows
                      if truthy(row.get("selected_positions_bijective")) or
                      truthy(row.get("positions_bijective"))]
    strict = sum_row_metrics(bijective_rows)
    all_target = sum_row_metrics(target_rows)
    sham = sum_row_metrics(sham_rows)
    quality = read_csv(combo_dir / "run_quality.csv")
    expected_runs = int(plan.get("runs_per_group", 0) or 0)
    window_s = window_ms / 1000.0 if window_ms else None
    raw_bps = lanes / window_s if window_s else None
    amortized_bps = (lanes * payload_slots /
                     ((preamble_slots + payload_slots) * window_s)
                     if window_s and preamble_slots + payload_slots else None)
    goodput_bps = (amortized_bps * (1.0 - strict["bit_BER"])
                   if amortized_bps is not None and strict["bit_BER"] is not None
                   else None)
    raw_goodput_bps = (raw_bps * (1.0 - strict["bit_BER"])
                       if raw_bps is not None and strict["bit_BER"] is not None
                       else None)
    calibration_overhead_fraction = (
        1.0 - payload_slots / (preamble_slots + payload_slots)
        if preamble_slots + payload_slots else None)
    return {
        "combo_id": combo_dir.name,
        "lanes": lanes,
        "window_ms": window_ms,
        "period_us": plan.get("counter_period_us"),
        "preamble_design": plan.get("preamble_design", ""),
        "preamble_slots": preamble_slots,
        "payload_slots": payload_slots,
        "runs_per_group_expected": expected_runs,
        "target_decoded_runs": len(target_rows),
        "target_bijective_runs": len(bijective_rows),
        "sham_decoded_runs": len(sham_rows),
        "timing_valid_runs": sum(truthy(row.get("timing_valid")) for row in quality),
        "quality_rows": len(quality),
        "complete": (combo_dir / "complete.json").is_file(),
        "target_bit_errors_strict": strict["bit_errors"],
        "target_bit_decisions_strict": strict["bit_decisions"],
        "target_bit_BER_strict": strict["bit_BER"],
        "target_symbol_decisions_strict": strict["symbol_decisions"],
        "target_symbol_errors_strict": strict["symbol_errors"],
        "target_symbol_accuracy_strict": strict["symbol_accuracy"],
        "target_bit_errors_all": all_target["bit_errors"],
        "target_bit_decisions_all": all_target["bit_decisions"],
        "target_bit_BER_all": all_target["bit_BER"],
        "target_symbol_accuracy_all": all_target["symbol_accuracy"],
        "sham_bit_BER": sham["bit_BER"],
        "sham_symbol_accuracy": sham["symbol_accuracy"],
        "raw_payload_bps": raw_bps,
        "amortized_bps": amortized_bps,
        "target_goodput_bps": goodput_bps,
        "target_raw_goodput_bps": raw_goodput_bps,
        "calibration_overhead_fraction": calibration_overhead_fraction,
        "status": "complete" if (combo_dir / "complete.json").is_file() else "partial",
    }


def build_summary(root: Path) -> pd.DataFrame:
    manifest = read_json(root / "batch_manifest.json") or {}
    batch_plan = read_json(root / "batch_plan.json") or {}
    result_map = {item["combo_id"]: item for item in manifest.get("results", [])}
    rows = []
    for combo in batch_plan.get("combos", []):
        combo_id = combo["combo_id"]
        combo_dir = root / "combos" / combo_id
        if not combo_dir.is_dir():
            # Preserve missing combinations so heatmaps have explicit gaps.
            rows.append({
                "combo_id": combo_id, "lanes": combo["lanes"],
                "window_ms": combo["window_ms"], "period_us": combo["period_us"],
                "preamble_design": "one_hot_zero",
                "preamble_slots": combo["preamble_slots"],
                "payload_slots": combo["payload_slots"],
                "runs_per_group_expected": combo["runs_per_group"],
                "target_decoded_runs": 0, "target_bijective_runs": 0,
                "sham_decoded_runs": 0, "timing_valid_runs": 0,
                "quality_rows": 0, "complete": False,
                "status": "missing",
            })
            continue
        rows.append(combo_summary(combo_dir, combo.get("plan")))
    frame = pd.DataFrame(rows)
    frame.sort_values(["lanes", "window_ms"], inplace=True)
    return frame


def annotate_heatmap(ax, frame: pd.DataFrame, field: str, title: str,
                     formatter, cmap: str, vmin: float, vmax: float) -> None:
    pivot = frame.pivot(index="lanes", columns="window_ms", values=field)
    pivot = pivot.sort_index(axis=0).sort_index(axis=1)
    data = pivot.to_numpy(dtype=float)
    masked = np.ma.masked_invalid(data)
    image = ax.imshow(masked, aspect="auto", origin="lower", cmap=cmap,
                      vmin=vmin, vmax=vmax)
    ax.set_xticks(range(pivot.shape[1]), [f"{int(value)} ms" for value in pivot.columns])
    ax.set_yticks(range(pivot.shape[0]), [str(int(value)) for value in pivot.index])
    ax.set_xlabel("slot window")
    ax.set_ylabel("parallel lanes")
    ax.set_title(title)
    for row in range(data.shape[0]):
        for column in range(data.shape[1]):
            value = data[row, column]
            text = "—" if not math.isfinite(value) else formatter(value)
            color = "white" if math.isfinite(value) and value > (vmin + vmax) * 0.6 else "black"
            ax.text(column, row, text, ha="center", va="center", fontsize=8, color=color)
    plt.colorbar(image, ax=ax, fraction=0.046, pad=0.04)


def make_plots(frame: pd.DataFrame, out_dir: Path) -> list[Path]:
    files = []
    frame = frame.copy()
    for field in ("target_bit_BER_strict", "target_symbol_accuracy_strict",
                  "sham_bit_BER", "target_goodput_bps", "target_raw_goodput_bps",
                  "raw_payload_bps", "amortized_bps", "window_ms", "lanes"):
        if field in frame.columns:
            frame[field] = pd.to_numeric(frame[field], errors="coerce")
        else:
            frame[field] = float("nan")
    if not len(frame):
        return files
    ber = frame["target_bit_BER_strict"].dropna()
    ber_max = float(max(0.1, min(0.5, ber.max()))) if len(ber) else 0.5
    goodput_max = frame["target_raw_goodput_bps"].dropna()
    goodput_max = max(1.0, float(goodput_max.max())) if len(goodput_max) else 1.0
    raw_max = frame["raw_payload_bps"].dropna()
    raw_max = float(raw_max.max()) if len(raw_max) else 1.0
    amortized_max = frame["amortized_bps"].dropna()
    amortized_max = float(amortized_max.max()) if len(amortized_max) else 1.0
    lane_order = sorted(frame["lanes"].dropna().astype(int).unique())
    windows = sorted(frame["window_ms"].dropna().astype(int).unique())

    fig, ax = plt.subplots(figsize=(7.5, 5.2))
    annotate_heatmap(ax, frame, "target_bit_BER_strict",
                     "TCC_BUSY target bit BER (bijective runs)",
                     lambda value: f"{value:.2%}", "viridis", 0.0, ber_max)
    fig.suptitle("Strict BER uses only target runs with positions_bijective=True", fontsize=9)
    fig.tight_layout()
    path = out_dir / "fig_ber_heatmap.png"
    fig.savefig(path, dpi=180, bbox_inches="tight")
    plt.close(fig)
    files.append(path)

    fig, axes = plt.subplots(1, 2, figsize=(13.5, 5.2))
    annotate_heatmap(axes[0], frame, "raw_payload_bps",
                     "Raw payload bandwidth (lanes / window)",
                     lambda value: f"{value:,.0f}", "Blues", 0.0, raw_max)
    annotate_heatmap(axes[1], frame, "target_raw_goodput_bps",
                     "Payload-only goodput (calibration = fixed setup cost, excluded)",
                     lambda value: f"{value:,.0f}", "Blues", 0.0, goodput_max)
    fig.suptitle("TCC_BUSY: raw payload vs payload-only goodput (calibration excluded by assumption)", fontsize=11)
    fig.tight_layout()
    path = out_dir / "fig_bandwidth_heatmap.png"
    fig.savefig(path, dpi=180, bbox_inches="tight")
    plt.close(fig)
    files.append(path)

    fig, ax = plt.subplots(figsize=(7.5, 5.2))
    annotate_heatmap(ax, frame, "target_raw_goodput_bps",
                     "Payload-only goodput (strict bit BER; calibration excluded)",
                     lambda value: f"{value:,.0f}", "magma", 0.0, goodput_max)
    fig.tight_layout()
    path = out_dir / "fig_goodput_heatmap.png"
    fig.savefig(path, dpi=180, bbox_inches="tight")
    plt.close(fig)
    files.append(path)

    fig, axes = plt.subplots(1, 2, figsize=(13.5, 5.2))
    for lanes in lane_order:
        subset = frame[frame["lanes"] == lanes].sort_values("window_ms")
        axes[0].plot(subset["window_ms"], subset["target_bit_BER_strict"] * 100,
                     marker="o", label=f"{lanes} lane" + ("s" if lanes > 1 else ""))
        axes[1].plot(subset["window_ms"], subset["target_raw_goodput_bps"] / 1000.0,
                     marker="o", label=f"{lanes} lane" + ("s" if lanes > 1 else ""))
    axes[0].set_xlabel("slot window (ms)")
    axes[0].set_ylabel("strict target bit BER (%)")
    axes[0].set_title("BER vs window")
    axes[0].grid(True, alpha=0.3)
    axes[1].set_xlabel("slot window (ms)")
    axes[1].set_ylabel("payload-only goodput (kbit/s)")
    axes[1].set_title("Payload-only goodput vs window")
    axes[1].grid(True, alpha=0.3)
    for axis in axes:
        axis.set_xticks(windows)
        axis.legend(fontsize=7)
    fig.tight_layout()
    path = out_dir / "fig_ber_goodput_vs_window.png"
    fig.savefig(path, dpi=180, bbox_inches="tight")
    plt.close(fig)
    files.append(path)

    fig, ax = plt.subplots(figsize=(8.5, 6.0))
    scatter = frame.dropna(subset=["target_raw_goodput_bps", "target_bit_BER_strict"])
    ax.scatter(scatter["target_raw_goodput_bps"], scatter["target_bit_BER_strict"] * 100,
               c=np.log2(scatter["lanes"].astype(float)), cmap="plasma",
               s=65, edgecolors="black", linewidths=0.4)
    for _, row in scatter.iterrows():
        ax.annotate(f"{int(row['lanes'])}L/{int(row['window_ms'])}ms",
                    (row["target_raw_goodput_bps"], row["target_bit_BER_strict"] * 100),
                    fontsize=7, alpha=0.8)
    ax.set_xlabel("payload-only goodput (bit/s)")
    ax.set_ylabel("strict target bit BER (%)")
    ax.set_title("Bandwidth vs BER (labels = lanes / window)")
    ax.grid(True, alpha=0.3)
    fig.tight_layout()
    path = out_dir / "fig_goodput_vs_ber.png"
    fig.savefig(path, dpi=180, bbox_inches="tight")
    plt.close(fig)
    files.append(path)

    fig, axes = plt.subplots(2, 2, figsize=(14.0, 10.0))
    annotate_heatmap(axes[0, 0], frame, "target_bit_BER_strict",
                     "Strict target bit BER", lambda value: f"{value:.2%}",
                     "viridis", 0.0, ber_max)
    annotate_heatmap(axes[0, 1], frame, "raw_payload_bps",
                     "Raw payload bit/s", lambda value: f"{value:,.0f}",
                     "Blues", 0.0, raw_max)
    annotate_heatmap(axes[1, 0], frame, "target_raw_goodput_bps",
                     "Payload-only goodput bit/s (calibration excluded)", lambda value: f"{value:,.0f}",
                     "magma", 0.0, goodput_max)
    for lanes in lane_order:
        subset = frame[frame["lanes"] == lanes].sort_values("window_ms")
        axes[1, 1].plot(subset["window_ms"], subset["target_bit_BER_strict"] * 100,
                        marker="o", label=f"{lanes} L")
    axes[1, 1].set_xlabel("slot window (ms)")
    axes[1, 1].set_ylabel("strict bit BER (%)")
    axes[1, 1].set_title("BER vs window")
    axes[1, 1].set_xticks(windows)
    axes[1, 1].grid(True, alpha=0.3)
    axes[1, 1].legend(fontsize=7)
    fig.suptitle("TCC_BUSY: payload-only rates; calibration treated as fixed setup cost", fontsize=12)
    fig.tight_layout()
    path = out_dir / "fig_overview.png"
    fig.savefig(path, dpi=170, bbox_inches="tight")
    plt.close(fig)
    files.append(path)
    return files


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("batch_dir", type=Path)
    parser.add_argument("--summary-csv", type=Path, default=None,
                        help="optional already-computed batch_summary.csv for plotting only")
    args = parser.parse_args()
    root = args.batch_dir.resolve()
    if not root.is_dir():
        parser.error(f"batch directory does not exist: {root}")
    if args.summary_csv is not None:
        frame = pd.read_csv(args.summary_csv)
    else:
        plan = read_json(root / "batch_plan.json")
        if plan is None:
            parser.error(f"missing {root / 'batch_plan.json'}")
        frame = build_summary(root)
        frame.to_csv(root / "batch_summary.csv", index=False)
        (root / "batch_summary.json").write_text(
            json.dumps(frame.to_dict(orient="records"), indent=2, sort_keys=True) + "\n",
            encoding="utf-8")
    files = make_plots(frame, root)
    print("\n".join(str(path) for path in files))
    print(root / "batch_summary.csv")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
