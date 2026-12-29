# Workload fingerprint v2: TCC_BUSY + TCC_CYCLE + TCC_EA_RDREQ_LEVEL

Screen 02 showed that among the inventory-advertised TCC counters only these
three have practical cross-process information:

- `TCC_BUSY`: strong large-signal L2 busy cycles;
- `TCC_CYCLE`: free-running L2 clock; must be collected in the same session to
  form `TCC_BUSY / TCC_CYCLE` busy fraction and to check clock-state effects;
- `TCC_EA_RDREQ_LEVEL`: the only additional separated counter with a non-tiny
  response (about 574 active vs 0 idle per 20 ms).

The other visible counters were tiny/aliased read request counters; 32 were all
zero and 7 failed collection. Do not add those to the fingerprint.

## Collection

The v2 runner uses the same nine workload victims as dataset 01, but collects
the three counters in one monitor session (no `--fast-instances`, aggregate
device records). It forces `TCC_COUNTERS` for the monitor child so an inherited
environment variable cannot override the counter list.

```bash
cd ~/zht/amdGPU/amdGPU
git pull --ff-only
git log -1 --oneline

python3 scripts/run_tcc_workload_fingerprint_v2.py \
  --runs-per-class 12 --seconds 1.0 --period-us 1000 \
  --device 0 \
  --out results/tcc_workload_fingerprint_02
```

A quick smoke test is possible with:

```bash
python3 scripts/run_tcc_workload_fingerprint_v2.py \
  --workloads idle,atomic_hist,conv,vector_add \
  --runs-per-class 4 --seconds 1.0 --period-us 1000 \
  --device 0 --out results/tcc_workload_fingerprint_v2_smoke_01
```

Each run now writes three compact traces under
`runs/<workload>/rNN/`:

```text
trace_busy.csv
trace_cycle.csv
trace_ea_level.csv
```

plus the raw `samples.csv`. The compact traces have `sample, epoch_ns,
slot0..slot31` and are the files to transfer for local analysis. Verify that
`monitor.log` for a run contains all three selected counter names and that
each trace has about the same number of samples.

## Analysis

```bash
python3 scripts/analyze_tcc_workload_fingerprint_v2.py \
  results/tcc_workload_fingerprint_02
```

The analysis compares three feature sets with the same GroupKFold-by-run split:

| variant | features |
|---|---|
| `busy_only` | the previous 27 permutation-invariant TCC_BUSY channel-shape/temporal features |
| `busy_cycle` | busy features + busy fraction (TCC_BUSY/TCC_CYCLE) statistics/temporal features + TCC_CYCLE features |
| `all3` | busy_cycle + TCC_EA_RDREQ_LEVEL delta/raw/ratio features |

It reports 9-class, atomic-vs-rest, and idle-vs-active results, plus a
confusion matrix and classification report for the nine-class all3 variant.
Outputs go to `<out>/fingerprint_analysis_v2/`.

This re-collects the same workloads so the comparison is within the new data;
do not compare the new all3 model against the old dataset's random folds as if
they were one experiment. The old dataset 01 is the reference for the
busy-only negative result (26.3% window accuracy, macro-F1 0.255).

## Limits

- TCC_CYCLE can vary with clock/activity state; it is not an independent
  workload class label.
- TCC_EA_RDREQ_LEVEL was still only tested in a mixed read/write/copy/atomic
  victim. A read-only/write-only/atomic-only follow-up is still needed to
  identify its exact traffic trigger.
- Same-account, same-host, device-level counters; not per-process attribution.
- The fingerprint target remains the same nine workload classes; no accuracy
  claim is made before the new data is analyzed.
