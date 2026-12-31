# Token-window 07: single-GPU 3B, 500 us nominal, warmup 4

Dataset: `results/token_window_07_3b_single_gpu_500us_warmup`, 5/5 complete.
Same Llama-3.2-3B Q8, single GPU (`--victim-gpus 0`), `--warmup 4`,
`--period-us 500`, 32 generated tokens per run.

## Warmup worked

With warmup, the labelled window no longer includes the huge initial graph
reserve costs seen in datasets 05/06:

| dataset | prefill | decode 1 | decode 2 | steady decode |
|---|---:|---:|---:|---:|
| 06 single GPU, no warmup | 242–271 ms | 7.4–7.6 ms | 26.3–26.5 ms | 5.14 ms |
| 07 single GPU, warmup 4 | 13–15 ms | 7.1–9.8 ms | 7.0–12.6 ms | 5.1–6.4 ms |

So `llama_get_memory` / `llama_memory_clear(..., true)` warmup removes most of
the first-use overhead. The remaining early decode differences should still
be treated as startup transitions.

## 500 us nominal monitor is NOT reliable

Median epoch spacing was nominally reduced to ~0.95–0.99 ms, but the monitor
cadence collapsed in some runs:

- r01: mean steady-window samples ~0.86, 18/29 steady windows had zero
  samples; gaps between consecutive samples became many milliseconds;
- r04: mean steady-window samples ~0.79, 13/29 zero-sample windows;
- average intervals over 4 s were still ~1.0–1.7 ms in different runs, with
  large bursts of stalls.

This is consistent with host CPU scheduling contention: the llama victim
(and its sampler/host loops) competes with the monitor's sampling thread; at
500 us the monitor cannot reliably wake every period. Therefore **do not use
500 us nominal sampling for the formal dataset**.

## Warmup + stable runs still show the signal

In runs with acceptable cadence (e.g. r02/r03):

- steady decode per-window mean TCC_BUSY ~29–30e9 counts/s;
- outside idle ~0.16e9 counts/s;
- busy fraction per steady window ~0.546–0.548, idle ~0.003, ~180–200x;
- valleys matched 27/29 and 29/29 steady token windows for r02/r03;
- periodicity is still not uniform across runs: r03 autocorrelation was weak
  in the short trace even though valley matching was good.

The partial r01/r04 traces are not valid for evaluating signal strength or
boundary detection because of missing windows.

## Code change for the next experiment

Latest commit: `eb3acc7 Limit llama victim CPU threads to stabilize TCC monitor sampling`.

The victim now accepts an optional CPU thread count (`--threads`, default 4),
sets `ctx_params.n_threads` and `n_threads_batch`, and the runner passes it
through. Lower victim CPU contention should leave CPU scheduling room for the
monitor so ~1 ms nominal cadence is more stable without pushing period to
500 us.

Next experiment should use:

- single GPU (victim-gpus 0);
- warmup 4;
- period-us **1000**, not 500;
- threads **4** (compare with default if needed);
- n_predict **128** (longer steady region for period/valley estimation);
- runs **5** first, then 10+ if stable.

If thread-limited 1 ms sampling still has a large fraction of zero-sample
windows, next options are a slightly larger/slower model or a longer prompt
(larger KV cache) rather than shortening the monitor period.
