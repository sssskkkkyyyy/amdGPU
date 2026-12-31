# Token-window 12: formal 10-run single-GPU 3B fast400 dataset and first blind detector

Dataset: `results/token_window_12_3b_single_gpu_busy_fast400us_10runs`,
10/10 complete. Llama-3.2-3B Q8, single GPU (`--victim-gpus 0`),
warmup=4, victim `--threads 4`, n_predict=128, `--counters TCC_BUSY
--fast-sample`, nominal `--period-us 400`.

Each run has 128 output tokens: 1 prefill window (produces the first output
token) + 127 decode windows. The detector below targets the 127 decode
windows; the prefill window is not counted as a decode window.

## Sampling quality

| quantity | formal dataset 12 |
|---|---:|
| actual median sample spacing | 0.491–0.513 ms |
| mean actual spacing | 0.500–0.518 ms |
| steady decode windows/run | 125 (window index >=3) |
| mean samples per steady window | 9.63–10.14 |
| zero-sample steady windows | 0 in all 10 runs |

Thus the formal dataset has ~10 samples/token and no missing steady token
windows. Actual token periods are ~4.96–5.16 ms.

## Blind detector (trace only)

The detector uses only `trace_busy.csv`:

1. aggregate TCC_BUSY increment → rate in counts/s;
2. adaptive active threshold = max(10 × median(rate), 0.2 × p90(rate)); take
   the first-to-last above-threshold interval as the active generation span;
3. mean-remove the active rate trace; autocorrelation over lags 1..18;
   choose the smallest lag >=5 with autocorr >= max(0.30, 0.5 × max autocorr)
   as the fundamental token period. This avoids the period-doubling lag 21
   that a plain argmax selected for some runs. All ten runs selected lag 10;
4. smooth with a 3-sample uniform filter; detect valleys with
   scipy `find_peaks(-smoothed, distance=round(0.7*period_samples),
   prominence=0.5*std(smoothed))`;
5. evaluate matched decode windows using `token_windows.csv` (ground truth
   only after detection). Matching tolerance is half the median decode period
   (~2.5 ms). Boundary error is signed to the true window start.

Implementation: `scripts/analyze_llama_token_window.py`.
Outputs: per-dataset `token_window_analysis/report.txt`, `results.json`,
`token_window_detection_summary.csv`, and per-run valley epoch CSV.

## Formal dataset 12 results

| run | autocorr period (samples) | detected valleys | matched / 127 | precision | recall | F1 | count error | median abs boundary error |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| r01 | 10 | 127 | 127 | 1.0000 | 1.0000 | 1.0000 | 0 | 0.703 ms |
| r02 | 10 | 127 | 127 | 1.0000 | 1.0000 | 1.0000 | 0 | 0.698 ms |
| r03 | 10 | 127 | 127 | 1.0000 | 1.0000 | 1.0000 | 0 | 0.689 ms |
| r04 | 10 | 128 | 126 | 0.9844 | 0.9921 | 0.9882 | +1 | 0.736 ms |
| r05 | 10 | 127 | 127 | 1.0000 | 1.0000 | 1.0000 | 0 | 0.676 ms |
| r06 | 10 | 127 | 127 | 1.0000 | 1.0000 | 1.0000 | 0 | 0.717 ms |
| r07 | 10 | 127 | 127 | 1.0000 | 1.0000 | 1.0000 | 0 | 0.705 ms |
| r08 | 10 | 127 | 127 | 1.0000 | 1.0000 | 1.0000 | 0 | 0.748 ms |
| r09 | 10 | 128 | 127 | 0.9922 | 1.0000 | 0.9961 | +1 | 0.662 ms |
| r10 | 10 | 127 | 127 | 1.0000 | 1.0000 | 1.0000 | 0 | 0.776 ms |

Aggregate:

```text
mean precision = 0.997656
mean recall    = 0.999213
mean F1        = 0.998431
exact token-count runs = 8/10 (r04, r09 had +1 extra valley)
mean count error       = +0.200 token/run
median boundary absolute error = 704 us
```

The detector recovers the token period as 10 samples ≈ 5.0 ms in every run
without using ground truth. Mean recall is 99.9% at a ±half-period matching
tolerance; the remaining imperfection is mostly an extra valley in two runs,
not missed tokens.

## Independent validation on dataset 11

The same detector (no retuning) was run on
`results/token_window_11_3b_single_gpu_busy_fast400us` (5 earlier 400us runs):

```text
mean precision = 0.998437
mean recall    = 0.998425
mean F1        = 0.998425
exact-count runs = 3/5 (r01 -1 det, r02 +1 det; others exact)
mean count error nominal; median boundary abs error = 693 us
```

This is an out-of-sample check on a separate collection and preserves the
strong performance (F1 ≈ 0.998, boundary offset ≈ 0.7 ms). It suggests the
detector is not specific to dataset 12.

## Interpretation

- With single-GPU 3B fast aggregate TCC_BUSY at 400 us (~0.5 ms actual), a
  very simple TCC-only period + valley detector recovers decode token windows
  with F1 ≈ 0.998 on 10 formal runs and an independent 5-run dataset.
- This is now a **positive end-to-end token-window side-channel result** for
  the tested setting: from raw TCC_BUSY alone, detect ~10-sample token
  periodicity, locate one valley per decode window, and estimate token count
  nearly exactly.
- The detector does not recover token IDs/text; it identifies timing windows
  (and token boundaries/counts).
- Caveats: one model (3B Q8), one prompt (13 tokens), one GPU, greedy
  generation, 128 output tokens, clean device and fixed warmup; boundary
  definition is the start time of the host-side `llama_process` window; count
  can be off by one valley in a minority of runs. The period estimator needs
  the autocorr fundamental rule to avoid period doubling. Parameters were
  tuned on this configuration, so further held-out prompt/model/length tests
  are needed before claiming general accuracy.
- Prefill is excluded from the 127 decode-window target. The first output
  token comes from prefill and is not counted as a decode window.

## Next

1. test a different prompt length and a different model/output length using
   the same collector and detector; report per-setting F1/count/boundary.
2. test non-greedy or varied outputs to confirm that timing periodicity is
   not tied to a particular token sequence.
3. report the Stage-1 detector with leave-one-run-out / cross-condition
   evaluation and clearly state the ±half-period tolerance.
4. preserve the v3 workload fingerprint (97.00%) as the separate formal
   result; this token-window result is a new separate task.

## Figures

Generated by `scripts/plot_token_window_figures.py` into `figures/token_window/`:

- `fig01_trace_and_detection_example.png`: full r01 trace and a 35 ms zoom
  with ground-truth token windows and blind detected valleys.
- `fig02_sampling_density.png`: actual monitor interval, samples per token,
  and zero-sample window fraction across the 3-counter and aggregate modes.
- `fig03_periodicity_and_detection.png`: autocorrelation curves for all 10
  formal runs and token-count errors per run with summary metrics.
- `figure_data_summary.json`: exact underlying summary numbers for figure 2.

