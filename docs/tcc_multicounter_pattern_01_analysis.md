# TCC multi-counter pattern campaign 01

## Protocol and data integrity

The archive completed 32/32 runs: eight each of training target, held-out target, 1 MiB negative control, and sham. Each run had 32 balanced one-second slots. The observer sampled `TCC_BUSY`, `TCC_HIT`, and `TCC_MISS`; the victim used a separate process and selected `read_t` for bit0 or `read_s` for bit1. The monitor received no labels. Thresholds were fitted from target-training run-level medians only.

All 1,024 slots per counter passed coverage. `TCC_BUSY` had no recorded resets; `TCC_MISS` had one reset in one run. Every monitor log reported that it could not lock the profiling device because `SYS_PERFMON` was unavailable and warned that PMC readings may be inaccurate.

## Results

| Counter | Held-out target median AUC, direction aligned | Held-out frozen-threshold BA | Controls | Interpretation |
|---|---:|---:|---|---|
| `TCC_BUSY` | 1.000 (95% run-bootstrap CI [1.000, 1.000]) | 1.000 | Negative and sham median BA 0.500 | Strongest usable feature in this campaign. |
| `TCC_MISS` | 0.699 ([0.635, 0.725]) | 0.609 ([0.563, 0.625]) | Negative BA 0.500; sham BA 0.469 | Some target ordering signal, but the frozen threshold transfers weakly and is much worse than BUSY. |
| `TCC_HIT` | Not available | Not available | Not available | All 1,024 slot features were exactly zero; threshold fitting was impossible. |

`TCC_HIT` was enumerated as a 32-instance counter by the sampler, but it returned zero values in this run. This is a measurement failure or limitation to investigate; it is not evidence that the GPU generated no L2 hits.

The `TCC_MISS` training threshold selected bit1 as higher, but training run-level performance was weak (median direction-aligned AUC 0.579; median BA 0.500). Held-out target ordering was better, yet the frozen threshold reached only 0.609 median BA. Negative and sham controls remained near chance. Do not combine MISS with BUSY based on this dataset alone.

## Sampling overhead

For a representative target run, the unique sample-start interval was median 1.319 ms, p95 1.365 ms, and maximum 55.054 ms. The counter API call was median 0.112 ms, p95 0.155 ms, and maximum 29.725 ms. The 1-second pattern slots retained adequate coverage, but multi-counter collection adds overhead and outliers.

## Conclusion and next step

For one-second `read_t`/`read_s` symbols, `TCC_BUSY` remains the best validated counter. The campaign has not tested a combined classifier; since BUSY already classified every held-out slot correctly, a combined model has no accuracy headroom at this symbol duration. MISS may be useful at shorter durations or for cache-mechanism evidence, but needs a focused follow-up.

Run a short `TCC_HIT`-only known-workload campaign before another full multi-counter campaign. If it still returns only zeros, test the counter with the profiling path that produced nonzero HIT counts and resolve the profiling-lock limitation before using it as an attack feature.
