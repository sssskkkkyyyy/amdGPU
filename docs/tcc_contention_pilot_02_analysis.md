# MI210 predicted TCC group contention pilot 02: results

## Data integrity and calibration

- The campaign completed **6/6 independent runs** and all 24 timing trials. The server compiled the HIP program successfully on fpga05 with ROCm 6.3.4.
- Each run's 32 baseline residues resolved to 32 distinct dominant profiler ordinals. All 18 target-set checks passed: probe target 0, same-group victim target 0, and different-group victim target 1.
- The target-set `TCC_READ` dominant share ranged from **99.56% to 99.58%**. Baseline dominant shares ranged from 56.9% to 64.4%.
- Each active slot launched 288–304 victim kernels; idle slots launched none. Same and different read conditions therefore used essentially the same number of victim kernels.
- The probe and victim were separate processes but accessed one explicitly shared HIP IPC allocation. Device-pointer values differed among process mappings; all recorded views were 2 MiB aligned.

## Timing result

The unit of analysis is a complete run. For each condition, the statistic is the within-trial median probe latency during victim-active slots minus the median during idle slots. Samples and slots are nested inside each run.

| Victim condition | Median active-minus-idle probe latency |
|---|---:|
| Same predicted ordinal read | **33,264.846 µs** |
| Different predicted ordinal read | **7,305.918 µs** |
| Compute-only | 79.399 µs |
| Sham / no victim kernels | −0.120 µs |

The paired same-minus-different contrast was positive in **6/6 runs**. Its median was **25,956.525 µs**, with run-level values from 25,703.056 to 26,792.249 µs. A descriptive percentile bootstrap interval for the median, resampling the six whole runs, was [25,742.259, 26,597.768] µs. The same-group median effect was about 4.6 times the different-group effect.

The same-group trials yielded only 100–101 active probe samples per run, versus about 1,560 idle samples, because probe kernels took roughly 34 ms under load. Different-group trials yielded 376–385 active samples. This latency-dependent sampling density is not a reason to count samples as independent evidence; the run-level contrasts remain the relevant pilot observations.

## What this supports

This is a strong positive **mechanism-feasibility** result for MI210: address sets selected using the frozen bit-16–20 ordinal transforms produced highly concentrated counter profiles, and a second process reading the predicted same-ordinal set slowed the probe much more than reading the different-ordinal set. The compute-only and sham controls were small. The different-ordinal read still caused a measurable slowdown, so the result is differential contention rather than complete isolation between groups.

The probe metric is HIP event time around a kernel launch; under concurrent processes, that interval can include GPU dispatch and queueing effects as well as the probe's load execution. The matched read conditions launched essentially the same number of victim kernels, and the compute/sham controls were small, which supports an address-group-dependent explanation. Still, this experiment does not isolate the delay to L2 service time alone.

This does **not** yet demonstrate a private-memory covert channel. The processes shared an IPC allocation, labels were chosen with privileged TCC counters, and no bits, BER, or communication rate were measured. Counter ordinals are profiler instance positions, not confirmed physical TCC identifiers.

## Address-map stability finding

All runs used freshly allocated backing regions. The residue-to-dominant-ordinal mapping in runs 02–06 was identical, while run 01 was related to that mapping by the frozen bit-19 transform. Thus, the 32-state mapping can reproduce a clean ordinal partition within a run, but the baseline ordinal labels can shift with allocation placement. This is a material constraint for a private-allocation attack: do not assume that one run's residue-to-ordinal labels apply to every new allocation.

The relationship is an ordinal-level observation; the present data do not identify whether the shift comes from allocation placement, address translation, or profiler instance ordering. The saved `pointer_views.json` shows the process-local pointer mappings for each run.

## Recommended next experiment

Run a role-reversal check on a fresh shared allocation: use predicted ordinal 1 as the probe group, compare victim reads to ordinal 1 versus ordinal 0, and retain compute/sham controls. If the large excess slowdown follows the **same-group relationship** in both directions, this rules out the simpler explanation that ordinal 0's particular address set is merely more disruptive.

After that confirmation, move to independently allocated private probe/victim buffers. The allocation-dependent baseline relabeling above means that this step needs a targeting strategy that does not rely on counter access during the attack; the current pilot alone does not supply one.
