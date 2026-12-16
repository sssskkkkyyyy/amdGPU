# TCC_BUSY two-lane pilot

## Purpose

Test whether a separate same-UID sampler can decode two independent synthetic bits from the previously selected TCC_BUSY record coordinates. Lane 0 uses relative offset 0 and coordinate 26; lane 1 uses offset 256 B and coordinate 17. The coordinates are empirical profiler ordinals, not verified physical TCC identifiers.

Each run sends a balanced randomized sequence of `00`, `01`, `10`, and `11`. The observer samples only TCC_BUSY and receives neither the schedule path nor its labels. The `target_train` group fits per-lane thresholds; `target_test` is held out; `sham` carries randomized labels without GPU atomic traffic.

## Server commands

From the repository root, first fetch the pushed commit:

```bash
git pull --ff-only
python3 scripts/run_tcc_busy_two_lane.py --build-only --device 0 --out results/tcc_busy_two_lane_buildcheck
```

If the build check succeeds, launch the campaign:

```bash
nohup python3 -u scripts/run_tcc_busy_two_lane.py \
  --device 0 --runs-per-group 8 --slots 64 --slot-ms 10 \
  --period-us 1000 --seed 20261220 \
  --out results/tcc_busy_two_lane_01 \
  > results/tcc_busy_two_lane_01.console.log 2>&1 < /dev/null &
echo $! > results/tcc_busy_two_lane_01.pid
```

Check progress and completion:

```bash
tail -n 30 results/tcc_busy_two_lane_01.console.log
find results/tcc_busy_two_lane_01 -mindepth 2 -maxdepth 2 -name complete.json -type f | wc -l
pgrep -af 'run_tcc_busy_two_lane.py|tcc_device_counter_probe|tcc_busy_two_lane_victim'
test -f results/tcc_busy_two_lane_01/complete.json && echo EXPERIMENT_COMPLETE
test -f results/tcc_busy_two_lane_01.tar.gz && echo ARCHIVE_READY
```

Expected completion is `24` run-level `complete.json` files, an experiment-level `complete.json`, and the tar archive. Send `results/tcc_busy_two_lane_01.tar.gz`. If it stops early, also send the last 80 console-log lines and the failing run's `monitor.log`, `victim.log`, and `failed.json`.

## Interpretation

Read `analysis.txt`, `run_summary.csv`, `lane_slot_features.csv`, `run_quality.csv`, and `within_run_lane_effects.csv`. Both held-out lane BERs must beat the sham result, and `00/01/10/11` should separate in the target data. Gross rate is two uncoded bits per 10 ms slot; the analyzer also reports correctly decoded bits per second before framing, synchronization, and error correction. This harness uses aligned slots and synthetic traffic; it does not demonstrate an unsynchronized attack, cross-UID observation, or a 32-channel physical mapping.
