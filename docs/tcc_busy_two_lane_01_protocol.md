# TCC_BUSY two-lane follow-up (02)

## What the first pilot says

The corrected analysis of `tcc_busy_two_lane_01` does **not** support decoding two simultaneous bits: on held-out target runs, both lane BERs and the two-bit symbol accuracy were at chance, matching sham. The original analyzer compared integer predictions with strings and reported incorrect error metrics; use the corrected analysis instead.

There is a narrower positive result: when one address lane is idle, the other lane's TCC_BUSY feature separated active from idle on all five timing-valid held-out target runs (32 slots per lane/run; 0 observed errors), while sham stayed near chance. This is preliminary: only five independent test runs survived the timing filter, and the all-zero run-bootstrap interval does not establish a zero population BER. The result supports testing a **single isolated lane** and investigating why the two-active-address symbol behaves differently; it does not show two-lane parallel capacity.

The first pilot also had timing failures in 5/24 runs, including a target slot delayed by about 757 ms. There was a more basic confound: in a representative run, a one-lane active slot sent about 569 kernel dispatches and 74.6 million atomics for that address, while a two-lane slot sent about 82 dispatches and 10.7 million atomics per address. Thus the two-lane condition had roughly seven times less traffic per address. The first pilot cannot tell us whether the lower counter reading came from TCC semantics or simply the different traffic dose and kernel path.

The 02 sampler fast path emitted `dimensions=none` because its single-counter shortcut did not pass the selected counter ID into the dimension lookup. A prior dataset also showed the SDK dimension-position call returning `0` for every row. The fixed sampler now records `VECTOR_SLOT` (the returned-array position) on every record and retains `DIMENSION_INSTANCE` query output only as a diagnostic. A vector slot is not a physical TCC identity; the campaign checks that all 32 slots are present in every sample.

## Follow-up design

This campaign repeats balanced `00`, `01`, `10`, `11` symbols with 100 ms slots and a 1 ms counter polling interval. Every target symbol uses the same masked kernel, the same launch geometry, and exactly 400 dispatches. Each active address receives 131,072 atomics per dispatch, so its per-slot dose is fixed at 52,428,800 atomics whether the other address is active or idle. A target `00` slot launches the same kernel with no atomics; sham sends no GPU traffic. The runner checks the recorded per-slot doses before analysis.

The three groups remain `target_train`, held-out `target_test`, and `sham`. The monitor remains a separate process and receives no schedule or labels. Runs are rejected if slot-start drift or slot-end lateness exceeds 5 ms; a victim slot that overruns 5 ms stops the run before later labels drift.

Before interpreting a run, inspect `monitor.log` for `could not be locked for profiling due to lack of permissions`. It means the profiler could not obtain the PMC profiling lock with the current permissions; ROCm warns that readings may be inaccurate and system counter collection may be degraded. This is a measurement caveat, not proof that no samples were collected or that all observed effects are invalid. Retain the warning in the run record and interpret results as provisional; compare target conditions with sham and repeatability controls. The runner continues collecting data so permission-limited experiments can still test whether a signal is present.

## Exploratory result from `tcc_busy_two_lane_02_retry1`

The two preselected positions (26 and 17) did not decode their respective bits: held-out BER remained 0.5, and two-bit symbol accuracy remained 0.25. However, an offline follow-up summed all 32 complete sampler `VECTOR_SLOT` values per sample and fitted two thresholds on training-run medians to classify the number of active addresses (0, 1, or 2). On the eight target-test runs, median run accuracy was 0.983 and median balanced accuracy was 0.979 (run-bootstrap 95% interval 0.948–0.990); sham balanced accuracy was 0.333, the three-class chance baseline. The aggregate distinguishes activity count, while `01` and `10` remain indistinguishable.

This aggregate analysis was added after inspecting the dataset, so the target-test split was held out from threshold fitting but not from analysis-design choices. Treat it as a promising exploratory result that needs confirmation on fresh runs with the feature and thresholds frozen in advance. It does not show that the 32 positions are 32 distinct physical TCCs, reveal which lane is active, or demonstrate a four-symbol channel. All 24 runs retained the profiler lock warning; the warning did not prevent collection of readings or this target-versus-sham separation, but the ROCm accuracy caveat remains.

A label-aware diagnostic helps explain the weak global-threshold training run `target_train_r06`: its three within-run medians were still strictly increasing, but all were shifted downward, so fixed absolute thresholds missed much of the one- and two-address traffic. In fact, the 0/1/2 class medians increased within all 16 target runs and in 0/8 sham runs. This is an effect-size diagnostic that uses the known slot labels, not a deployable decoder score. The next confirmation should report both held-out accuracy with fixed training thresholds and within-run shifts, to test whether baseline drift limits cross-run decoding.

The analyzer now also compares all 32 returned counter positions within each run: `10-00` for address A (offset 0), `01-00` for address B (offset 256 B), and `11-00` for both. This reuses the existing raw samples; no new GPU run is required to obtain the table. The positions with the largest effects in target_train did not show stable increases in target_test. A few target_test positions did increase, but they were not selected in target_train and arose from a 32-position exploratory scan; treat them as candidates, not confirmed TCC responses. The allocation base is fixed within each victim run but changes across runs, which may change address-to-counter placement.

The per-position outputs are `counter_position_run_effects.csv` and `counter_position_effect_summary.csv`; `counter_position_slot_features.csv` retains each slot's value for all 32 positions. Regenerate them by rerunning the analyzer on the existing campaign directory.

To regenerate the expanded offline report after pulling the updated analyzer, run it on the already completed result directory; no GPU experiment needs to be repeated for this re-analysis:

```bash
python3 scripts/analyze_tcc_busy_two_lane.py results/tcc_busy_two_lane_02_retry1
```

The next confirmation should freeze the 32-record aggregate feature before collection and ask whether the 0/1/2 active-address classes reproduce on fresh held-out target runs while sham remains at chance. Separately test whether any individual vector position identifies the lane; the current aggregate cannot distinguish `01` from `10`. This is still a synchronized, same-UID synthetic feasibility test, not a cross-UID attack or secret recovery.

## Fresh confirmation campaign on fpga05

After re-analyzing the existing archive, use the following new output directory for an independent confirmation. From the repository root:

```bash
git pull --ff-only origin main
python3 scripts/run_tcc_busy_two_lane.py --build-only --device 0 --out results/tcc_busy_two_lane_buildcheck_05
```

If the build check prints `BUILD_COMPLETE`, start the campaign:

```bash
nohup python3 -u scripts/run_tcc_busy_two_lane.py \
  --device 0 --runs-per-group 8 --slots 64 --slot-ms 100 \
  --period-us 1000 --ops-per-lane-dispatch 131072 \
  --dispatches-per-slot 400 \
  --max-slot-jitter-us 5000 --seed 20261222 \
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

Successful completion should show 24 run-level `complete.json` files, `EXPERIMENT_COMPLETE`, and `ARCHIVE_READY`. Send the resulting campaign archive. If it stops early, send that partial archive plus the last 80 lines of the console log and the failed run's `failed.json`, `monitor.log`, and `victim.log`.

## How to read the result

Treat the complete run as the independent unit; slots and counter samples within a run are repeated observations. Judge the two-lane claim from held-out `target_test` versus `sham`, including lane BER and exact two-bit symbol accuracy. `target_train` is a fit diagnostic, not held-out performance. The nominal offered rate is 20 uncoded bits/s at 100 ms per two-bit symbol; it is not usable goodput unless the held-out decoder beats sham clearly. First confirm the dose check passed for all target slots.
