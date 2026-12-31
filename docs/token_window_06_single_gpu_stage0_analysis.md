# Token-window Stage 0: single-GPU Llama-3.2-3B, 1 ms monitor

Dataset: `results/token_window_06_3b_single_gpu_1ms`, 2/2 runs complete.
The runner restricted only the llama victim to one ROCm device via
`ROCR_VISIBLE_DEVICES=0` / `HIP_VISIBLE_DEVICES=0`; monitor still saw all
devices and sampled device 0. `victim.log` confirms:

```text
llama_prepare_model_devices: using device ROCm0 ... (0000:68:00.0)
load_tensors: layer 0..N assigned to device ROCm0
```

So this is a genuine single-GPU local Llama-3.2-3B Q8 run (ngl=99).

## Timing

For each run, 32 generated tokens = 1 prefill + 31 decode windows.

- prefill: 242–271 ms;
- decode 1: 7.4–7.6 ms;
- decode 2: 26.3–26.5 ms;
- steady decode (window >=3): median 5.14 ms/token;
- monitor actual interval: 1.446–1.476 ms → ~3.5–3.9 samples per steady token.

Even on one GPU, the first three forward windows are not all steady (decode2
is ~5x steady). Warmup or explicit exclusion of prefill and initial decode
windows is still needed.

## Signal shape on one GPU

TCC_BUSY during steady decode is now a **sustained high-busy region**, not the
short isolated spike seen when llama.cpp split layers across four GPUs and the
monitor watched one shard:

- per-window mean TCC_BUSY rate, steady decode: median ~30.1e9 / 31.4e9
  counts/s;
- outside all token windows idle: median ~0.11e9 counts/s;
- ratio ~275x / 288x;
- clock-normalized busy fraction per steady window: median ~0.578 / 0.583;
  idle ~0.00204 / 0.00205 → ~283x.

Within the steady plateau, the sample rates show a **periodic dip near the
token boundary**:

```text
per token (5.14 ms): rate falls around ~20-25e9 at the start/boundary,
then rises to ~34e9 for the rest of the token window;
sampling at ~1.45 ms gives ~3-4 samples/token, with the low sample recurring.
```

So token boundaries in single-GPU mode must be detected from the periodic
waveform/valleys, not from idle gaps or simple high thresholds. In the
four-GPU split mode, GPU0 only saw short spikes per token, which was a
different partial-view signal.

## Preliminary periodicity/valley check

For r01 steady decode (29 windows, 108 samples):

- autocorrelation at lag4 = 0.745;
- top FFT peak at ~181.9 Hz (55% of band power after mean removal), close to
  the 1/5.14 ms ≈ 194 Hz token frequency (sampling/phase resolution limits);
- simple valley detection: 28 valleys vs 29 expected token windows; all 29
  windows matched a detected valley within tolerance.

For r02:

- periodicity was weak in this short 1 ms trace (FFT top ~183.9 Hz only 5.9%
  of band power; autocorrelation lag4 ≈0.008);
- valley detection gave 17 valleys vs 29 windows; 25/29 matched within
  tolerance; two steady windows had zero samples due the ~1.45 ms sampling
  interval versus 5.14 ms token period.

This makes sampling density the immediate bottleneck: 1 ms nominal (~1.45 ms
actual) is too close to a 5.14 ms token to reliably recover every boundary.
Try **period-us 500** with the same model and single GPU. If the actual
interval drops to ~0.9–1.0 ms, each token will have ~5–6 samples and the
periodic waveform should be easier to recover. Also test a larger model or
shorter context only after the sampling test.

## Current status and next experiment

H1/H2 are supported in the single-GPU setting: steady decode is a clear
high-busy region and contains a token-periodic low-rate dip. Exact token
boundary recovery is not yet solved; the 1 ms sampling is marginal and r02
showed weak periodicity.

Next:

1. collect 3B single-GPU at `--period-us 500`, 5 runs, 32 generated tokens
   (same prompt) as a sampling-density test;
2. add warmup (after checking the `llama_memory_clear`/`llama_get_memory`
   API) or keep excluding prefill + first two decode windows;
3. then formal 10-run collection and leave-one-run-out segmentation metrics.

Artifacts: `results/token_window_06_3b_single_gpu_1ms/`.
