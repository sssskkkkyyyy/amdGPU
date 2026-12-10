# TCC device-counter visibility confirmation 01

## Conclusion

The confirmation campaign completed all 16 runs. Under the same account and GPU-device permissions as pilot 02, a `TCC_BUSY` threshold learned only from pilot 02 separated the new victim's 500 ms read/idle slots in all 8 held-out read runs. That is **0 observed symbol errors in 256 held-out active/idle symbols**, or a nominal measured-window rate of 2 bit/s at 500 ms per symbol. The 8 sham runs remained at baseline. This is a controlled, coarse binary activity-channel proof of concept for a non-root account **with GPU device access** on this MI210 setup.

It does not establish secret-dependent recovery or cross-UID listening: it tests a known large read kernel against idle, with the same UID for sampler and victim. Since same-UID processes generally share an OS security identity, this is a channel primitive demonstration rather than evidence of a cross-user security-boundary break. The profiler warning about missing `SYS_PERFMON` appeared in all 16 runs and remains a measurement-quality caveat.



## Completeness and setup

- `complete.json` reports 16/16 runs complete: 8 `read`, 8 `sham`.
- Every run has 32 balanced randomized 500 ms slots, 170 counter samples, and 16,320 counter-record rows (3 counters × 32 records × 170 samples). Read runs repeatedly dispatched the same 64 MiB read kernel; each active slot had 2,316–2,378 dispatches. Sham launched no kernels.
- **Instance-coordinate metadata is not validated in this archive.** Every row's `dimensions` field says `DIMENSION_INSTANCE=0`; the collector used for this campaign initialized the position to zero and ignored the return status of `rocprofiler_query_record_dimension_position`. It also did not save each raw record ID. The follow-up [metadata check 02](tcc_counter_visibility_metadata_run_02_analysis.md) used the instrumented logger: it found dimension ID 7 with extent 32, status 0 (success), but position 0 for every row; raw record IDs were identical across the 32 rows of each counter. Thus the device-counting path returns 32 values but the current API query does not label them. The device-wide result above is unaffected because the analysis sums all records for each counter.
- The sampler used EUID 46190, `CapEff=0000000000000000`, `video` group membership, and read/write access to `/dev/kfd` and render nodes. This is the same-account process-boundary test with GPU-device access, not a test of an account denied access to the GPU nodes.
- All 16 monitor logs report that profiling could not lock the device without `SYS_PERFMON` and that PMC values may be inaccurate. Samples were returned successfully, but the warning must remain attached to the result.
- Aggregate raw values were monotonic across all 170 samples in every run. The positive differences between samples therefore represent per-interval increments; the raw cumulative series itself is dominated by elapsed time and is not a useful active/idle feature.

## Run-level results

The independent unit is the complete run. Each AUC compares 16 active with 16 idle slot medians; samples and slots are nested within a run.

| Feature | Read AUC, 8 runs | Read median | Sham AUC, 8 runs | Sham median (range) |
|---|---|---:|---|---:|
| `TCC_BUSY` positive delta | 1.000 in all 8 | **1.000** | 0.633, 0.449, 0.469, 0.512, 0.355, 0.535, 0.488, 0.516 | **0.500** (0.355–0.633) |
| `TCC_READ` positive delta | 0.875 in all 8 | 0.875 | 0.500 in all 8 | 0.500 |
| `TCC_REQ` positive delta | 0.875 in all 8 | 0.875 | 0.500 in all 8 | 0.500 |

For `TCC_BUSY`, the median read-run slot feature was 4,860,042,500 in active slots and 180,000 in idle slots. Across the sham runs, the corresponding medians were 181,513 and 181,582. These are sums across the 32 returned `TCC_BUSY` records; AMD defines `TCC_BUSY` in cycles. The confirmation active increment is roughly 27,000 times the idle increment in this setup.

`TCC_READ` and `TCC_REQ` again had identical traces. Their active-slot median increment remained only 4 per 100 ms sample, versus 0 in idle slots, despite thousands of read-kernel dispatches per active slot. They are not independent confirmations and should not be used to claim request-level measurement accuracy.

## Locked-threshold test across campaigns

As a post-hoc held-out check, a single threshold was calculated using only `tcc_counter_visibility_02` read runs: the midpoint between the pooled median active and idle `TCC_BUSY` positive-delta slot features. Training medians were 4,854,545,000 and 180,985.5; the fixed threshold was **2,427,362,992.75**. No labels or counter values from the confirmation campaign were used to set it.

Applied unchanged to all 32 slots in each confirmation run:

- **Read:** 8/8 runs classified all 16 active and 16 idle slots correctly (100% per-run accuracy; 0/256 symbol errors, empirical BER 0).
- **Sham:** all 8 runs were classified as idle throughout. This gives 0 false positives, but balanced accuracy is 0.5 because sham's active labels are randomized pseudo-labels and there is no victim activity to detect.

Each active/idle symbol occupies a 500 ms slot, giving a nominal measured-window rate of 2 bit/s. The receiver is given the experiment start time and slot duration, so synchronization overhead was not measured. This is a locked-threshold test across campaigns using the same GPU, account, victim kernel, and slot duration. It is exploratory rather than preregistered; it does not test a different workload, user ID, or concurrent GPU tenant. Per-run classification details are in [the threshold CSV](tcc_counter_visibility_confirm_01_threshold_validation.csv). The overall campaign takes longer than the symbol window because of run setup and sham controls.

Combining pilot 02 and this confirmation gives 11 read runs, all with `TCC_BUSY` positive-delta AUC 1.000. The 11 sham AUCs have median 0.500 and range 0.355–0.711. The confirmation set substantially reduces the chance that the original three-run pattern was a schedule-specific fluctuation.

## Research interpretation

1. **Counter-assisted coarse activity sensing is now a credible branch.** It is reproduced across 8 new independent read runs, sham stays centered around chance, and the pilot-trained threshold transfers to every confirmation read run.
2. **The permission claim remains narrow.** The sampler has no effective Linux capabilities, but it has `video` group membership and read/write access to GPU device nodes. The victim and sampler use the same UID, so this does not yet demonstrate leakage across a Linux user boundary. Cross-UID listening and access by users outside the GPU access group remain untested.
3. **This is a device-wide observation.** Device counting aggregates the GPU over a time window rather than attributing counts to a process. Other GPU activity can contribute noise or mimic the victim.
4. **A basic controlled binary channel is now demonstrated, but not secret recovery.** The victim's randomized active/idle schedule was recovered with 0 observed errors in 256 held-out 500 ms symbols. This is a nominal 2 bit/s activity channel in this controlled setup; it did not infer secret content or a real application's state.
5. **The AMD-specific value still needs a structure-aware result.** Aggregate busy detection alone is generic GPU utilization sensing. Before claiming that a counter-only observer distinguishes TCC access patterns, determine whether dimension ID 0 or a stable output-order ordinal can label the 32 returned values. The current query returns all-zero coordinates and repeated record IDs. After the ordering is validated, hold total work constant while the victim alternates between two access patterns and test a frozen classifier on held-out runs. This asks whether MI210's TCC record vector reveals more than “GPU active.”

## Recommended next steps

1. The first instrumented short run is complete, but the descriptor-ID query produced only zero positions and one repeated record ID per counter. The current sampler additionally probes dimension ID 0 (`dimension_zero_probe` column); run one more short diagnostic to resolve the API/documentation ambiguity. If that also yields no distinct positions, test repeatability of anonymous record-order vectors with a fixed address pattern before using them for classification.
2. If an authorized second account with GPU-node access is available, repeat the active/idle test with sampler and victim under different UIDs. This checks the OS user boundary and does not depend on decoding per-instance coordinates.
3. After record order/coordinates are validated, design a blinded, equal-workload pattern-inference test: victim randomly selects one of two read-address patterns with matched bytes and dispatch counts; the sampler observes the 32-record TCC vector but does not launch kernels. Train the classifier on separate runs, freeze it, and report run-level accuracy plus BER/bit rate on held-out runs and sham controls. If a second UID is unavailable, state the same-UID limitation.
4. Continue the counter-blind private-allocation timing branch. It answers whether leakage persists when an observer cannot use ROCprofiler counters.

Do not repeat the same binary active/idle campaign again unless the profiler-permission setup changes. The important uncertainty has shifted from basic signal existence to whether it crosses a user boundary, what victim information is distinguishable, and whether per-instance TCC patterns add value beyond generic activity detection. The current 2 bit/s nominal rate is low; a separate symbol-duration sweep is needed before making throughput claims.

## Data records

The archive identifies code commit `641223e05c020606e84f4afee0058e39bec63002`. De-identified run aggregates are tracked in [the run-summary CSV](tcc_counter_visibility_confirm_01_run_summary.csv), and fixed-threshold predictions are in [the threshold-validation CSV](tcc_counter_visibility_confirm_01_threshold_validation.csv). The source archive includes raw samples and host/account access metadata.

The first patched sampler recorded raw IDs and query statuses in metadata run 02; it found repeated IDs and zero positions despite successful queries. The newest patch also queries dimension ID 0. ROCprofiler-SDK documents that counter instance IDs encode counter/dimension positions, and its 6.3.x API page says the position-query dimension argument currently allows only 0 ([counter API](https://rocm.docs.amd.com/projects/rocprofiler-sdk/en/docs-6.3.3/_doxygen/html/counters_8h_source.html)); the SDK sample, however, passes an enumerated `dim.id`. This discrepancy motivates the next diagnostic. The current outputs still do not verify physical TCC indices.

