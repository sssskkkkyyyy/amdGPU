# Token-window 08: single-GPU 3B, threads=4, 1 ms, 128 tokens

Dataset: `results/token_window_08_3b_single_gpu_1ms_t4_128`, 5/5 complete.
Llama-3.2-3B Q8, single GPU, warmup=4, victim threads=4, monitor period
1000 us, n_predict=128.

## Timing/cadence

- warmup worked: labeled prefill 13–29 ms (most 13–15 ms), steady decode
  median 5.13–5.41 ms/token.
- Monitor actual median spacing remained **1.42–1.47 ms** despite threads=4.
- Zero-sample steady windows (out of 125 decode windows >=3 per run):
  - r01: 9; r02: 8; r03: 1; r04: 1; r05: 0.
- Mean samples per steady window: r01 2.97, r02 3.30, r03 3.35, r04 3.51,
  r05 3.70.

Limiting llama CPU threads did not bring monitor cadence toward 1 ms; the
overhead of 3 counters × 32 records per sample likely dominates, not only
victim CPU contention.

## Signal magnitude remains strong

Steady-window TCC_BUSY mean rate ~30–31e9 counts/s versus idle ~0.11e9; busy
fraction ~0.58 versus idle ~0.002 — still ~200–300x separation.

## Boundary periodicity was not uniformly recovered

Using the steady busy-rate trace:

- r01: weak autocorrelation/FFT; valley detector poor (58 valleys, 75/125
  window matches);
- r02: weak periodicity (109 valleys, 95/125 matches);
- r03: modest lag4 autocorr ~0.37 / FFT ~189 Hz; 118 valleys, 123/125
  matches;
- r04: weak-to-modest lag4 ~0.31 / FFT ~180 Hz; 121 valleys, 124/125;
- r05: strong lag4 ~0.74 / FFT ~177 Hz; 125 valleys, 125/125 matches.

The simple valley matching metric is generous (one valley can match multiple
windows), so these are only sanity checks. The key finding is that at ~1.45 ms
sampling, token-period recovery is **run-dependent**: phase alignment and
sample density matter, not just signal strength.

## Next experiment

Do not push all three counters harder. For token-window detection the only
required signal is total TCC_BUSY; collect one counter in fast aggregate mode:

```text
counters = TCC_BUSY
--fast-sample
--period-us 500
--warmup 4 --threads 4
--victim-gpus 0
--n-predict 128
```

`--fast-sample` makes the monitor emit one aggregate row per sample rather
than 96 rows (3 counters × 32 records), greatly reducing host overhead. The
new runner supports `--counters` and `--fast-sample`; a single-counter
aggregate trace is stored in slot0 of trace_busy.csv.

If fast single-counter 500 us sampling gives a stable ~0.5–0.7 ms cadence,
each ~5.2 ms token gets ~8–10 samples, which should make the periodic valley
much easier to recover. If it still stalls, use 1 ms fast aggregate or a
slower/larger model. TCC_CYCLE/EA can be collected in a separate run for
normalization/fingerprint features, but are not required for token-window
evidence.
