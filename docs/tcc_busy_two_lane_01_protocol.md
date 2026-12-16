# TCC_BUSY two-lane follow-up (02)

## What the first pilot says

The corrected analysis of `tcc_busy_two_lane_01` does **not** support decoding two simultaneous bits: on held-out target runs, both lane BERs and the two-bit symbol accuracy were at chance, matching sham. The original analyzer compared integer predictions with strings and reported incorrect error metrics; use the corrected analysis instead.

There is a narrower positive result: when one address lane is idle, the other lane's TCC_BUSY feature separated active from idle on all five timing-valid held-out target runs (32 slots per lane/run; 0 observed errors), while sham stayed near chance. This is preliminary: only five independent test runs survived the timing filter, and the all-zero run-bootstrap interval does not establish a zero population BER. The result supports testing a **single isolated lane** and investigating why the two-active-address symbol behaves differently; it does not show two-lane parallel capacity.

The first pilot also had timing failures in 5/24 runs, including a target slot delayed by about 757 ms. There was a more basic confound: in a representative run, a one-lane active slot sent about 569 kernel dispatches and 74.6 million atomics for that address, while a two-lane slot sent about 82 dispatches and 10.7 million atomics per address. Thus the two-lane condition had roughly seven times less traffic per address. The first pilot cannot tell us whether the lower counter reading came from TCC semantics or simply the different traffic dose and kernel path.

The 02 sampler fast path emitted `dimensions=none` because its single-counter shortcut did not pass the selected counter ID into the dimension lookup. A prior dataset also showed the SDK dimension-position call returning `0` for every row. The fixed sampler now records `VECTOR_SLOT` (the returned-array position) on every record and retains `DIMENSION_INSTANCE` query output only as a diagnostic. A vector slot is not a physical TCC identity; the campaign checks that all 32 slots are present in every sample.

## Follow-up design

This campaign repeats balanced `00`, `01`, `10`, `11` symbols with 100 ms slots and a 1 ms counter polling interval. Every target symbol uses the same masked kernel, the same launch geometry, and exactly 400 dispatches. Each active address receives 131,072 atomics per dispatch, so its per-slot dose is fixed at 52,428,800 atomics whether the other address is active or idle. A target `00` slot launches the same kernel with no atomics; sham sends no GPU traffic. The runner checks the recorded per-slot doses before analysis.

The three groups remain `target_train`, held-out `target_test`, and `sham`. The monitor remains a separate process and receives no schedule or labels. Runs are rejected if slot-start drift or slot-end lateness exceeds 5 ms; a victim slot that overruns 5 ms stops the run before later labels drift.

Before interpreting a run, inspect `monitor.log` for `could not be locked for profiling due to lack of permissions`. This warning means ROCm cannot lock the PMC and says the counters may be inaccurate. The runner now stops before launching the victim when this warning appears. Ask the server administrator to enable authorized performance-counter profiling; do not repeat a full campaign until the warning is gone.

Primary question: after matching each active address's atomic dose and using one kernel path, do both coordinates decode independently when both lanes carry bits? Secondary question: do isolated-lane results reproduce at the slower symbol rate? This is still a synchronized, same-UID synthetic feasibility test, not a cross-UID attack or secret recovery.

## Run on fpga05

From the repository root:

```bash
git pull --ff-only origin main
python3 scripts/run_tcc_busy_two_lane.py --build-only --device 0 --out results/tcc_busy_two_lane_buildcheck_04
```

If the build check prints `BUILD_COMPLETE`, start the campaign:

```bash
nohup python3 -u scripts/run_tcc_busy_two_lane.py \
  --device 0 --runs-per-group 8 --slots 64 --slot-ms 100 \
  --period-us 1000 --ops-per-lane-dispatch 131072 \
  --dispatches-per-slot 400 \
  --max-slot-jitter-us 5000 --seed 20261221 \
  --out results/tcc_busy_two_lane_02_retry2 \
  > results/tcc_busy_two_lane_02_retry2.console.log 2>&1 < /dev/null &
echo $! > results/tcc_busy_two_lane_02_retry2.pid
```

The scheduled sampling time is about 2.6 minutes, plus process startup and analysis. Check progress and completion with:

```bash
tail -n 30 results/tcc_busy_two_lane_02_retry2.console.log
find results/tcc_busy_two_lane_02_retry2 -mindepth 2 -maxdepth 2 -name complete.json -type f | wc -l
pgrep -af 'run_tcc_busy_two_lane.py|tcc_device_counter_probe|tcc_busy_two_lane_victim'
test -f results/tcc_busy_two_lane_02_retry2/complete.json && echo EXPERIMENT_COMPLETE
test -f results/tcc_busy_two_lane_02_retry2.tar.gz && echo ARCHIVE_READY
```

Successful completion should show 24 run-level `complete.json` files, `EXPERIMENT_COMPLETE`, and `ARCHIVE_READY`. Send `results/tcc_busy_two_lane_02_retry2.tar.gz`. If it stops early, send that partial archive plus the last 80 lines of the console log and the failed run's `failed.json`, `monitor.log`, and `victim.log`.

## How to read the result

Treat the complete run as the independent unit; slots and counter samples within a run are repeated observations. Judge the two-lane claim from held-out `target_test` versus `sham`, including lane BER and exact two-bit symbol accuracy. `target_train` is a fit diagnostic, not held-out performance. The nominal offered rate is 20 uncoded bits/s at 100 ms per two-bit symbol; it is not usable goodput unless the held-out decoder beats sham clearly. First confirm the dose check passed for all target slots.
