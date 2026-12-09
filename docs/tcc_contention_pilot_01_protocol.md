# MI210 predicted TCC group contention pilot

## Goal

Quickly test the proposal's key feasibility claim: if the frozen address-bit model selects two groups with different dominant TCC counter ordinals, does a second process reading one group measurably slow a dependent-load probe in the other process? The primary comparison is **predicted same group vs predicted different group**. Compute-only and sham victim runs help distinguish TCC read contention from general GPU activity and timing drift.

This is a mechanism pilot, not a covert-channel demonstration. The probe and victim are separate processes, but both attach to one explicitly shared HIP IPC allocation so the exact allocation can be calibrated and reused. A positive result motivates a later private-allocation replication; it does not establish isolation-boundary leakage by itself.

## Address selection

- Each independent run creates a fresh 4 MiB HIP allocation whose exporting base is 2 MiB aligned, then holds it alive throughout calibration and timing.
- The run first profiles read/control pairs at all 32 baseline residues (0, 256, ..., 7936 B), twice, and records each residue's dominant `TCC_READ` ordinal.
- The frozen `tcc_address_bits_03_ordinal_map.csv` supplies the five conditional transforms for bits 16–20. The script composes them to select offsets predicted to reach ordinal 0 (same group) or ordinal 1 (different group).
- Bit 13 selects a second 8 KiB page because it was the near-identity control in the mapping study. Bits 14–15 are not varied. Each role accesses 128 candidate lines; probe and victim use different 8 KiB pages, so their addresses cannot overlap even if the hardware cache-line size is larger than 64 bytes.
- Before timing, read/control counters re-check the probe group, same-group victim set, and different-group victim set on this exact allocation. The observed dominant ordinal must equal its predicted target and have at least the configured share (default 0.40). Failure stops that run before timing.
- HIP IPC maps the allocation into each process's device address space, but HIP does not guarantee that every process receives the same device-pointer value. The pilot records the owner, calibration, probe, and victim pointers in `pointer_views.json`; if the mappings differ, interpret the timing result as a mechanism screen with that address-view caveat.

## Timing design

For each complete allocation/run, the probe is paired in randomized order with four victim conditions: same-group read, different-group read, compute-only, and sham/no-kernel. Each condition has 16 randomized 0.5-second active/idle slots (8 active, 8 idle), with a 50 ms guard at each slot boundary. Probe latency is sampled every 2 ms. The per-trial statistic is the active-slot median minus the idle-slot median; the independent statistical unit is the full run, not individual samples or slots.

Six runs give 24 timing trials and 192 seconds of scheduled timing, plus per-run counter profiling and setup. Treat the results as a feasibility screen; this pilot does not claim statistical significance.

## Run on the MI210 server

After the code is pushed:

```bash
cd ~/zht/amdGPU/amdGPU
git pull --ff-only
python3 scripts/run_tcc_contention_pilot.py --plan-only --device 0 --runs 6
```

Start the experiment in the background:

```bash
mkdir -p results
nohup python3 -u scripts/run_tcc_contention_pilot.py \
  --device 0 --runs 6 --seed 20261218 \
  --out results/tcc_contention_pilot_01 \
  > results/tcc_contention_pilot_01.console.log 2>&1 < /dev/null &
echo $! > results/tcc_contention_pilot_01.pid
```

## Check progress and completion

```bash
tail -n 30 results/tcc_contention_pilot_01.console.log
find results/tcc_contention_pilot_01 -maxdepth 2 -name complete.json -type f | sort
find results/tcc_contention_pilot_01 -maxdepth 1 -type d -name 'run_*' | wc -l
pgrep -af 'run_tcc_contention_pilot.py|rocprofv3|tcc_contention_pilot'
test -f results/tcc_contention_pilot_01/complete.json && echo EXPERIMENT_COMPLETE
test -f results/tcc_contention_pilot_01.tar.gz && echo ARCHIVE_READY
```

Completion requires the console to print `Complete:`, the top-level `complete.json` to exist, and the archive to exist. There should be six `run_*/complete.json` files. A run can fail early at group calibration; in that case the campaign writes `failed.json` and still archives the logs.

Send back `results/tcc_contention_pilot_01.tar.gz`. If the campaign fails, send that partial archive too; the most useful diagnostic files are the console log, the failing run's `failed.json`, `owner/owner.log`, and `baseline_profile/profile.log` or `group_profile/profile.log`.

## Pilot reading rule

The proposal gains support if same-group read activity raises probe latency more than different-group read activity, and this same-minus-different contrast is positive in most complete runs while compute and sham remain smaller. If same and different are alike, or compute explains the slowdown, the current dominant-ordinal grouping is not yet a useful contention predictor; do not proceed to channel-rate claims.
