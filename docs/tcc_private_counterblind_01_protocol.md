# MI210 TCC private-allocation counter-blind screen 01

## Question

Does the frozen address-group rule selected from `tcc_address_bits_03` and role-reversal 01 predict same/different TCC profiler ordinals when the probe and victim use **separate GPU allocations**, without using counters to choose or tune addresses before or during timing?

This is the next feasibility gate, not an end-to-end side-channel or covert-channel test. The probe and victim are separate processes with distinct HIP allocations. The profiler is used only after timing to label the selected address groups.

## Frozen design

- Eight independent probe/victim allocation pairs. Each role owns a separate 4 MiB HIP allocation.
- Keep all owner processes and allocations alive until the full campaign ends. This prevents allocator reuse from making later runs repeat the same GPU virtual allocation. The script records an IPC-handle SHA256 per allocation and rejects reused handles. Owner pointers themselves are process-local and are not compared across processes.
- Use the fixed baseline residue table from role-reversal 01 and the bit-16–20 ordinal transforms from `tcc_address_bits_03`. No per-allocation counters run before or during timing.
- Each pair runs eight randomized conditions: forward same/different, reverse same/different, compute controls, and sham controls. Each trial has 16 randomized 0.5 s active/idle slots. Nominal scheduled timing is 512 s total for eight pairs.
- Finish timing for all eight allocation pairs before running any TCC counter profile. Then profile the two selected groups in each allocation. These post-hoc counter measurements label the predictions; they never select, tune, or exclude timing observations.
- Independent unit: a complete probe/victim allocation pair. Samples and time slots are nested observations.

## Predeclared feasibility screen

The output reports `overall_screen=PASS` only when all of the following hold:

1. All eight allocation pairs complete.
2. Each of the four post-hoc groups in every pair has the frozen predicted ordinal and a `TCC_READ` dominant share of at least 0.40.
3. The predicted same-minus-different timing contrast is positive in at least 7/8 pairs in each orientation.
4. Median same-group timing exceeds both compute and sham controls in each orientation.

A failed screen does not erase the raw timing results. If the counter labels disagree with the frozen prediction, report timing as an effect of those frozen address patterns, not as a validated TCC same/different comparison. Even a pass does not identify physical TCC numbers or establish a victim-independent attack.

## Run on fpga05

```bash
cd ~/zht/amdGPU/amdGPU
git pull --ff-only
python3 scripts/run_tcc_private_counterblind.py \
  --plan-only --device 0 --runs 8 \
  --out results/tcc_private_counterblind_01
```

The plan should say 8 pairs, 512.0 nominal timing seconds, and 128 post-hoc profile dispatches total (16 per pair). The campaign script builds the HIP binary automatically.

Start the run:

```bash
mkdir -p results
nohup python3 -u scripts/run_tcc_private_counterblind.py \
  --device 0 --runs 8 --seed 20261211 \
  --out results/tcc_private_counterblind_01 \
  > results/tcc_private_counterblind_01.console.log 2>&1 < /dev/null &
echo $! > results/tcc_private_counterblind_01.pid
```

## Check progress and completion

```bash
tail -n 30 results/tcc_private_counterblind_01.console.log
find results/tcc_private_counterblind_01/run_* -maxdepth 1 -name timing_complete.json -type f | wc -l
find results/tcc_private_counterblind_01/run_* -maxdepth 1 -name complete.json -type f | wc -l
pgrep -af 'run_tcc_private_counterblind.py|rocprofv3|tcc_contention_pilot'
test -f results/tcc_private_counterblind_01/complete.json && echo EXPERIMENT_COMPLETE
test -f results/tcc_private_counterblind_01.tar.gz && echo ARCHIVE_READY
```

The `timing_complete.json` count shows timing progress; it reaches 8 before post-hoc profiling starts. The final run-level `complete.json` count reaches 8 after all post-hoc labels are collected. The campaign is complete when the log prints `Complete:`, there are 8 run-level `complete.json` files, the top-level `complete.json` exists, and `ARCHIVE_READY` prints. If the log prints `Partial:`, send the partial archive and failure logs instead; do not restart over the same output directory.

The script creates `results/tcc_private_counterblind_01.tar.gz`. Send that archive back for analysis. Key files are `analysis.txt`, `run_summary.csv`, `trial_summary.csv`, `calibration_instances.csv`, each run's `posthoc_group_labels.csv` and `pointer_views.json`, and any `failed.json` or profile logs.
