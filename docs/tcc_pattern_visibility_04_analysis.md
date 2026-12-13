# tcc_pattern_visibility_04 results

The fourth campaign completed all 72 independent process runs on fpga05 using commit dfea15e. Its 1 MiB condition uses the common instruction path added for the negative control.

Within-campaign cross-pattern results use each process's active-slot median TCC_BUSY positive delta:

| Working set | AUC, S higher | Leave-one-run-out |
|---|---:|---:|
| 1 MiB | 0.656 | no separable training fold |
| 16 MiB | 0.969 | 0/1 held-out folds had a separable training threshold |
| 64 MiB | 1.000 | 16/16 |

The 1 MiB T and S ranges overlap and their sham AUC is 0.528. At 16 MiB, AUC remains high but the per-run distributions overlap, so a fixed threshold is not robust. At 64 MiB, all S medians exceed all T medians and leave-one-run-out classification is 16/16. The sham within-run TCC_BUSY AUC median is 0.475 at 64 MiB.

To test campaign-to-campaign transfer, we trained a fixed threshold on the eight read_t and eight read_s runs from tcc_pattern_visibility_03, then tested it on tcc_pattern_visibility_04. The threshold is midpoint(max(training T), min(training S)) and is computed only when those training ranges are separated.

| Working set | Frozen threshold | Training separated | Fourth campaign correct |
|---|---:|---:|---:|
| 1 MiB | unavailable | no | not evaluated |
| 16 MiB | 3.656e9 | yes | 14/16 |
| 64 MiB | 4.702e9 | yes | 16/16 |

This is stronger evidence than within-run activity detection. It shows a threshold fitted in a prior campaign distinguishes the synthetic 64 MiB patterns in a later campaign with a new randomized run order and seed. It remains a same-account controlled laboratory result using device-wide counters, not a demonstrated attack on a real secret-bearing application or across Unix users.

The strongest supported claim is repeatable cross-process distinction between two synthetic 64 MiB access patterns through the observed TCC_BUSY samples. The 16 MiB signal ranks well but has less stable threshold transfer. The 1 MiB negative control is near chance and does not provide a separable threshold.

Next, repeat a new campaign with a new seed and freeze the threshold from this fourth campaign. Keep all three sizes and sham controls, then evaluate the threshold on complete held-out process runs. This checks temporal transfer without tuning on the new results. See [the campaign protocol](tcc_pattern_visibility_01_protocol.md).
