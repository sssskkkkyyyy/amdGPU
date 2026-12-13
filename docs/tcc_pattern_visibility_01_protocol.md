# Cross process TCC access pattern campaign

This campaign tests whether a separate device counter sampler can distinguish two synthetic victim access patterns on the same MI210. All processes are run under the current account and GPU allocation. It does not test cross-user isolation.

The victim runs in randomized 500 ms active/idle slots. `read_t` immediately rereads each address four times before advancing. `read_s` scans the working set before reusing addresses. Each active kernel reads the full selected working set four times. The 1 MiB condition uses a common kernel instruction path for both labels, giving an exact pattern negative control. The sham process follows the same timing schedule but launches no kernels. Every run uses separate victim and sampler processes and independent GPU allocations.

The campaign has 8 complete process runs per pattern and working set. It profiles 1, 16 and 64 MiB for `read_t`, `read_s` and sham, totaling 72 runs and at least 19.2 minutes of scheduled slots, plus process startup and counter sampling. GPU 0 should remain free of other profiling jobs. Results are archived even if a run fails.

Run from the repository directory after pulling the latest commit:

```bash
git pull --ff-only
mkdir -p results
python3 scripts/run_tcc_counter_visibility.py \
  --plan-only --device 0 --runs 8 --slots 32 --slot-ms 500 \
  --period-ms 100 --out results/tcc_pattern_visibility_01

nohup python3 -u scripts/run_tcc_counter_visibility.py \
  --device 0 --runs 8 --slots 32 --slot-ms 500 \
  --period-ms 100 --seed 20261214 \
  --out results/tcc_pattern_visibility_01 \
  > results/tcc_pattern_visibility_01.console.log 2>&1 < /dev/null &
echo $! > results/tcc_pattern_visibility_01.pid
```

Monitor progress and completion:

```bash
tail -n 30 results/tcc_pattern_visibility_01.console.log
find results/tcc_pattern_visibility_01 -mindepth 2 -maxdepth 2 \
  -name complete.json -type f | wc -l
pgrep -af 'run_tcc_counter_visibility.py|tcc_device_counter_probe|tcc_counter_victim'
test -f results/tcc_pattern_visibility_01/complete.json && echo EXPERIMENT_COMPLETE
test -f results/tcc_pattern_visibility_01.tar.gz && echo ARCHIVE_READY
```

Normal completion means 72 run-level complete.json files, the top-level complete.json, and the final `Complete:` line. Archive existence alone means only that packing ran. If the runner reports a failure, send the partial archive as-is.

Send `results/tcc_pattern_visibility_01.tar.gz`. It contains the run schedule, separate-process logs, sampler time series, victim dispatch log, environment and capability metadata, run-level AUC analysis and profiler warnings. The analyzer treats each complete process run as an independent unit. It compares active to idle within each process and reports results separately by pattern and working set. An AUC near 0.5 means this within-run feature did not separate those active and idle slots. This campaign does not by itself train a cross-run T-versus-S classifier.
