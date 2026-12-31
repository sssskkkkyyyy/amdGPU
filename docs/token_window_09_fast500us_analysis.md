# Token-window 09: single-GPU 3B, one-counter fast aggregate at 500 us

Dataset: `results/token_window_09_3b_single_gpu_busy_fast500us`, 5/5 complete.
Llama-3.2-3B Q8, single GPU, warmup=4, victim threads=4, 128 generated tokens,
`--counters TCC_BUSY --fast-sample`, nominal `--period-us 500`.

## Sampling-density bottleneck resolved

Because the monitor emitted one aggregate row per sample instead of 96 rows
(three counters × 32 records):

| quantity | result |
|---|---:|
| actual median sample spacing | **0.595–0.620 ms** |
| steady windows per run | 125 |
| mean samples per steady window | **7.98–8.47** |
| zero-sample steady windows | **0 in all 5 runs** |
| max samples in a window | 9 (one slower window: 25/26) |

This is the first dataset where every steady token window was sampled
multiple times in every run. The three-counter 1 ms and 500 us runs did not
achieve this.

## Signal magnitude

- per-window mean TCC_BUSY steady decode: **31.7–33.2e9 counts/s**;
- outside/idle median: **0.16–0.17e9 counts/s**;
- ratio: **193–206x**.

The signal is still a high-busy decode plateau; the periodic boundary valley is
now sampled densely enough to recover.

## Periodicity recovered in all five runs

For the steady decode region (window>=3), after mean removal:

| run | autocorr peak (lag) | peak value | FFT top peaks |
|---|---:|---:|---|
| r01 | lag 9 | 0.792 | 192.3 Hz; harmonic 384.7 Hz |
| r02 | lag 8 | 0.711 | 196.1 Hz; harmonic 590 Hz |
| r03 | lag 8 | 0.716 | 393.6 Hz; 195.2 Hz present |
| r04 | lag 9 | 0.868 | 186.6 Hz; harmonic 373.2 Hz |
| r05 | lag 9 | 0.625 | 191.4 Hz |

The expected token frequency is 1/5.0 ms ≈ 200 Hz; the recovered peaks
(~187–196 Hz) match within the short-window / lag resolution. The autocorrelation
peak at lag 8–9 samples is ~0.6 ms × 8–9 ≈ 4.9–5.4 ms, exactly the token
period.

This resolves the earlier problem: at 500 us fast aggregate sampling, the
token-period modulation is detectable in **all five runs**, not only in the
lucky r05.

## Simple valley check

A generic valley detector (scipy find_peaks on -TCC_BUSY) over-detects
some small fluctuations:

| run | detected valleys | expected steady token windows | windows matched |
|---|---:|---:|---:|
| r01 | 155 | 125 | 125 |
| r02 | 131 | 125 | 125 |
| r03 | 128 | 125 | 125 |
| r04 | 127 | 125 | 125 |
| r05 | 142 | 125 | 125 |

Every expected window is matched by a detected valley, but the raw detector
has 2–30 extra false valleys. Threshold/prominence and cycle consistency need
to be tuned in Stage 1; this is now a segmentation-algorithm problem, not a
sampling-data-availability problem.

## Status and next steps

**Stage 0 is now a positive result for single-GPU LLM token windows:**
- single counter fast aggregate at 500 us gives ~8 samples/token with zero
  missing windows;
- decode busy and token periodicity are clear in all five runs.

Next:
1. run formal **10 runs** with the same fast-aggregate settings for a proper
   held-out evaluation;
2. implement Stage-1 segmentation (autocorr/FFT period estimation, band-pass
   and valley detection or matched filter) using only the TCC trace during
   inference;
3. report token-count error, boundary error, precision/recall, and token rate
   under leave-one-run-out;
4. then vary prompts/output lengths/models, and keep the multi-counter
   fingerprint experiments separate.
