# Cross-process TCC counter visibility screen (device-counting path)

Before adding counters to the workload fingerprint, test which TCC counters are
actually observable through the **separate-process device-counting** path.
Earlier work found that some counters that are nonzero in same-process
dispatch profiling (`rocprofv3`) are zero, tiny, or aliased in device counting:
`TCC_HIT` was exactly zero in one multi-counter campaign; `TCC_READ` and
`TCC_REQ` were tiny and identical; `TCC_MISS` was weak. This screen tests one
counter per monitor session to avoid multiplexing or alias artifacts.

## Victim and measurement

- Monitor: `tcc_device_counter_probe`, one `TCC_*` counter per session, device
  counting, no `--fast-instances` (the input is the summed device counter).
- Victim: separate same-account HIP process (`src/tcc_counter_screen_victim.cpp`).
- Schedules: 16 balanced random active/idle slots, 250 ms each (4 s total),
  monitor every 20 ms.
- Active slots loop through four workloads back to back:
  - 64 MiB float read/reduction;
  - 64 MiB float write;
  - 64 MiB read+write copy;
  - 16 MiB random uint32 histogram with 256-bin global `atomicAdd`.
- Idle slots issue no kernels. The random slot order makes a counter response
  distinguishable from slow drift.

The monitor uses the shared wall+monotonic future start (3 s lead); the victim
uses a separate process, allocation, and schedule.

## Command

```bash
cd ~/zht/amdGPU/amdGPU
git pull --ff-only

python3 scripts/run_tcc_counter_scope_screen.py \
  --runs-per-counter 2 \
  --slots 16 --slot-ms 250 --period-us 20000 \
  --device 0 \
  --out results/tcc_counter_scope_screen_01

python3 scripts/analyze_tcc_counter_scope_screen.py \
  results/tcc_counter_scope_screen_01
```

The runner defaults to a curated MI200 TCC candidate list (see
`DEFAULT_COUNTERS` in the script). Override with `--counters` if needed.
Each counter name is tested in its own monitor session. An unsupported name is
recorded as a failed collection rather than silently omitted.

## What is classified

For each counter/run, the analyzer sums the counter records per sample, takes
positive sample-to-sample deltas, and computes the median positive delta in the
middle 70% of each active or idle slot. It reports:

- `auc_min` / `auc_median`: active-vs-idle AUC within each run;
- `active_median_delta` and `idle_median_delta`;
- `status`:
  - `separated_all_runs`: every completed run has AUC >= 0.875 and active median
    is higher than idle median;
  - `weak_or_mixed`: median AUC >= 0.75 but not all-run strong;
  - `all_zero`: both active and idle medians are zero;
  - `not_separated`: no positive separation;
  - `collection_failed`: counter name not collected.

`separated_all_runs` is a **visibility** result, not yet a usable fingerprint
feature. Always inspect `active_median_delta`: prior `TCC_READ`/`TCC_REQ` had
small AUC-like separation but tiny counts (about 4 per 100 ms), so they were
not useful independent counters. A usable counter should have both stable
active/idle separation and a substantial, semantically plausible magnitude.

First output files:

```text
<out>/counter_scope_analysis/report.txt
<out>/counter_scope_analysis/counter_scope_summary.csv
<out>/counter_scope_analysis/counter_scope_runs.csv
```

Per-run artifacts remain under `<out>/runs/<counter>/rNN/`: `samples.csv`,
`victim.csv`, `schedule.csv`, `monitor.log`, `victim.log`, `complete.json`.

## Limits

- The active slots deliberately mix read, write, copy, and atomic traffic. A
  counter that needs a special trigger (e.g. streaming requests or probes) may
  remain zero even if it is collectable. Follow up with mode-specific slots for
  any counter type not exercised here.
- `TCC_EA_*` names follow the documented MI200 hardware-counter spellings; if a
  name fails collection, check the advertised catalog before concluding the
  counter is unavailable. The existing inventory helper is
  `scripts/inventory_tcc_counters.py`.
- This is a same-account, same-host, GPU-access monitor experiment. It is not
  per-process attribution and not a cross-tenant claim.
- Device-counter measurements do not demonstrate which process caused a count;
  they only test whether a counter changes in a cross-process active/idle
  schedule.
