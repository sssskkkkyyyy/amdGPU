# DMA size sweep 01: result and next stage

## Integrity and controls

The returned archive contains 64/64 completed runs across eight conditions, with 8 independent runs per condition and 16 populated windows per run. Both processes exited successfully in all runs. For all same-group paced size conditions, each peer batch moves 64 MiB over a 64 MiB host footprint. Actual median paced rates were 26.358 GB/s for 4 MiB operations and 26.399 GB/s for 8, 16, 32, and 64 MiB operations. Thus the observed size trend is not explained by a material difference in average transfer rate.

## Results

| Peer condition | Median active-minus-idle | Run bootstrap 95% CI | Positive runs | High-latency AUC | Peer rate |
|---|---:|---:|---:|---:|---:|
| Same-group, 4 MiB operations, paced | -0.121 us | [-0.620, -0.035] us | 1/8 | 0.191 | 26.358 GB/s |
| Same-group, 8 MiB operations, paced | +4.836 us | [4.757, 5.188] us | 8/8 | 1.000 | 26.399 GB/s |
| Same-group, 16 MiB operations, paced | +8.047 us | [7.677, 8.387] us | 8/8 | 1.000 | 26.399 GB/s |
| Same-group, 32 MiB operations, paced | +9.669 us | [9.584, 11.517] us | 8/8 | 1.000 | 26.399 GB/s |
| Same-group, 64 MiB operation, paced | +10.287 us | [9.884, 10.843] us | 8/8 | 1.000 | 26.399 GB/s |
| Same-group, 64 MiB operation, native rate | +11.678 us | [11.382, 12.686] us | 8/8 | 1.000 | 28.643 GB/s |
| Cross-group, 64 MiB operation, native rate | -0.187 us | [-0.671, -0.075] us | 0/8 | 0.172 | 28.738 GB/s |
| Sham | -0.001 us | [-0.059, 0.019] us | 4/8 | 0.539 | — |

At a nearly fixed 26.4 GB/s, latency rises from near zero at 4 MiB to 4.84 us at 8 MiB, 8.05 us at 16 MiB, and about 9.7–10.3 us at 32–64 MiB. Paired by randomized repeat block, the median contrast for 8 MiB minus 4 MiB was +4.907 us (7/8 blocks positive; run-bootstrap 95% CI [3.749, 5.575] us). The 16 MiB minus 8 MiB contrast was +3.290 us (8/8 positive; CI [2.216, 4.796] us), and 32 MiB minus 16 MiB was +2.062 us (8/8 positive; CI [1.352, 3.758] us). The 64 MiB paced condition did not reliably exceed 32 MiB (median paired contrast +0.280 us; CI [-1.228, 0.929] us), suggesting the response approaches a plateau near 32 MiB.

The 64 MiB native-rate condition exceeded the 64 MiB paced condition by a median paired +1.218 us (8/8 positive; CI [0.654, 2.284] us). Higher average rate therefore appears to add a smaller effect, while the operation-size trend remains when average rate is held near 26.4 GB/s.

## Cross-run detection check

As a post-hoc check, a single latency threshold was fit from repeats 1–4 and evaluated on repeats 5–8, using each known 3-second slot median as one prediction. Median test balanced accuracy was 0.50 for 4 MiB, 0.781 for 8 MiB, and 1.00 for 16, 32, and 64 MiB same-group conditions. Each of the four held-out runs scored 1.00 for 16 MiB and larger conditions. Cross-group 64 MiB and sham scored near chance (median 0.469 and 0.50). This is stronger than within-run AUC alone, but still assumes known slot boundaries and is not a blind message-decoding test.

The cross-group median is a small negative shift with a bootstrap interval below zero, but the high-latency classifier does not transfer above chance. Treat it as a secondary sub-microsecond observation; the main reproducible effect is the same-group positive shift from operations of 8 MiB and larger.

## Interpretation and next step

With total traffic and host footprint fixed, the positive probe shift appears when an individual same-group H2D operation reaches 8 MiB, grows through 32 MiB, and then levels off. It is absent in the cross-group control. This supports a transfer-granularity-sensitive contention channel on the MI210 shared path; it does not yet identify the exact PCIe/SDMA implementation detail or demonstrate victim-secret leakage.

The next security test should encode randomized bits as two equal-total-traffic patterns: 16×4 MiB for one symbol and 4×16 MiB for the other, each covering the same 64 MiB host span and paced to the same average rate. The attacker should use only probe timings, with a threshold trained on separate runs and labels hidden in held-out runs. Keep cross-group and sham controls. This directly tests whether transfer granularity can carry a decodable signal without changing total bytes or host footprint.
