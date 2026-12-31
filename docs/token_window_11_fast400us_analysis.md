# Token-window 11: single-GPU 3B, one-counter fast aggregate at 400 us

Dataset: `results/token_window_11_3b_single_gpu_busy_fast400us`, 5/5 complete.
Same Llama-3.2-3B Q8, single GPU, warmup=4, threads=4, 128 tokens, only
TCC_BUSY aggregate (`--fast-sample`), nominal period 400 us.

## Sampling density

| quantity | 500 us (dataset 09) | 400 us (dataset 11) |
|---|---:|---:|
| actual median sample spacing | 0.595–0.620 ms | **0.499–0.516 ms** |
| actual mean spacing | ~0.60 ms | **0.504–0.522 ms** |
| samples per steady token window (mean) | 7.98–8.47 | **9.44–9.98** |
| zero-sample steady windows | 0 (0/125 each) | **0 (0/125 each)** |
| maximum inter-sample gap | not recorded here | 10.7–14.1 ms (occasional host stall; outside steady windows in these runs) |

The expected real period reduction from 500 to 400 us was confirmed:
actual median is about 0.50 ms. All five runs had 125/125 steady windows
sampled at least 4 times; minimum samples per window 4/8/9/9/9; max 10–30.

## Signal

- steady per-window mean TCC_BUSY: **32.6–33.9e9 counts/s**;
- outside/idle median: **0.19–0.20e9 counts/s**;
- ratio: **166–170x** (still very large; idle floor is slightly higher at the
  shorter period).

## Periodicity

All five runs show an autocorrelation peak at **lag 10 samples**:

| run | peak autocorr | lag | expected token period | approximate lag time |
|---|---:|---:|---:|---:|
| r01 | 0.465 | 10 | ~5.0 ms | 10×0.503 = 5.03 ms |
| r02 | 0.791 | 10 | ~5.04 ms | 10×0.499 = 4.99 ms |
| r03 | 0.807 | 10 | ~5.17 ms | 10×0.516 = 5.16 ms |
| r04 | 0.715 | 10 | ~5.02 ms | 10×0.506 = 5.06 ms |
| r05 | 0.791 | 10 | ~5.05 ms | 10×0.503 = 5.03 ms |

Thus 400 us sampling recovered the token period in every run; the autocorr
peak is at exactly 10 samples ≈ 5 ms. FFT peaks vary between fundamental and
harmonics (e.g. ~199 Hz fundamental for r01/r02, higher harmonic energy in
r03/r05), so a robust segmentation method should not rely on a single FFT
maximum.

A simple valley detector still over-detects (137–189 valleys for 125 expected
steady windows; every true window is matched). This is again an algorithm
tuning problem, not a sampling-availability problem.

## Interpretation and choice

Both fast-aggregate settings are now valid:

- 500 us: actual ~0.60 ms, ~8 samples/token, zero missing windows;
- 400 us: actual ~0.50 ms, ~10 samples/token, zero missing windows.

400 us gives denser sampling but somewhat more fluctuations/over-detected
valleys; 500 us gave slightly higher autocorrelation in some runs. For the
formal sample, 400 us is acceptable and gives more points for boundary
estimation. Do not shorten further unless a stability sweep shows benefit;
the current data already contain a clear token period.

## Next

Formal 10-run collection at 400 us fast aggregate, then implement Stage-1
segmentation and evaluate blind token count/boundary errors against
token_windows.csv ground truth (leave-one-run-out). Keep the three-counter
fingerprint runs separate.
