# TCC workload fingerprint v2: real results

Dataset: `results/tcc_workload_fingerprint_02`. 108/108 runs completed, 12 per
class, same nine workloads as dataset 01, one second each. The collector used
one monitor session with three counters: `TCC_BUSY`, `TCC_CYCLE`, and
`TCC_EA_RDREQ_LEVEL`. The inherited `TCC_COUNTERS` override was fixed.

Analysis: 200 ms windows, 100 ms stride, 50 ms trim, RandomForest,
StratifiedGroupKFold grouped by whole run. 538 windows across 108 runs.

## Strong positive result

Nine-class window accuracy:

| variant | features | accuracy | balanced accuracy | macro-F1 |
|---|---:|---:|---:|---:|
| `busy_only` | 27 | 0.962825 | 0.962550 | 0.962479 |
| `busy_fraction` | 40 | 0.990706 | 0.990741 | 0.990795 |
| `busy_cycle` | 53 | 0.990706 | 0.990741 | 0.990622 |
| `all3` | 82 | 0.990706 | 0.990741 | 0.990795 |

Run-level majority-vote accuracy for all3 is **107/108 = 99.07%**. The single
wrong run is `atomic_hist/r12`, predicted `gemm`.

All3 per-class report: only `atomic_hist` has recall 0.9167 (55/60 correct);
the five mistakes are all `atomic_hist -> gemm` windows. All other classes
have 1.000 F1. `gemm` precision is 0.9242 because those five atomic windows are
predicted gemm.

Window-size sensitivity (all3):

| window | windows | accuracy | macro-F1 |
|---|---:|---:|---:|
| 100 ms | 1216 | 0.990132 | 0.990135 |
| 200 ms | 538 | 0.990706 | 0.990795 |
| 500 ms | 214 | 0.990654 | 0.990896 |

The result is not tied to one window size.

## What actually drives it

Feature-group ablation on the same folds:

| feature set | accuracy | macro-F1 |
|---|---:|---:|
| busy_only | 0.9628 | 0.9625 |
| busy + busy-fraction | 0.9907 | 0.9908 |
| busy + busy-fraction + cycle | 0.9907 | 0.9906 |
| all3 | 0.9907 | 0.9908 |
| busy-fraction only | 0.9480 | 0.9475 |
| TCC_CYCLE only | 0.4740 | 0.4675 |
| TCC_EA_RDREQ_LEVEL only | 0.8513 | 0.8504 |
| busy + EA level | 0.9703 | 0.9701 |

The major gain over the v1 negative result is:
1. **cleaner TCC_BUSY data in v2** (busy_only itself is 96.3%);
2. adding **TCC_BUSY/TCC_CYCLE busy fraction** raises accuracy from 96.3% to
   99.1%.

`TCC_EA_RDREQ_LEVEL` alone carries some information (85.1%), but in this
dataset it adds no measurable accuracy on top of busy + busy-fraction. Its
delta/raw/ratio features have low importance in the all3 model. Keep it as an
optional descriptor, not the main feature.

Top all3 RandomForest features (MDI): `bf__q10` (0.076), `bf__q50` (0.073),
`busy__gini` (0.068), `bf__q90` (0.065), `busy__top8_share` (0.062),
`busy__top4_share` (0.059), `busy__top16_share` (0.058),
`busy__effective_channels` (0.053), `busy__top1_share` (0.051),
`busy__channel_cv` (0.050), `busy__channel_entropy` (0.049),
`bf__mean` (0.045). So the working signal is the **busy fraction and the
relative distribution across TCC channels**.

## Important v1/v2 discrepancy to resolve before a paper claim

Dataset 01 (single-counter `--fast-instances` TCC_BUSY) had only 26.3% nine-class
accuracy with the same busy_only feature definition. Dataset 02 has 96.3% for
busy_only. The direct cause is in the recorded TCC_BUSY magnitudes:

| dataset | idle median total delta per sample | active classes median per sample |
|---|---:|---:|
| v1 fast-instances | about 59.2 million | about 62-65 million |
| v2 multi-counter no-fast-instances | about 0.16 million median (one idle outlier at ~36.7 million) | about 47-67 million |

Thus v1's idle baseline was nearly as high as active workloads, making the
fingerprint nearly impossible; v2 idle is low as expected. This could be due
to the monitor collection mode (fast-instances vs multi-counter records), a
background GPU workload during v1, or another measurement-path difference. It
must be controlled before presenting v1 as a robust negative result or v2 as a
replicated fingerprint.

Required follow-up before a strong paper claim:
- run an independent v2 replication with a new seed/output directory;
- run a same-server/same-workload control comparing fast-instances single
  TCC_BUSY with non-fast three-counter TCC_BUSY to identify the baseline
  difference;
- check whether any other GPU process was active during the v1 campaign.

## Artifacts

`results/tcc_workload_fingerprint_02/fingerprint_analysis_v2/`:
`results.json`, `variant_comparison.csv`, `window_features_v2.csv`,
`classification_report_nine_class_all3.txt`, `confusion_matrix_nine_class_all3.csv`,
and `fig_v2_fingerprint.png`.
