# TCC workload fingerprint: clean-GPU independent replication (dataset 03)

Dataset: `results/tcc_workload_fingerprint_03_clean`.
108/108 runs complete (12 per class, nine classes), device=0, one second per
run, seed 20261231. The user reported the GPUs were free before this campaign;
the uploaded trace archive did not include the `amd-smi` snapshots, so the
clean-GPU condition is based on that report rather than a tracked artifact.

Analysis: identical to v2 — TCC_BUSY/TCC_CYCLE/TCC_EA_RDREQ_LEVEL,
200 ms windows, 100 ms stride, 50 ms trim, RandomForest, StratifiedGroupKFold
grouped by whole run. This is an independent collection with a new seed.

## Replication result

| variant | features | accuracy | balanced acc | macro-F1 |
|---|---:|---:|---:|---:|
| `busy_only` | 27 | 0.919355 | 0.918981 | 0.915971 |
| `busy_fraction` | 40 | 0.949309 | 0.949074 | 0.947423 |
| `busy_cycle` | 53 | 0.960829 | 0.960648 | 0.960363 |
| `all3` | 82 | **0.970046** | 0.969907 | **0.969692** |

Windows=434. Run-level majority-vote accuracy for all3 = **107/108 =
99.07%**. The only wrong run is `conv/r05`, predicted `reduction`.

Comparison with original v2:

| dataset | windows | busy_only | busy_fraction | busy_cycle | all3 | run-level all3 |
|---|---:|---:|---:|---:|---:|---:|
| v2 (original) | 538 | 96.28% | 99.07% | 99.07% | 99.07% | 107/108 |
| v3 clean replication | 434 | 91.94% | 94.93% | 96.08% | 97.00% | 107/108 |

The exact 99.07% window accuracy is not reproduced; the independent result is
**97.00%** window accuracy and **99.07% run-level**. The ordering and main
conclusion are reproduced: all3 is the best feature set, and the three-counter
signal is strong across independent collections.

## Per-class all3 result

Only `conv`, `copy`, and `vector_add` have recall below 1.0:

- `conv`: 44/48 correct, 4 misclassified as `reduction` (recall 0.9167,
  precision 0.9778);
- `copy`: 44/48 correct; 1 -> conv, 1 -> random, 2 -> vector_add (recall 0.9167,
  precision 0.9167);
- `vector_add`: 43/48 correct; 4 -> copy, 1 -> random (recall 0.8958,
  precision 0.9556);
- `atomic_hist`, `gemm`, `idle`, `random`, `reduction`, `transpose`: F1 = 1.0.

## Window sensitivity

| window | windows | busy_only accuracy | all3 accuracy | all3 macro-F1 |
|---|---:|---:|---:|---:|
| 100 ms | 1065 | 90.33% | 96.53% | 0.9648 |
| 200 ms | 434 | 91.94% | 97.00% | 0.9697 |
| 500 ms | 110 | 84.55% | 97.27% | 0.9721 |

At 500 ms only 110 windows across 106 runs remained, but all3 still reached
97.27%. The three-counter advantage over busy-only is largest at 500 ms
(84.55% to 97.27%).

## Interpretation

- The v2 strong result is **replicated on an independently collected clean-GPU
  dataset**, though at a lower window-level accuracy (97.0% vs 99.1%).
- On this replication, all three counters add value: busy_only 91.9%,
  +busy-fraction 94.9%, +cycle 96.1%, +EA level 97.0%. This differs from the
  original dataset where EA added no gain on top of busy + fraction; the
  independent data support keeping all three, while acknowledging their
  relative contribution is dataset-dependent.
- Run-level recognition is 107/108 in both datasets; per-window mistakes are
  concentrated among streaming memory kernels (conv/copy/vector_add vs
  reduction/copy/random).
- The v1 negative result (26.3%) is consistent with its high idle/busy
  background and the later evidence of other GPU tenants. A same-session
  fast-instances vs multi-counter control is still the cleanest way to resolve
  the v1/v2 acquisition-mode difference, but the new independent replication
  strengthens the v2 fingerprint itself.

Artifacts: `results/tcc_workload_fingerprint_03_clean/fingerprint_analysis_v2/`
(`results.json`, `variant_comparison.csv`, `window_features_v2.csv`,
`classification_report_nine_class_all3.txt`, confusion matrix,
`fig_v2_clean_replication.png`).
