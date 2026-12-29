# Cross-process TCC counter visibility confirmation 01

Dataset: `results/tcc_counter_scope_confirm_01`. 144/144 runs complete:
18 counters x ({mixed, sham}) x 4 independent runs. Each monitor session
selected one counter. All mixed runs passed victim dispatch verification:
read/write/copy/atomic dispatch totals in active slots were all > 0.

Status counts: `confirmed_mixed_response=6`, `weak_or_mixed=3`,
`not_confirmed=1`, `all_zero=8`.

## Confirmed with a clear large or moderate signal

| counter | mixed AUC min/median | active median delta / 20 ms | idle median delta | sham AUC max | status |
|---|---:|---:|---:|---:|---|
| `TCC_BUSY` | 1.0 / 1.0 | 801,778,750 | 67,847 | 0.750 | confirmed_mixed_response |
| `TCC_EA_RDREQ_LEVEL` | 0.9375 / 0.9375 | 575.75 | 0 | 0.500 | confirmed_mixed_response |

`TCC_BUSY` is the only counter with both a large effect and 4/4 confirmed
mixed-vs-sham separation. `TCC_EA_RDREQ_LEVEL` is consistently separated in all
four mixed runs and flat in sham; it is a level-like read-counter feature.

## Confirmed but tiny / aliased

These had all four mixed runs at AUC >= 0.9375 and no sham separation, but their
active increment is only 2-4 counts per 20 ms and several are identical:

| counter | mixed AUC min/median | active median delta | idle | sham AUC max |
|---|---:|---:|---:|---:|
| `TCC_UC_REQ` | 0.9375 / 0.96875 | 2 | 0 | 0.500 |
| `TCC_MISS` | 0.9375 / 0.96875 | 2 | 0 | 0.500 |
| `TCC_EA_RDREQ` | 0.9375 / 0.9375 | 2 | 0 | 0.500 |
| `TCC_EA_RD_UNCACHED_32B` | 0.9375 / 0.9375 | 4 | 0 | 0.500 |

These are "measurable" only in a very weak sense. They are not independent or
large enough to add a meaningful workload fingerprint feature.

## Weak or inconsistent

| counter | mixed AUC min/median | active median | status | note |
|---|---:|---:|---|---|
| `TCC_CYCLE` | 0.5 / 1.0 | 1.074e9 | `weak_or_mixed` | 3/4 mixed runs AUC 1.0; one run returned exactly zero. Clock-like free-running counter; not a class signal. |
| `TCC_REQ` | 0.5 / 0.9375 | 2 | `weak_or_mixed` | 3/4 mixed runs show 2, one zero. |
| `TCC_EA_RDREQ_DRAM` | 0.5625 / 0.9375 | 2 | `weak_or_mixed` | 3/4 mixed runs show 2, one zero. |
| `TCC_READ` | 0.5 / 0.722656 | 1 | `not_confirmed` | only 2/4 mixed runs show 2; others zero. |

The TCC_CYCLE zero run is a real collection/measurement anomaly in this
confirmation (not a sham false positive). Across screen_02 (2/2) and the v2
fingerprint TCC_CYCLE traces (108/108 nonzero), TCC_CYCLE is generally useful
as a clock denominator, but a zero-run sanity check is required. This
confirmation alone does not classify it as 4/4 confirmed.

## All-zero with verified dispatch

All eight representative all-zero counters returned exactly zero in all mixed
and sham runs even though dispatch verification passed:

```text
TCC_WRITE, TCC_ATOMIC, TCC_HIT, TCC_STREAMING_REQ,
TCC_WRITEBACK, TCC_TAG_STALL, TCC_EA_WRREQ, TCC_EA_ATOMIC
```

The all-zero result is therefore not because the mixed victim failed to launch
read/write/copy/atomic kernels. These are unavailable in the device-counting
path for the tested operations. The other all-zero counters in screen 02 were
not individually rerun here; only these eight representatives were confirmed
with 4 mixed + 4 sham runs.

## Collection-failed counters

The seven names from screen 02 (`TCC_EA` and six `TCC_PERF_SEL_*`) remain
collection failures in the device-counting path, not zero-valued counters.
No new mixed-vs-sham evidence was collected for them here.

## Final conclusion for counter choice

1. **Primary feature: `TCC_BUSY`** — confirmed, large, 4/4 mixed, sham clean.
2. **Clock denominator: `TCC_CYCLE`** — generally observable, but one of four
   confirmation runs was zero; validate cycle > 0 per run and use a sensible
   fallback. Do not treat it as an independent workload class.
3. **Optional read-level feature: `TCC_EA_RDREQ_LEVEL`** — confirmed moderate
   signal, 4/4 mixed, sham clean.
4. **Do not use** `TCC_REQ`, `TCC_READ`, `TCC_UC_REQ`, `TCC_MISS`,
   `TCC_EA_RDREQ`, `TCC_EA_RDREQ_DRAM`, `TCC_EA_RD_UNCACHED_32B` as primary
   fingerprint features: at most 2-4 counts per 20 ms and/or inconsistent.
5. The eight representative all-zero categories are confirmed unusable in
   this device-counting path.

The confirmation is still scoped to same-account, same-host GPU device
access and to the tested mixed/victim patterns. It is not per-process
attribution or cross-tenant proof.

Raw summary: `results/tcc_counter_scope_confirm_01/counter_scope_confirm_analysis/`.
