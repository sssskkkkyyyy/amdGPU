# TCC blind access-pattern inference: protocol 01

## Research question

Can a separate observer process infer which of two equal-workload memory-access patterns a victim process selected, using only device-wide `TCC_BUSY` samples?

This experiment advances from active-versus-idle detection to pattern inference. It does not claim recovery of an application secret. Each synthetic bit is a victim-local selector for one of two access orders over the same allocation.

## Hypotheses

- **H1 (target):** a threshold trained only on complete 64 MiB `target_train` runs predicts bit labels in independent 64 MiB `target_test` runs above chance.
- **H0 control (1 MiB):** the 1 MiB kernel intentionally uses the same access path for both bit labels, so within-run AUC should remain near 0.5.
- **Sham control:** labels are balanced and randomized, but the victim launches no kernels; prediction should remain near chance.

The target result is considered promising if the frozen threshold reaches median run-level balanced accuracy of at least 0.90, at least 7 of 8 held-out runs reach 0.80, and both negative controls remain near chance. A complete run is the independent unit; slots within a run are repeated observations.

## Roles and workload

- **Observer:** separate process, same GPU, samples only `TCC_BUSY` through the ROCprofiler device-counting service. It receives no schedule path and launches no GPU kernels.
- **Victim:** separate HIP process and independent device allocation. At each randomly ordered, one-second slot it chooses an access pattern using the slot's local bit label. It launches exactly 3,000 HIP kernels in every labeled slot and waits for the remainder of the slot.
- **bit0 / `read_t`:** four immediate rereads of each address before advancing through the working set.
- **bit1 / `read_s`:** four scans over the same working set before reusing addresses.
- Both patterns use the same allocation size, load count, kernel entry point, and fixed dispatch count. Kernel execution time may differ as a consequence of the access pattern; it is recorded as context, not used by the classifier.
- **Controls:** 1 MiB labeled runs use the kernel's common path for both labels; sham runs retain random balanced labels but launch no victim kernels.

The observer is blind to labels at the program-input level. The experiment harness retains `schedule.csv` as ground truth for offline scoring. The aligned start time and fixed slot boundaries are provided by the harness, so this is a controlled feasibility test, not an unsynchronized end-to-end attack.

## Campaign layout

| Group | Working set | Independent runs | Use |
|---|---:|---:|---|
| `target_train` | 64 MiB | 8 | Fit direction and one midpoint threshold using per-run, per-label medians |
| `target_test` | 64 MiB | 8 | Held-out evaluation; no threshold fitting |
| `negative_1m` | 1 MiB | 8 | Check that labels alone or run chronology do not create separation |
| `sham` | 64 MiB allocation, no launches | 8 | Random pseudo-label control |

Each run has 32 balanced, randomized slots (16 of each label) of 1,000 ms. Sampling is requested at 1,000 µs. The scheduled GPU workload is about 17 minutes total, plus process setup and analysis. Run order is randomized across groups.

The feature is the total positive `TCC_BUSY` counter increment per observed second in the central 70% of each slot. The analysis estimates the bit0 and bit1 centers from each complete training run, takes the median across training runs, chooses the direction and midpoint threshold, and freezes both before scoring test runs. Test BER and accuracy are reported per complete run; windows are not treated as independent samples. Run-bootstrap confidence intervals resample complete runs.

## Run on fpga05

From the repository root, after receiving the committed code:

```bash
python3 scripts/run_tcc_blind_pattern.py \
  --build-only --device 0 \
  --out results/tcc_blind_pattern_buildcheck
```

If the build succeeds, start the full campaign:

```bash
nohup python3 -u scripts/run_tcc_blind_pattern.py \
  --device 0 \
  --runs-per-group 8 \
  --slots 32 \
  --slot-ms 1000 \
  --period-us 1000 \
  --dispatches-per-slot 3000 \
  --seed 20261215 \
  --out results/tcc_blind_pattern_01 \
  > results/tcc_blind_pattern_01.console.log 2>&1 < /dev/null &
echo $! > results/tcc_blind_pattern_01.pid
```

## Progress and completion checks

```bash
tail -n 30 results/tcc_blind_pattern_01.console.log
find results/tcc_blind_pattern_01 -mindepth 2 -maxdepth 2 -name complete.json -type f | wc -l
pgrep -af 'run_tcc_blind_pattern.py|tcc_device_counter_probe|tcc_counter_victim'
test -f results/tcc_blind_pattern_01/complete.json && echo EXPERIMENT_COMPLETE
test -f results/tcc_blind_pattern_01.tar.gz && echo ARCHIVE_READY
```

There should be 32 run-level `complete.json` files. The root `complete.json` is the final campaign marker; the archive should contain analysis outputs.

## Files to return

Send `results/tcc_blind_pattern_01.tar.gz`. If the campaign fails, also paste the last 50 lines of `results/tcc_blind_pattern_01.console.log` and the failing run's `monitor.log`, `victim.log`, and `failed.json`.

## Interpretation limits

- A positive result establishes same-account, cross-process inference of these two synthetic patterns under the tested MI210 setup. It is a step beyond activity detection, but not real application secret recovery.
- The prior campaign's `SYS_PERFMON`/exclusive profiling warning remains a measurement-quality limitation and must be preserved in the report.
- No cross-UID security boundary is tested.
- TCC vector positions remain anonymous; no physical channel identity is claimed.
- If the 1 MiB or sham control separates, treat the run as invalid until label, timing, or analysis leakage is resolved.
- A later experiment should remove the harness-provided slot alignment and use a victim workload with a realistic input-dependent behavior.
