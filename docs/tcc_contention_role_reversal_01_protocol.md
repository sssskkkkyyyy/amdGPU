# MI210 TCC contention role-reversal 01

## Purpose

Pilot 02 tested one orientation: probe addresses calibrated to ordinal 0 while the victim read either ordinal 0 or ordinal 1. This experiment reverses the probe group and repeats both comparisons:

- **Forward:** probe ordinal 0; compare victim ordinal 0 (same) with ordinal 1 (different).
- **Reverse:** probe ordinal 1; compare victim ordinal 1 (same) with ordinal 0 (different).

The question is whether the excess slowdown follows the *same-group relation*, rather than one particular ordinal or probe address set. This remains a mechanism test on one shared HIP IPC allocation. It is not a private-memory leakage or covert-channel demonstration.

## Design

- Use 8 independent runs. Each run creates a fresh 4 MiB HIP IPC allocation and profiles 32 baseline 256 B residues, with two read/control repeats.
- Use the frozen bit16–20 ordinal transforms to construct four 128-cache-line address sets: probe ordinal 0, probe ordinal 1, victim ordinal 0, and victim ordinal 1. Probe and victim use separate 8 KiB pages.
- Calibrate all four sets on the current allocation before timing. If a set's `TCC_READ` dominant ordinal differs from its target, or has less than the configured share (default 0.40), that run stops before timing.
- Initialize both probe pointer rings. Each timing condition launches probe and victim as separate processes. The victim has 16 randomized 0.5 s active/idle slots (8 active, 8 idle), with matched kernel configuration and read volume for same/different comparisons.
- Run eight randomized conditions per allocation: forward same/different/compute/sham and reverse same/different/compute/sham. Total scheduled active/idle time is 512 s across 8 runs, plus slot guards, profiling, and setup.
- Record per-condition active and idle HIP event medians, host wall time, probe sample counts, victim kernel-launch counts, pointer views, and the calibration counter profiles.
- The primary statistic is per-run `same active-minus-idle median − different active-minus-idle median`, computed separately for forward and reverse orientation. The independent unit is the complete run; samples and slots are nested observations.

The script labels a feasibility screen `PASS` only when both orientations have a positive same-minus-different contrast in at least 7/8 complete runs and same-group effects exceed the paired compute and sham controls by median. Treat this as a predeclared screen, not a significance test. Review the per-run values and raw logs before drawing a conclusion.

## Run on the MI210 server

```bash
cd ~/zht/amdGPU/amdGPU
git pull --ff-only
python3 scripts/run_tcc_contention_pilot.py \
  --plan-only --device 0 --runs 8 --role-reversal \
  --out results/tcc_contention_role_reversal_01
```

Then launch the campaign:

```bash
mkdir -p results
nohup python3 -u scripts/run_tcc_contention_pilot.py \
  --device 0 --runs 8 --seed 20261210 --role-reversal \
  --out results/tcc_contention_role_reversal_01 \
  > results/tcc_contention_role_reversal_01.console.log 2>&1 < /dev/null &
echo $! > results/tcc_contention_role_reversal_01.pid
```

## Check whether it finished

```bash
tail -n 30 results/tcc_contention_role_reversal_01.console.log
find results/tcc_contention_role_reversal_01/run_* -maxdepth 1 -name complete.json -type f | wc -l
pgrep -af 'run_tcc_contention_pilot.py|rocprofv3|tcc_contention_pilot'
test -f results/tcc_contention_role_reversal_01/complete.json && echo EXPERIMENT_COMPLETE
test -f results/tcc_contention_role_reversal_01.tar.gz && echo ARCHIVE_READY
```

It is finished when the console prints `Complete:`, the top-level `complete.json` exists, and the archive exists; expect 8 run-level `complete.json` files. If `pgrep` still shows the campaign or rocprof, it is still running. If it stops early, the console should show `Partial:` and the archive will contain failure logs.

Send back `results/tcc_contention_role_reversal_01.tar.gz`. The most useful outputs for interpretation are `analysis.txt`, `run_summary.csv`, `trial_summary.csv`, `calibration_instances.csv`, and any `failed.json` or per-run profile logs.

## Interpretation

- **Supports the TCC-group mechanism:** same-minus-different is consistently positive in both orientations; compute and sham remain materially smaller.
- **Points to an ordinal-specific or probe-specific effect:** only forward or only reverse is positive, or the effect remains attached to one ordinal when the roles change.
- **Does not support address-group selectivity:** same and different are similar, or compute/sham show comparable delay.

Even a positive result does not prove ordinal-to-physical-channel identity, isolate pure L2 service time from queue/dispatch effects, or demonstrate a counter-blind attack. Those are separate questions for later phases.
