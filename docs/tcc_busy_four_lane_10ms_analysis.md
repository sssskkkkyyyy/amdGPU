# TCC_BUSY 10 ms four-lane calibration result

Date: 2026-12-23. Code commit: `1d4e2e0`. This records the first four-lane campaign before the 32-lane one-hot extension.

## Protocol

- Same-UID, same-GPU two-process setting; victim separate HIP process; receiver `tcc_device_counter_probe --counters TCC_BUSY --fast-instances`.
- Four addresses at offsets 0/256/512/768 bytes in an 8 KiB-aligned window. The atomic victim uses 131072 atomic operations per active lane per dispatch and 40 dispatches per 10 ms slot.
- Per run: 256 public four-bit preamble slots, balanced over the 16 symbols, followed by 64 payload slots. Preamble labels are public and generated from the run seed; payload labels are generated with `random.SystemRandom()` and are not passed to the sampler or decoder.
- The decoder selects one `VECTOR_SLOT` per lane from the preamble using only slots where the other three lanes are idle, fits the threshold from the prefix-only preamble, and applies the selected position and threshold to payload slots. Payload labels are used only for scoring.
- Campaign: seed `20261225`, 8 target + 8 sham runs, 10 ms slots, 1 ms requested sampling period, timing tolerance 5000 us. The timing, sampler coverage and decoded reports are `run_quality.csv`, `preamble_payload_analysis.txt`, and `preamble_split_analysis.txt`.

## Result

- Target: 8/8 runs; all four lanes have payload BER 0.0; the median exact four-bit symbol accuracy is 1.0 (chance 0.0625). Each run has 63 valid payload symbols (one of the 64 payload/feature windows is missing); this is 8 x 63 x 4 = 2016 bit decisions, all correct.
- Sham: 8 runs; median payload BER per lane about 0.528 / 0.504 / 0.484 / 0.516; median exact four-bit accuracy 0.0476 (chance 0.0625).
- Selected target positions vary by allocation and are consistently recovered again by the preamble: for example 24/23/14/5, 11/2/29/20, and 5/14/23/24. They are returned vector slots, not physical TCC IDs. All four selected positions are distinct in every target run.
- All 16 runs are timing-valid, have zero partial vectors and zero negative counter resets. `valid_slots` is 318-320 of 320 slots; this explains why payload symbol counts are 63 rather than 64. The runner still reports no failed run.
- `preamble_split_analysis.txt`: the discovery half uses preamble slots 0-127 and confirms on 128-255; target payload remains BER 0 for all eight runs where all four lanes were discovered. In `target_r01`, the discovery prefix did not yield a lane2 candidate, so the split diagnostic reports lane2 `n=7` and blank exact symbols for that run. The full-preamble decoder does select 2/11/20/29 for that run and decodes all four lanes with BER 0. This is a discovery-prefix coverage limitation, not a payload error.

Nominal payload rate is 4 bit / 10 ms = 400 bit/s. With 256 preamble + 64 payload slots (3.2 s per run), amortized rate is 80 bit/s. The large preamble is the cost of covering all 16 four-bit symbols to select a position per lane in this implementation.

## Claim boundary

This is the first four-lane positive campaign; it has one seed and one environment, unlike the two independent two-lane campaigns. The result supports synchronized, public-preamble, same-UID four-lane calibration at 10 ms. It does not establish physical TCC identity, cross-UID access, application-secret recovery, or robustness to unsynchronized/real workloads. The sampler permission warning is present for all runs as in the other device-counting experiments.

## Reproduction

```bash
python3 scripts/run_tcc_busy_preamble_multi_lane.py --lanes 4 --device 0 \
  --runs-per-group 8 --preamble-slots 256 --payload-slots 64 \
  --slot-ms 10 --period-us 1000 --ops-per-lane-dispatch 131072 \
  --dispatches-per-slot 40 --max-slot-jitter-us 5000 \
  --seed 20261225 --out results/tcc_busy_preamble_4lane_10ms_01
```

The archive is `tcc_busy_preamble_4lane_10ms_01.tar.gz` in the server repository's `results/` directory. The two-lane campaigns and their independent confirmation are recorded separately in `tcc_busy_two_lane_10ms_analysis.md`.
