# TCC_BUSY workload fingerprint, dataset 01: baseline result

Dataset: `results/tcc_workload_fingerprint_01`, 108 independent runs, 12 per
class, 9 classes, one second each, nominal 1 ms TCC_BUSY sampling. All 108
completed. The real traces (not the synthetic smoke fixture) were analyzed
locally with the committed analysis script.

## Main result

With 200 ms windows, 100 ms stride, 50 ms trimming, permutation-invariant
features, RandomForest, and StratifiedGroupKFold grouped by whole run:

- 537 windows;
- window accuracy **26.26%**, balanced accuracy 26.28%, macro-F1 **0.2545**;
- run-level majority-vote accuracy **25.93%** (28/108).

Nine-class chance is 11.1%. The result is above chance but far from a usable
workload fingerprint. It is a negative/baseline result, not a fingerprint
success.

Per-class window F1 in the nine-way task:

| workload | F1 |
|---|---:|
| atomic_hist | 0.762 |
| conv | 0.341 |
| transpose | 0.284 |
| reduction | 0.200 |
| gemm | 0.189 |
| idle | 0.175 |
| copy | 0.114 |
| random | 0.114 |
| vector_add | 0.112 |

Only `atomic_hist` is meaningfully recognized; most memory-streaming and
compute workloads are heavily confused.

## Window-size sensitivity

| window / stride | windows | window accuracy | macro-F1 | run-level accuracy |
|---|---:|---:|---:|---:|
| 100 / 50 ms | 1205 | 27.72% | 0.27497 | 32.41% |
| 200 / 100 ms | 537 | 26.26% | 0.25454 | 25.93% |
| 500 / 100 ms | 213 | 24.41% | 0.23853 | 21.30% |

Changing the window does not produce a usable nine-class result. The 100 ms
window raises run-level accuracy somewhat, but still to only about one third.

## Coarse groups are more separable, but still limited

Using the same window features and grouped fold structure:

| task | window accuracy | window balanced acc | window macro-F1 | run accuracy | run balanced acc |
|---|---:|---:|---:|---:|---:|
| atomic_hist vs rest | 94.2% | 77.4% | 0.824 | 90.7% | 62.0% |
| idle vs all active | 88.8% | 53.0% | 0.529 | 88.0% | 49.5% |
| idle / atomic_hist / conv | 68.5% | — | 0.685 | — | — |
| idle / atomic_hist / conv / transpose | 49.0% | — | 0.501 | — | — |

The high ordinary accuracy of "atomic vs rest" is partly class imbalance; its
balanced accuracy is lower (run-level 62.0%). "Idle vs active" ordinary accuracy
is also misleading: the model mostly predicts active, and balanced accuracy is
near chance. Coarse atomic/non-atomic detection is the only moderately
supported direction so far.

## Why the full class fingerprint is weak

The aggregate TCC_BUSY rate is large even for idle and the active workloads are
close to one another. Per-run mean total busy rates (million counter increments
per second, mean +/- one standard deviation across 12 runs):

| workload | mean M/s | std M/s |
|---|---:|---:|
| idle | 42.86 | 7.21 |
| atomic_hist | 46.13 | 1.82 |
| copy | 46.23 | 2.41 |
| vector_add | 46.58 | 1.06 |
| random | 46.62 | 1.56 |
| transpose | 47.87 | 1.34 |
| gemm | 47.99 | 1.14 |
| reduction | 48.25 | 1.53 |
| conv | 48.50 | 1.22 |

The class distributions overlap substantially. The per-channel busy values are
also nearly flat, and channel-index identity is not stable across allocations:
within-class mean pairwise correlation of per-run 32-channel mean profiles was
only 0.09-0.28 (some pairs negative). That is why the baseline uses
permutation-invariant features; an image/CNN over fixed channel indices is not
justified by this dataset.

A whole-run waveform check (log-sampled total rate, normalized temporal shape,
FFT shape and amplitude combinations) also stayed at 12-19% run-level accuracy.
The failure is therefore not just the particular handcrafted window feature
set.

## Interpretation

TCC_BUSY is an L2 busy-cycle count, not a request/sector/type counter. With these
workloads it observes nearly saturated L2 activity; it does not expose enough
distinct behavior to separate nine large streaming/compute workloads. It can
partly separate atomic traffic from the rest, but this is not yet a strong
general workload-class fingerprint.

## Recommended next step

Do not present this dataset as a successful nine-class fingerprint. The next
useful experiment should add richer TCC signals rather than only changing the
classifier:

1. collect additional TCC counters in the same labeled-run design, especially
   `TCC_READ_SECTORS`, `TCC_WRITE_SECTORS`, `TCC_IB_REQ`, and other available
   request/sector counters; inspect the ROCm MI200 counter list before choosing;
2. make the workload set span clearly different L2/HBM behavior: cache-resident
   small working set, HBM streaming, read-only, write-only, pure-compute with
   minimal memory traffic, atomics, and varying working-set sizes;
3. keep the coarse `atomic vs non-atomic` question as a separate hypothesis;
   do not treat the imbalanced idle-vs-active accuracy as solved;
4. consider testing faster sampling (e.g. 200-500 us), since the current
   effective trace had about 650-810 samples per nominal 1 s and kernel launch
   periodicity may be aliased at 1 ms.

Artifacts in the workspace:
`results/tcc_workload_fingerprint_01/fingerprint_analysis/`.

Key files: `results.json`, `report.txt`, `confusion_matrix.csv`,
`feature_importance.csv`, `run_predictions.csv`, `fig_real_fingerprint_baseline.png`.
