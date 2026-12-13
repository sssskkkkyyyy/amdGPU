# tcc_pattern_visibility_03 results

The campaign completed 72/72 process runs on fpga05 using commit 491f68c. The 1 MiB control used the revised common kernel instruction path for both pattern labels. Eight independent processes were collected for each pattern and working set.

Cross-pattern comparison uses each process's median active-slot TCC_BUSY positive delta. Higher values corresponded to read_s. Held-out classification omitted one complete process run at a time and fitted a midpoint threshold using the remaining runs, provided their ranges were separable.

| Working set | read_t median | read_s median | AUC, S higher | Held-out accuracy |
|---|---:|---:|---:|---:|
| 1 MiB | 1.694e9 | 1.694e9 | 0.438 | no separable training fold |
| 16 MiB | 3.611e9 | 3.813e9 | 1.000 | 15/16 |
| 64 MiB | 4.570e9 | 4.856e9 | 1.000 | 16/16 |

At 1 MiB the two pattern ranges overlap substantially and the run-level AUC is close to chance. This is consistent with the repaired negative control. At 16 and 64 MiB every S run ranked above every T run in this campaign. Leave-one-run-out threshold accuracy was 15/16 and 16/16. Sham within-run TCC_BUSY AUC medians were 0.547 and 0.533 at 16 and 64 MiB.

The matching tcc_pattern_visibility_02 campaign also showed complete ordering at 64 MiB, with leave-one-run-out accuracy 16/16. Taken together, two campaigns support repeatable cross-process distinguishability for these synthetic patterns at a 64 MiB working set under the same-account, same-GPU conditions tested. This is a proof of concept for a controlled pattern side channel. It does not establish recovery of application secrets or cross-user exposure.

The sampler uses TCC_BUSY positive deltas in 100 ms sampling periods. TCC_BUSY reports pending-request cycles and is not windowable. The result is therefore a classifier over observed sample increments, not a calibrated physical cache occupancy measure. Both patterns issue the same logical number of reads, while their execution and request scheduling can differ. The 1 MiB control reduces concern about a generic label effect, but cannot identify which microarchitectural component causes the larger-working-set signal.

The updated runner now invokes the analyzer before creating the archive. The next batch should use a new seed and archive, repeat 1/16/64 MiB conditions, and evaluate a threshold frozen from this campaign on the new complete runs. Keep 1 MiB as a negative control and keep sham runs to detect drift.
