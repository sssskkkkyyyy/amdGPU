# TCC_BUSY co-resident GPU workload fingerprinting: first protocol

This is the first workload-class fingerprinting experiment on MI210, using the
separate device counter monitor and a separate HIP workload process. It does
not use the covert-channel preamble/calibration or the timed bit slots.

## Target classes

- `idle` (no workload process)
- `vector_add` (three-stream float memory kernel)
- `copy` (one read / one write stream)
- `transpose` (tiled 2048x2048 transpose)
- `reduction` (1024-block global reduction)
- `gemm` (512x512 tiled float matrix multiply)
- `conv` (2048x2048 5x5 stencil)
- `atomic_hist` (16M random uint32 into 256 bins with atomicAdd)
- `random` (16M float xorshift generator)

The initial point is workload-class fingerprinting. Structural parameter and
DNN-model fingerprinting are follow-up targets.

## Collection

Pull the repository, check the file list, and do a small smoke test first:

```bash
cd ~/zht/amdGPU/amdGPU
git pull --ff-only
python3 scripts/run_tcc_workload_fingerprint.py \
  --workloads idle,vector_add --runs-per-class 4 --seconds 1.0 \
  --period-us 1000 --device 0 \
  --out results/tcc_workload_fingerprint_smoke_01
```

The runner builds:

- `build/tcc_device_counter_probe` from `src/tcc_device_counter_probe.cpp`;
- `build/tcc_workload_fingerprint_victim` from
  `src/tcc_workload_fingerprint_victim.cpp`.

It then runs each class in random order. Per run it launches the monitor and
workload as separate processes, waits for both ready files, writes a shared
wall+monotonic future start time (3 s lead), lets the workload run for
`--seconds`, and saves `samples.csv` plus a compact `trace.csv`.

If the smoke test passes, run the full nine-class dataset:

```bash
python3 scripts/run_tcc_workload_fingerprint.py \
  --runs-per-class 12 --seconds 1.0 --period-us 1000 --device 0 \
  --out results/tcc_workload_fingerprint_01
```

Default cost is 9 classes x 12 runs = 108 runs; each run has a 3 s start lead
plus 1 s workload, so collection is roughly 7-9 minutes including the monitor
startup/build. Use `--seconds 1.0` initially; longer traces are valuable later.

`--resume` skips runs that already have `trace.csv` and `complete.json` when
the plan seeds/settings match. Use a new output directory for a new protocol.

## Dataset layout

```text
<out>/plan.json
<out>/build.log
<out>/runs/<workload>/r01/samples.csv       raw monitor rows
<out>/runs/<workload>/r01/trace.csv         sample x 32 TCC_BUSY slots (compact)
<out>/runs/<workload>/r01/complete.json
<out>/dataset_summary.json
```

The compact trace is the preferred file to transfer for analysis: one row per
sample with `sample, epoch_ns, slot0..slot31`. The raw samples CSV is kept for
auditing.

## Analysis baseline

On a machine with numpy/pandas/scikit-learn (the local workstation has them):

```bash
python3 scripts/analyze_tcc_workload_fingerprint.py results/tcc_workload_fingerprint_01
```

The baseline:

1. reads compact traces and takes first differences of cumulative TCC_BUSY;
2. trims 50 ms at both ends;
3. makes 200 ms windows with 100 ms stride;
4. extracts permutation-invariant features: total busy mean/std/CV, quantiles,
   sorted per-channel means/top-k shares, entropy/Gini, active-channel count,
   temporal autocorrelation, FFT spectral features, and cross-channel
   correlation eigenvalues;
5. trains a RandomForest with StratifiedGroupKFold grouped by whole run, so
   overlapping windows from one process cannot leak into both train and test;
6. writes window accuracy, macro-F1, confusion matrix, run-level majority-vote
   accuracy, and feature importance to `<out>/fingerprint_analysis/`.

`--window-ms 100` or `--window-ms 500` are sensitivity checks; do not tune on
the test fold.

## Caveats

- The counter is device-level. This is a same-host/same-account co-resident
  monitor result, not per-process attribution or a cross-tenant claim.
- The 32 returned positions are not guaranteed to be stable semantic TCC IDs;
  the baseline features are permutation-invariant, and a channel-index image/CNN
  needs a separate stability check.
- TCC_BUSY is a coarse memory/L2 busy signal. It may distinguish streaming,
  compute, and atomic workloads more easily than two similarly memory-bound
  kernels. Report the confusion matrix, not just overall accuracy.
- Keep input sizes fixed in the first dataset; later test different input sizes
  and grid sizes to separate workload class from problem size.
- TCC_REQ is not used here because earlier TCC_REQ device-counting results were
  noisy/abnormal compared with TCC_BUSY.
