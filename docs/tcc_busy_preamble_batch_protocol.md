# TCC_BUSY low-overhead calibration and lane × window batch

This batch sweeps:

- lanes: 1, 2, 4, 8, 16, 32
- slot windows: 2, 5, 10, 20, 50 ms

It is a 30-combination screening sweep (6 × 5), not a claim that every point will decode.

## Recommended protocol: simultaneous coded calibration + long payload

The older per-lane one-hot calibration is accurate but wasteful: 32 lanes need
`(32 + 1) × 16 = 528` calibration slots for only 64 payload slots.  The new
`coded_hadamard32` protocol calibrates all lanes at once:

- 32 public balanced binary codes of length 32.  Codes 1..31 are the nonzero
  Sylvester-Hadamard rows; the 32nd is a balanced weight-16 code with maximum
  absolute correlation 8 against those rows.
- In calibration slot `t`, lane `l` is active exactly when code `l` has bit 1 in
  column `t`.  Each lane is active in 16 calibration slots and idle in 16, so the
  receiver fits each lane's threshold and position from 32 slots once, not from
  16 repeats of every one-hot symbol.
- For each returned `VECTOR_SLOT`, the analyzer correlates its calibration
  feature vector with all lane codes.  A maximum-weight Hungarian assignment
  maps lanes to returned positions; threshold is the midpoint between the mean
  high and mean low features.  `mapping_min_margin` is the smallest assigned
  score minus the best competing lane/position score; only positive-margin runs
  count as `selected_positions_bijective=True`.
- After calibration the victim sends a long held-out payload, default 1024
  slots with independently balanced random bits per lane.  Payload labels are
  not used for mapping or threshold fitting.

For 32 lanes and 1024 payload slots, total actual slots are
`32 + 1024 = 1056`.  The calibration overhead actually paid is
`32 / 1056 = 3.03%`, not omitted.  At a 10 ms window the raw payload rate is
3200 bit/s and the calibration-amortized rate is
`32 × 1024 / (1056 × 0.01) = 3103 bit/s`; after strict BER the goodput is about
3.08 kbit/s for the currently observed 0.61% BER.  The coded scheme is pending a
GPU validation run; the first run to check is 32 lanes at 10 ms.

## Held constant

- Receiver: separate `tcc_device_counter_probe --counters TCC_BUSY --fast-instances`; victim: separate HIP process.
- `ops_per_lane_dispatch=16384`; `dispatches_per_slot = 4 * window_ms` (2 ms → 8, 5 → 20, 10 → 40, 20 → 80, 50 → 200).  Per-lane atomic rate is 65.536 M atomic/s; per-slot dose scales with the window.
- Sampling interval is `min(1000, max(100, window_ms * 100))` us: 200 us at 2 ms, 500 us at 5 ms, 1000 us at 10/20/50 ms.
- Timing gate is `min(5000, max(250, window_ms * 500))` us: 1000 us at 2 ms, 2500 us at 5 ms, 5000 us at 10/20/50 ms.
- Default screening is 4 target + 4 sham runs per combination (`--runs-per-group 4`).

## Commands

```bash
cd ~/zht/amdGPU/amdGPU
git pull --ff-only

# Print the coded batch plan (30 combinations, 32 calibration + 1024 payload slots).
python3 scripts/run_tcc_busy_preamble_batch.py \
  --preamble-design coded_hadamard32 --payload-slots 1024 --plan-only

# Run the complete coded sweep in the background.
nohup python3 -u scripts/run_tcc_busy_preamble_batch.py \
  --preamble-design coded_hadamard32 --payload-slots 1024 \
  --device 0 --runs-per-group 4 \
  --out results/tcc_busy_coded_batch_01 \
  > results/tcc_busy_coded_batch_01.console.log 2>&1 < /dev/null &
```

The batch reuses completed combinations and retries partial combinations with
`--resume` up to `--max-attempts 2`.  Re-running the same command resumes the
sweep.  Coded 4+4 scheduled measurement time is about 73.5 minutes for all 30
combinations; allow extra time for builds, process startup, timing retries, and
summary generation (roughly 90 minutes total).  `--runs-per-group 8` increases
the number of independent runs and time further.  A quick single-point validation
is the 32-lane 10 ms combination with `--lanes 32 --windows-ms 10`.

### Adaptive repair mode

The coded protocol is reliable for 8/20 ms and 32/20 ms, but the first full
4-lane coded analysis showed wrong position assignments (payload oracle checks
confirmed the errors), and 16-lane target runs hit victim slot overruns.  Use
`--preamble-design adaptive` as the current repair:

- lane counts 1/2/4: short one-hot, 16 repeats per lane -> 32/48/80 calibration slots;
- lane counts 8/16/32: coded_hadamard32 -> 32 calibration slots;
- `--high-lane-payload-slots 512` uses 512 payload slots for lanes >= 16, reducing
  the number of slots that can hit the victim timing gate; low lanes use 1024.

For the 20 ms repair sweep use:

```bash
python3 scripts/run_tcc_busy_preamble_batch.py --preamble-design adaptive \
  --payload-slots 1024 --high-lane-payload-slots 512 \
  --lanes 1,2,4,8,16,32 --windows-ms 20 \
  --device 0 --runs-per-group 4 \
  --out results/tcc_busy_adaptive_20ms_01
```

Actual per-combination overheads are 3.03% (1), 4.48% (2), 7.25% (4), 3.03% (8),
5.88% (16), and 5.88% (32); every value is taken from the real calibration/payload
slot counts and remains in the summary.

The older one-hot protocol is still available with
`--preamble-design one_hot_zero` (previously default, payload 64).  It was the
source of the earlier `tcc_busy_preamble_batch_01` results and is not directly
comparable to coded results.  Always read `preamble_design`, `preamble_slots`,
`payload_slots` from each `plan.json`.

## Outputs and definitions

Per combination: `combos/lanesNN_windowWWms/` with `plan.json`,
`preamble_payload_analysis.txt`, `preamble_split_analysis.txt`,
`preamble_payload_decoder.csv`, `run_quality.csv`, and the archive.  In coded
mode the split file is a placeholder; the long payload is the held-out test.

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
- calibration-amortized bandwidth: `lanes * payload_slots / ((preamble_slots + payload_slots) * window_seconds)`;
- strict target BER: aggregate bit errors / bit decisions over target runs with `selected_positions_bijective=True`;
- primary target goodput: `amortized_bps * (1 - strict target BER)` (the real calibration slots are included);
- calibration overhead: `calibration_overhead_fraction = 1 - payload_slots / (preamble_slots + payload_slots)`;
- all-target BER and symbol accuracy are also retained, including runs where position selection was not bijective;
- sham BER and sham symbol accuracy are retained as the random control.

The plots use raw payload bandwidth and actual calibration-amortized bandwidth,
and actual calibrated goodput.  The old `target_raw_goodput_bps` field remains a
payload-only diagnostic, not the primary metric.

The batch summary uses only timing-valid decoded runs.  Combinations with missing
or invalid runs are shown as gaps in heatmaps and remain in `batch_summary.csv`
with run/completion counts.  The 1-lane case is a screening baseline, not a
physical TCC identity claim.

## Replot from an existing summary

```bash
python3 scripts/plot_tcc_busy_preamble_batch.py results/tcc_busy_coded_batch_01
# or replot without recomputing:
python3 scripts/plot_tcc_busy_preamble_batch.py results/tcc_busy_coded_batch_01 \
  --summary-csv results/tcc_busy_coded_batch_01/batch_summary.csv
```

The batch runner always generates `batch_summary.csv/json` using the
standard-library `summarize_tcc_busy_preamble_batch.py`; it only attempts
plotting if `numpy`, `pandas`, and `matplotlib` are installed.  If the server
lacks matplotlib, run:

```bash
python3 scripts/summarize_tcc_busy_preamble_batch.py results/tcc_busy_coded_batch_01
```

Then transfer `batch_summary.csv` to a local machine with matplotlib/pandas and
plot with `--summary-csv`.  A plotting failure does not lose the batch data.
