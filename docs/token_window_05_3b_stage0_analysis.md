# Token-window Stage 0 analysis: Llama-3.2-3B, 1 ms TCC monitor

Dataset: `results/token_window_05_3b_1ms`, 5/5 runs complete, each with 64
generated output tokens (1 prefill + 63 decode forward windows), fixed prompt
13 tokens, greedy decoding, ngl=99, monitor period=1000 us, device=0.
Counters: TCC_BUSY, TCC_CYCLE, TCC_EA_RDREQ_LEVEL.

## Token timing

Per run:

- prefill: 564–710 ms;
- first decode: 90–163 ms;
- second decode: 57–79 ms;
- steady decode (window>=3): median 5.61–5.68 ms/token, min 5.55–5.63 ms.

The monitor sampling interval was 1.42–1.47 ms, giving ~3.8 samples per
steady token window.

The prefill and first two decode windows are much longer than steady decode.
This is consistent with llama.cpp graph/runtime reserve on first use (the
1B smoke victim log showed `graph_reserve` and all four ROCm devices), not a
steady token-window characteristic. Exclude these startup windows, or add a
warmup before the labelled generation.

## TCC signal shape

Steady decode does **not** produce a constant busy plateau across the whole
host-side forward window. It produces a short TCC busy spike inside each token
window:

- outside all token windows (idle/generation gaps): median TCC_BUSY rate
  ~1.1e8 counts/s;
- per steady token window: usually one (sometimes two) samples above 1e9,
  with values around 10–30e9 counts/s; remaining samples in the window are
  near the idle level ~1.1e8;
- per-window mean TCC_BUSY rate for steady decode is ~9.3–9.9e9 counts/s.

Clock-normalized busy fraction (TCC_BUSY/TCC_CYCLE), per-window mean:

| run | steady decode median | outside/idle median | ratio |
|---|---:|---:|---:|
| r01 | 0.1708 | 0.00204 | 83.8x |
| r02 | 0.1774 | 0.00208 | 85.1x |
| r03 | 0.1804 | 0.00201 | 89.5x |
| r04 | 0.1853 | 0.00207 | 89.5x |
| r05 | 0.1842 | 0.00203 | 90.7x |

TCC_EA_RDREQ_LEVEL did not behave as a higher-in-decode signal in the 1B
smoke (inside/outside ratio ~0.75-0.8); it is not the primary feature for
token windows.

## Peak-detection sanity check

A simple threshold (TCC_BUSY rate > 1e9 counts/s) applied after the second
decode window, clustering high samples separated by <=2 sample periods:

| run | expected steady token windows | detected high clusters | matched token windows |
|---|---:|---:|---:|
| r01 | 61 | 59 | 60 |
| r02 | 61 | 57 | 58 |
| r03 | 61 | 60 | 60 |
| r04 | 61 | 59 | 59 |
| r05 | 61 | 58 | 59 |

This is a preliminary simple baseline, not a tuned segmentation result.
Threshold choice, smoothing, gap bridging and handling of the prefill/first
two startup windows need proper evaluation. It nevertheless shows that the
token-level spike signal is present and strongly above the idle floor.

## Interpretation

- H1/H2 have promising Stage-0 support: steady decode produces a repeatable
  short TCC spike once per token, and busy fraction is 84–91x above idle.
- The observable is a **spike**, not a sustained window plateau; a token
  window in software is longer (host-side start/end), while the GPU memory
  burst occupies a short part of it.
- The first prefill and two following decode steps are startup/transient
  windows and must be handled separately (or warm up before recording).
- The 1B smoke victim log reported ROCm0–ROCm3 compute buffers and graph
  splits, suggesting llama.cpp by default splits the model across multiple
  GPUs. The monitor sampled only device 0; this partial-view signal is still
  strong. Confirm this in the 3B victim log and, for a single-GPU threat
  model, force the victim to one GPU before the formal experiment.

## Next required control/experiment

1. Check whether llama.cpp used all 4 GPUs; add/set single-device selection
   (`llama_model_params.devices` / split mode) if needed.
2. Warm up graph/runtime before the labelled generation, or exclude first
   prefill+two decode windows in formal analysis (record both).
3. Formal 3B collection: at least 10 independent runs, fixed prompt, 64–128
   output tokens, 1 ms monitor (optionally 500 us), record device snapshots.
4. Implement proper Stage-1 window segmentation and report token count
   error, boundary error (within tolerance), precision/recall, and token-rate
   error using leave-one-run-out evaluation.
5. Vary prompt length/output length/models after the first clean replication.

Artifacts: `results/token_window_05_3b_1ms/` (raw compact traces,
token_windows.csv, plan/summary).
