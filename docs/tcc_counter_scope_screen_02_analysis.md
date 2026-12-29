# Cross-process TCC counter visibility screen 02: results

Dataset: `results/tcc_counter_scope_screen_02`. The runner used one counter per
monitor session and explicitly set `TCC_COUNTERS` for each monitor child, so
the earlier environment-variable override is fixed.

49 inventory-advertised TCC counters were attempted, 2 independent runs each:
98 expected runs; 84 completed (42 counters x 2); 7 counters failed collection;
40 counters completed both runs. The mixed victim ran 16 randomized
active/idle slots of 250 ms, with read/write/copy/atomic kernels in every
active slot.

## Results by class

Status counts: `separated_all_runs=10`, `all_zero=32`,
`collection_failed=7`.

### Strong large response

| counter | active median delta / 20 ms | idle median delta / 20 ms | AUC (2 runs) | interpretation |
|---|---:|---:|---:|---|
| `TCC_BUSY` | about 8.0e8 | about 6.8e4 | 1.000, 1.000 | strong L2 busy signal; useful primary feature |
| `TCC_CYCLE` | 1.074e9 / 1.074e9 | 6.17e8 / 6.18e8 | 1.000, 1.000 | free-running L2 clock count; strong active/idle difference, but this is a clock/state counter, not a traffic-type fingerprint. Use for normalization, not as an independent workload class signature. |

The fact that TCC_CYCLE rises from about 0.62e9 to 1.07e9 increments per 20 ms
means absolute TCC_BUSY may contain a clock/activity-state component. Future
fingerprint features should use a busy fraction / normalization such as
`TCC_BUSY / TCC_CYCLE` (collected in the same session) as well as raw busy.

### Small, read-correlated responses

These are statistically separated but extremely small compared with the
workload size; several are identical in value and should not be treated as
independent evidence:

| counter | active median delta / 20 ms | idle | AUC min..median |
|---|---:|---:|---:|
| `TCC_REQ` | 2 | 0 | 0.9375..0.96875 |
| `TCC_READ` | 2 | 0 | 0.9375..0.9375 |
| `TCC_UC_REQ` | 2 | 0 | 0.9375..0.96875 |
| `TCC_MISS` | 2 | 0 | 0.9375..0.9375 |
| `TCC_EA_RDREQ` | 2 | 0 | 0.9375..0.96875 |
| `TCC_EA_RDREQ_DRAM` | 2 | 0 | 0.9375..0.96875 |
| `TCC_EA_RD_UNCACHED_32B` | 4 | 0 | 0.875..0.9375 |

These counts are only 2-4 per 20 ms despite the mixed 64 MiB read/write/copy
and 16 MiB atomic workload, and the 2-count group is identical. They are not
sufficiently informative or independent for a fingerprint; TCC_READ/TCC_REQ
are known to be tiny/aliased in device-counting.

### Modest level response

`TCC_EA_RDREQ_LEVEL`: active median delta about 574.25, idle 0, AUC
0.9375..1.000. This is a level-like counter (in-flight read requests), not a
small event count. It is the one additional read-side counter that might carry
some useful occupancy/concurrency information, but its response must be
confirmed against read-only/write-only/atomic-only workloads and with more
runs.

### All zero

32 counters returned exactly zero in both active and idle slots, including:

```text
TCC_BUBBLE
TCC_STREAMING_REQ, TCC_NC_REQ, TCC_CC_REQ, TCC_RW_REQ
TCC_WRITE, TCC_ATOMIC
TCC_HIT, TCC_PROBE, TCC_PROBE_ALL
TCC_WRITEBACK, TCC_NORMAL_WRITEBACK, TCC_ALL_TC_OP_WB_WRITEBACK
TCC_NORMAL_EVICT, TCC_ALL_TC_OP_INV_EVICT, TCC_TAG_STALL
TCC_EA_RDREQ_32B, TCC_EA_RDREQ_IO_CREDIT_STALL, ...
TCC_EA_WRREQ, TCC_EA_WRREQ_64B, TCC_EA_WRREQ_DRAM, ...
TCC_EA_ATOMIC, TCC_EA_ATOMIC_LEVEL, TCC_TOO_MANY_EA_WRREQS_STALL
```

In particular, none of the write/atomic counters showed a signal despite the
mixed victim's write and atomic kernels. This is a device-counting measurement
limitation/availability result, not evidence that those hardware events never
occurred. These counters should not be used in the fingerprint.

### Collection failed (not zero)

7 counters did not complete collection: `TCC_EA` and the six
`TCC_PERF_SEL_*` counters. They were advertised by the inventory catalog, but
failed through the device-counting sampler. Need their monitor errors before
claiming a cause; for now they are unavailable for this path.

## Practical conclusion

For the next workload-fingerprint round:

1. primary observable: `TCC_BUSY`;
2. collect `TCC_CYCLE` in the same monitor session to compute a busy fraction
   and to decouple clock state from busy work;
3. optionally keep `TCC_EA_RDREQ_LEVEL` as a read-concurrency feature;
4. do not build the feature set from `TCC_REQ`, `TCC_READ`, `TCC_MISS`,
   `TCC_UC_REQ`, EA read request counts, write/atomic counters, or HIT/MISS
   counters: the former are tiny and aliased, the latter are all zero in this
   path;
5. the earlier 9-class fingerprint failure remains: adding mostly-zero or
   tiny counters would not add useful information.

The next fingerprint experiment should probably test whether normalizing
TCC_BUSY by TCC_CYCLE improves separation between the existing workloads, and
whether TCC_EA_RDREQ_LEVEL distinguishes read-heavy workloads. Before the next
large campaign, send the victim.csv logs for TCC_WRITE/TCC_ATOMIC/TCC_BUSY and
the monitor.log for one failed counter to verify that all four kernels were
actually dispatched and to see the collection error type.

Raw summary: `results/tcc_counter_scope_screen_02/counter_scope_analysis/`.


## Follow-up status

The screen-02 result is exploratory: only two runs per counter, no sham runs,
and no automatic dispatch verification were available. The
larger confirmation campaign with matched sham controls and victim dispatch
verification is described in
`docs/tcc_counter_scope_confirm_protocol.md`. Until that runs, the status
above should not be used as the final reverse-engineering conclusion.
