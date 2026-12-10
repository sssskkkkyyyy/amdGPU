# TCC device-counter cross-process visibility pilot 02

## Result in one sentence

On `fpga05` MI210 GPU 0, a separate non-root sampler with `CapEff=0` read device-level TCC counter samples while a same-account victim process accessed its own GPU allocation; `TCC_BUSY` increments separated the victim's active and idle slots in all three read runs. This is positive feasibility evidence for a counter-assisted observer **when the account already has GPU device access**. It is not yet a general unprivileged-user claim or a demonstrated attack.

This was the initial 3+3-run pilot. The larger `tcc_counter_visibility_confirm_01` campaign later added 8 read + 8 sham runs and an independent pilot-trained threshold check; use [the confirmation analysis](tcc_counter_visibility_confirm_01_analysis.md) for the current combined conclusion.

## Experiment and permissions

- The archive reports 6/6 complete runs: 3 `read` and 3 `sham`. Each run used 32 randomized 500 ms slots, balanced between 16 active and 16 idle labels. The victim used a separate process and its own 64 MiB allocation; active slots repeatedly launched a read kernel. Sham used the same kind of randomized labels but launched no kernels.
- The sampler launched no GPU kernel. ROCprofiler-SDK device counting sampled `TCC_BUSY`, `TCC_READ`, and `TCC_REQ` every 100 ms. Each run contains 170 samples per counter and 32 counter records per sample. The analysis sums those records, takes the median feature in the middle 70% of each slot, and computes within-run active-vs-idle AUC. The independent unit is the whole run; slots and samples are nested observations. Follow-up inspection of confirmation 01 found that its serialized `DIMENSION_INSTANCE` coordinate is zero for every record; the earlier pilot used the same collector and did not save raw record IDs or check dimension-query status. The aggregate analysis remains valid, but do not interpret those rows as validated physical TCC indices.
- The sampler ran as EUID 46190, not root, with `CapEff=0000000000000000`. It belonged to the `video` group, and `/dev/kfd` plus the render nodes were readable and writable. Therefore this demonstrates the current account's GPU-device-access permission boundary, not access by an arbitrary account that cannot open GPU device nodes.
- Every monitor log warns that the device could not be locked for profiling without `SYS_PERFMON`, and that PMCs may be inaccurate. Sampling completed, but the warning makes independent confirmation necessary before treating the measured values as reliable counter telemetry.

## Results

The analyzer treats raw values and positive differences between consecutive samples as separate features. The aggregate raw values are nondecreasing over the 170 samples in every run, so positive differences represent the increments between samples. This interval feature is useful here; raw cumulative values do not consistently increase during active slots because the randomized labels are interleaved over time.

| Counter / feature | Read AUC by run | Read median | Sham AUC by run | Sham median |
|---|---:|---:|---:|---:|
| `TCC_BUSY` positive delta | 1.000, 1.000, 1.000 | **1.000** | 0.711, 0.559, 0.412 | 0.559 |
| `TCC_READ` positive delta | 0.875, 0.875, 0.875 | **0.875** | 0.500, 0.500, 0.500 | 0.500 |
| `TCC_REQ` positive delta | 0.875, 0.875, 0.875 | **0.875** | 0.500, 0.500, 0.500 | 0.500 |

For `TCC_BUSY`, the median per-slot positive delta across read runs was 4,854,310,000 in active slots and 182,500 in idle slots. Sham medians were 181,806 and 181,771, respectively. AMD defines `TCC_BUSY` as L2 busy cycles and `TCC_READ`/`TCC_REQ` as read requests / all requests at the tag block; the values here are sums across 32 returned counter records. The three read runs each had 2,316–2,377 victim kernel dispatches in a 500 ms active slot.

`TCC_READ` and `TCC_REQ` produced identical values and AUCs in these runs. Their active-slot median increment was only 4 per 100 ms sample, versus 0 in idle slots, despite roughly 2,300 read-kernel dispatches per active slot. They are not independent confirmations, and the small values are anomalous for this workload. The strong result is specifically the `TCC_BUSY` time-series signal and should be checked against the profiler warning with a known-workload calibration.

## Interpretation

1. **The proposed counter-listener path is feasible enough to pursue.** A sampler process received device-level counter samples while a different process ran GPU work. The high `TCC_BUSY` active/idle separation was present in all three read runs and was not reproduced by the sham median.
2. **The result is conditional on GPU access.** The account had no effective Linux capabilities, but it had `video`-group membership and read/write access to `/dev/kfd` and the render nodes. The evidence supports “a non-root account with GPU device access can read a victim-correlated device-level signal in this setup.” It does not support “any unprivileged local account can do so.”
3. **The counter is device-wide, not process-attributed.** ROCprofiler describes device counting as collecting device-level counters over a time range. Another workload on the same GPU can contribute to the measurement, so this test does not identify which process caused arbitrary activity.
4. **This is not yet data recovery or a covert channel.** The experiment used a known randomized active/idle schedule and one large read workload. It did not infer secret content, recover addresses, measure bit rate/BER, or test different UIDs.
5. **Treat this as a feasibility pilot, not a final security claim.** There are only three independent runs per condition, one sham run has AUC 0.711, and all runs have the `SYS_PERFMON` lock warning. No p-value based on the nested slot pairs should replace the small number of independent runs.

## Updated next step

The proposed 8+8 repeat has completed. Do not repeat the same active/idle setup again unless profiler permissions change. Metadata run 02 then showed that query status succeeds for descriptor ID 7 but returns zero for every record, while all 32 rows for a counter share one raw record ID. See [the metadata analysis](tcc_counter_visibility_metadata_run_02_analysis.md). The latest sampler probes dimension ID 0 as well; until that check and a fixed-pattern ordering check pass, treat the 32 records as anonymous positions and use only aggregate device-wide conclusions. Then distinguish two matched-volume victim access patterns and evaluate a fixed classifier on held-out runs. Continue the counter-blind private-allocation timing experiment as a separate branch.

## Archive and sources

The source archive identifies code commit `f96723d57f0236508edc8597e41363e0d2925a92` and contains raw per-instance samples, schedules, victim dispatch logs, permission metadata, and monitor logs.

The de-identified run-level aggregate table is tracked as [CSV](tcc_counter_visibility_02_run_summary.csv). It records the per-run AUC and active/idle slot feature medians without host or account metadata.

- AMD ROCm, [MI200 performance counters](https://rocm.docs.amd.com/en/docs-6.0.0/conceptual/gpu-arch/mi200-performance-counters.html).
- AMD ROCm, [ROCprofiler-SDK counter collection services](https://rocm.docs.amd.com/projects/rocprofiler-sdk/en/docs-6.3.2/api-reference/counter_collection_services.html).
