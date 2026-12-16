# TCC_BUSY two-lane follow-up (02)

## What the first pilot says

The corrected analysis of `tcc_busy_two_lane_01` does **not** support decoding two simultaneous bits: on held-out target runs, both lane BERs and the two-bit symbol accuracy were at chance, matching sham. The original analyzer compared integer predictions with strings and reported incorrect error metrics; use the corrected analysis instead.

There is a narrower positive result: when one address lane is idle, the other lane's TCC_BUSY feature separated active from idle on all five timing-valid held-out target runs (32 slots per lane/run; 0 observed errors), while sham stayed near chance. This is preliminary: only five independent test runs survived the timing filter, and the all-zero run-bootstrap interval does not establish a zero population BER. The result supports testing a **single isolated lane** and investigating why the two-active-address symbol behaves differently; it does not show two-lane parallel capacity.

The first pilot also had timing failures in 5/24 runs, including a target slot delayed by about 757 ms. The sampler's row index was previously mistaken for a TCC coordinate; the follow-up queries `DIMENSION_INSTANCE` for each record. That coordinate remains a profiler dimension position, not proof of a physical TCC identity.

## Follow-up design

This campaign repeats balanced `00`, `01`, `10`, `11` symbols with 100 ms slots, a lighter per-dispatch atomic workload, and a 1 ms counter polling interval. It keeps the same three groups: `target_train`, held-out `target_test`, and `sham`. The monitor remains a separate process and receives no schedule or labels. Runs are rejected if slot-start drift or slot-end lateness exceeds 5 ms; a victim slot that overruns 5 ms stops the run before later labels drift.

Primary question: do both coordinates decode independently when both lanes carry bits, under longer, more timing-tolerant slots? Secondary question: do isolated-lane results reproduce at the slower symbol rate? This is still a synchronized, same-UID synthetic feasibility test, not a cross-UID attack or secret recovery.

## Run on fpga05

From the repository root:

```bash
git pull --ff-only origin main
python3 scripts/run_tcc_busy_two_lane.py --build-only --device 0 --out results/tcc_busy_two_lane_buildcheck_02
```

If the build check prints `BUILD_COMPLETE`, start the campaign:

```bash
nohup python3 -u scripts/run_tcc_busy_two_lane.py \
  --device 0 --runs-per-group 8 --slots 64 --slot-ms 100 \
  --period-us 1000 --ops-per-lane-dispatch 8192 \
  --max-slot-jitter-us 5000 --seed 20261221 \
  --out results/tcc_busy_two_lane_02 \
  > results/tcc_busy_two_lane_02.console.log 2>&1 < /dev/null &
echo $! > results/tcc_busy_two_lane_02.pid
```

The scheduled sampling time is about 2.6 minutes, plus process startup and analysis. Check progress and completion with:

```bash
tail -n 30 results/tcc_busy_two_lane_02.console.log
find results/tcc_busy_two_lane_02 -mindepth 2 -maxdepth 2 -name complete.json -type f | wc -l
pgrep -af 'run_tcc_busy_two_lane.py|tcc_device_counter_probe|tcc_busy_two_lane_victim'
test -f results/tcc_busy_two_lane_02/complete.json && echo EXPERIMENT_COMPLETE
test -f results/tcc_busy_two_lane_02.tar.gz && echo ARCHIVE_READY
```

Successful completion should show 24 run-level `complete.json` files, `EXPERIMENT_COMPLETE`, and `ARCHIVE_READY`. Send `results/tcc_busy_two_lane_02.tar.gz`. If it stops early, send that partial archive plus the last 80 lines of the console log and the failed run's `failed.json`, `monitor.log`, and `victim.log`.

## How to read the result

Treat the complete run as the independent unit; slots and counter samples within a run are repeated observations. Judge the two-lane claim from held-out `target_test` versus `sham`, including lane BER and exact two-bit symbol accuracy. `target_train` is a fit diagnostic, not held-out performance. The nominal offered rate is 20 uncoded bits/s at 100 ms per two-bit symbol; it is not usable goodput unless the held-out decoder beats sham clearly.
