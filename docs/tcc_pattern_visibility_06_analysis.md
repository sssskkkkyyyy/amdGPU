# tcc_pattern_visibility_06 results

This campaign completed 72/72 runs on fpga05 using commit dbb9cd1. It used a new seed and applied frozen thresholds trained from tcc_pattern_visibility_05.

| Working set | AUC, S higher | Within-campaign held-out | Frozen threshold from 05 |
|---|---:|---:|---:|
| 1 MiB | 0.672 | no separable threshold | unavailable |
| 16 MiB | 0.953 | no robust within-campaign threshold | 15/16 |
| 64 MiB | 1.000 | 16/16 | 16/16 |

At 64 MiB, the frozen threshold was 4.7001e9 TCC_BUSY positive-delta units. All eight read_t run medians were below the threshold and all eight read_s medians were above it. The ranges were 4.546e9–4.631e9 for read_t and 4.778e9–4.863e9 for read_s. Sham active-slot AUC median was 0.490.

This is the third successive campaign with 16/16 accuracy from a threshold trained on the preceding campaign at 64 MiB: campaign 04 tested the threshold from 03, campaign 05 tested 04, and campaign 06 tested 05. Together with the within-campaign held-out runs, the data support repeatable same-account, cross-process distinction of these two synthetic access patterns under the tested fpga05/MI210 setup.

The 16 MiB threshold trained on campaign 05 reached 15/16 in campaign 06, despite within-campaign threshold fitting being unstable. This suggests a weaker but potentially usable signal. The 1 MiB control remained inseparable by a frozen threshold. Do not treat its AUC ranking alone as successful classification.

All 72 monitor logs contain the ROCm warning that the device could not be locked for profiling without SYS_PERFMON and that counter readings may be inaccurate while system counter collection is degraded. The sampler process had CapEff zero but GPU device-node access. These results therefore characterize the observed behavior under this permission-limited mode. An authorized, exclusive-profiling comparison remains useful before making claims about counter accuracy outside this setup.

The next research step should move from distinguishing two hand-designed patterns to a victim whose memory-access pattern follows a data-dependent condition, while keeping the observer blind to that condition. Use the 64 MiB frozen classifier as the baseline and retain sham and 1 MiB controls. Evaluate on whole held-out victim runs. This will show whether the demonstrated primitive can reveal an input-dependent behavior rather than only label which synthetic kernel mode is active.
