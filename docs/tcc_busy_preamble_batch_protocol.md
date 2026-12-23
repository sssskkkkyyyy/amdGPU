# TCC_BUSY preamble lane × window batch protocol

This batch measures the same one-hot/all-zero public-preamble protocol over:

- lanes: 1, 2, 4, 8, 16, 32
- slot windows: 2, 5, 10, 20, 50 ms

It is a 30-combination screening sweep (6 × 5), not a claim that every point will decode.

## Protocol held constant

- Receiver: separate `tcc_device_counter_probe --counters TCC_BUSY --fast-instances`; victim: separate HIP process.
- The one-hot/zero calibration preamble is public. Each lane is repeated 16 times with only that lane active, plus 16 all-zero slots per one run: `preamble_slots = (lanes + 1) * 16`. Payload is 64 slots with per-lane balanced random bits, generated with `random.SystemRandom()`.
- The decoder selects each lane's returned `VECTOR_SLOT` and threshold only from the preamble (with all other lanes idle) and scores the payload labels only after decoding.
- `ops_per_lane_dispatch=16384`; `dispatches_per_slot = 4 * window_ms` (2 ms → 8, 5 → 20, 10 → 40, 20 → 80, 50 → 200). This keeps the per-lane atomic rate constant at 65.536 M atomic/s; the per-slot dose scales with the window.
- Sampling interval is `min(1000, max(100, window_ms * 100))` us: 200 us at 2 ms, 500 us at 5 ms, and 1000 us at 10/20/50 ms. This gives enough samples for the short-window slot feature; the cadence is different from the earlier fixed-1-ms temporal runs.
- Timing gate is `min(5000, max(250, window_ms * 500))` us: 1000 us at 2 ms, 2500 us at 5 ms, 5000 us at 10/20/50 ms. Runs failing this gate are excluded by the runner and analyzer.
- Default screening is 4 target + 4 sham runs per combination (`--runs-per-group 4`); `--runs-per-group 8` doubles the measurements and is the confirmation setting.

## Commands

```bash
cd ~/zht/amdGPU/amdGPU
git pull --ff-only
python3 scripts/run_tcc_busy_preamble_batch.py --plan-only
```

The batch writes progress to the console and per-combination logs. Run it in the background:

```bash
nohup python3 -u scripts/run_tcc_busy_preamble_batch.py --device 0 \
  --runs-per-group 4 \
  --out results/tcc_busy_preamble_batch_01 \
  > results/tcc_busy_preamble_batch_01.console.log 2>&1 < /dev/null &
```

The batch reuses completed combinations and retries partial combinations with `--resume` up to `--max-attempts 2`. Re-running the same command resumes the sweep. The default scheduled measurement time is about 17.3 minutes; allow extra time for process startup, builds, timing retries, and plotting (roughly 35-45 minutes total).

## Outputs and definitions

Per combination: `combos/lanesNN_windowWWms/` with `plan.json`, `preamble_payload_analysis.txt`, `preamble_split_analysis.txt`, `preamble_payload_decoder.csv`, `run_quality.csv`, and the archive.

Batch root:

```text
batch_plan.json
batch_manifest.json
batch_summary.csv
batch_summary.json
fig_ber_heatmap.png
fig_bandwidth_heatmap.png
fig_goodput_heatmap.png
fig_ber_goodput_vs_window.png
fig_goodput_vs_ber.png
fig_overview.png
```

Definitions in the summary:

- raw payload bandwidth: `lanes / window_seconds`;
- preamble-amortized bandwidth: `lanes * payload_slots / ((preamble_slots + payload_slots) * window_seconds)`;
- strict target BER: aggregate bit errors / bit decisions over target runs with `selected_positions_bijective=True`;
- payload-only target goodput (primary, under the paper's synchronization assumption): `raw_payload_bps * (1 - strict target BER)`;
- calibration diagnostic: `amortized_bps = lanes * payload_slots / ((preamble_slots + payload_slots) * window_seconds)` and `calibration_overhead_fraction = 1 - payload_slots / (preamble_slots + payload_slots)`;
- all-target BER and symbol accuracy are also retained, including runs where position selection was not bijective;
- sham BER and sham symbol accuracy are retained as the random control.

## Synchronization and calibration assumption

The primary payload-only bandwidth and goodput treat slot synchronization and initial lane-position/threshold calibration as offline/known, following the usual paper convention that synchronization is assumed and not part of the payload measurement. The one-hot preamble is therefore not amortized into the main rate; its physical slot cost is still reported via `amortized_bps` and `calibration_overhead_fraction` so the assumption remains visible. This is a modeling assumption, not a hardware claim that the 528-slot 32-lane preamble is free. A physically low-overhead implementation would need a one-time calibration amortized over much longer payload bursts or a persistent calibrated allocation.

The batch summary uses only timing-valid decoded runs. Combinations with missing or invalid runs are shown as gaps in heatmaps and remain in `batch_summary.csv` with run/completion counts. The 1-lane case tests a single arbitrary target position; its result is a screening baseline, not a physical TCC identity claim.

## Replot from an existing summary

```bash
python3 scripts/plot_tcc_busy_preamble_batch.py results/tcc_busy_preamble_batch_01
# or replot without recomputing:
python3 scripts/plot_tcc_busy_preamble_batch.py results/tcc_busy_preamble_batch_01 \
  --summary-csv results/tcc_busy_preamble_batch_01/batch_summary.csv
```

The batch runner always generates `batch_summary.csv/json` using the standard-library `summarize_tcc_busy_preamble_batch.py`; it only attempts plotting if `numpy`, `pandas`, and `matplotlib` are installed. If the server lacks matplotlib, run:

```bash
python3 scripts/summarize_tcc_busy_preamble_batch.py results/tcc_busy_preamble_batch_01
```

Then transfer `batch_summary.csv` to a local machine with matplotlib/pandas and plot with `--summary-csv`. The plotting failure does not lose the batch data.
