# Cross-process TCC counter confirmation (screen 02 follow-up)

Screen 02 answered which counters showed some separation in a 2-run mixed
victim experiment, but that is **not yet a solid reverse-engineering
conclusion**. Gaps:

- only 2 runs per counter (the environment may also have other GPU tenants);
- no sham runs; a randomized active/idle AUC could reflect background drift;
- no automatic victim dispatch check proving that read, write, copy, and
  atomic kernels actually executed in active slots;
- 7 counters failed collection and 32 returned all zero;
- tiny counters (2-4 increments per 20 ms) are aliased and need confirmation
  with more runs and a same-server control.

The confirmation campaign adds independent runs, matched sham runs, and
dispatch verification. It does not try to interpret the 7 failed names as
invisible; they are still collection-failed.

## Candidate set

The confirmation focuses on all 10 counters that had statistical separation
in screen 02 plus eight representative all-zero counters covering write,
atomic, hit, streaming, writeback, tag-stall, EA write, and EA atomic paths:

```text
TCC_BUSY, TCC_CYCLE, TCC_EA_RDREQ_LEVEL,
TCC_REQ, TCC_UC_REQ, TCC_READ, TCC_MISS,
TCC_EA_RDREQ, TCC_EA_RDREQ_DRAM, TCC_EA_RD_UNCACHED_32B,
TCC_WRITE, TCC_ATOMIC, TCC_HIT, TCC_STREAMING_REQ,
TCC_WRITEBACK, TCC_TAG_STALL, TCC_EA_WRREQ, TCC_EA_ATOMIC
```

The default is 18 counters x 2 modes (mixed, sham) x 4 runs = **144 runs**.
Each counter still runs in its own monitor session; `TCC_COUNTERS` is forced
by the runner.

## Modes and controls

- `mixed`: separate victim process; 16 randomized balanced 250 ms active/idle
  slots; each active slot loops read -> write -> copy -> atomic kernels.
- `sham`: same schedule labels, no victim process/kernels. It measures the
  false-positive behavior of the active/idle AUC under the same timing and
  any background GPU activity.
- After every mixed run, the runner reads `victim.csv` and requires the total
  dispatches of all four kernels in active slots to be > 0. It stores
  `dispatch_verified` and `dispatch_totals` in `complete.json`.

## Run

```bash
cd ~/zht/amdGPU/amdGPU
git pull --ff-only
git log -1 --oneline

unset TCC_COUNTERS

python3 scripts/run_tcc_counter_scope_confirm.py \
  --runs-per-mode 4 --slots 16 --slot-ms 250 --period-us 20000 \
  --device 0 --seed 20261230 \
  --out results/tcc_counter_scope_confirm_01

python3 scripts/analyze_tcc_counter_scope_confirm.py \
  results/tcc_counter_scope_confirm_01
```

## Confirmation criteria

Per counter, the analyzer computes active-vs-idle AUC from positive counter
deltas in the middle 70% of each slot, for every mixed and sham run.

A counter is called `confirmed_mixed_response` only if:

- mixed runs all have AUC >= 0.875 and active median delta > idle median;
- all mixed runs pass dispatch verification;
- sham runs exist and max sham AUC < 0.875.

Other statuses:

- `all_zero`: active and idle medians both zero (with dispatch verification);
- `weak_or_mixed`: median mixed AUC >= 0.75 but not all runs;
- `mixed_response_but_sham_also_separates`: the sham control also shows
  active/idle separation, so attribution to the victim is not established;
- `not_confirmed`: no consistent mixed response;
- `dispatch_verification_failed`: a mixed active slot did not dispatch all four
  kernels;
- `mixed_collection_failed`: the mixed counter collection did not complete.

`confirmed_mixed_response` still is not the same as "useful fingerprint
feature": inspect the active/idle delta magnitude. A 2-4 count response may
be statistically repeatable but still too small/aliased.

Outputs:

```text
<out>/counter_scope_confirm_analysis/report.txt
<out>/counter_scope_confirm_analysis/counter_scope_confirm_summary.csv
<out>/counter_scope_confirm_analysis/counter_scope_confirm_runs.csv
```

Per-run artifacts remain under `<out>/runs/<counter>/<mode>/rNN/`.
