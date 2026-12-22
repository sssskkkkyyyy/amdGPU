# TCC_BUSY 10 ms two-lane confirmation

Date: 2026-12-23. This note records the confirmed two-lane result before extending the preamble code to four lanes.

## Protocol actually run

- Same-UID, same-GPU, two-process feasibility: the victim is a separate HIP process and the receiver is a separate `tcc_device_counter_probe` process using `--counters TCC_BUSY --fast-instances`.
- One HIP allocation per run with two addresses at offsets 0 and 256 bytes. The two addresses are active according to the symbol bits; `read_t`/`read_s` are not used in this experiment, the victim uses `atomic_masked` with a fixed number of atomics per active address per dispatch.
- `slot_ms=10`, `period_us=1000`, `ops_per_lane_dispatch=131072`, `dispatches_per_slot=40`. The 40 dispatches are the 100 ms / 400-dispatch dose scaled to 10 ms, preserving the atomic rate per second; no result is inferred from a different dose.
- Per run: 64 public four-symbol (`00`, `01`, `10`, `11`) preamble slots followed by 64 payload slots. The preamble is generated with `random.Random(seed)` from the public run seed; payload symbols use `random.SystemRandom()` and are never sent to the sampler or decoder.
- The decoder selects one returned `VECTOR_SLOT` per lane from the preamble with the other lane idle, fits a threshold only from the public preamble, and applies that position and threshold to the payload. Payload labels are used only for scoring.
- Campaign 01: seed `20261223`, 8 target + 8 sham complete runs. Campaign 02: seed `20261224`, 16 target + 16 sham complete runs. Both use the same repository commit `ef1711b` and the same ROCm 10.2 environment.
- Timing tolerance was 5000 us for absolute slot-start drift and slot-end lateness. The first campaign's `run_quality.csv` is timing-valid for all 16 runs, with no partial vectors and no negative counter resets. The second campaign's decoder report covers all 16 target and 16 sham runs; keep its `run_quality.csv` with the archive.

## Results

### Confirm 01 (8 target / 8 sham)

- Target: all 8 runs decode both lanes with payload BER 0.0 and exact two-bit accuracy 1.0. Each run has 64 payload symbols; 8 x 64 x 2 = 1024 bit decisions, zero errors.
- Sham: median payload BER lane0 0.5078125, lane1 0.46875; median exact two-bit accuracy 0.2734375 (chance 0.25).
- Selected positions: target lane0 `{5: 2, 24: 2, 28: 4}`, lane1 `{14: 2, 19: 4, 23: 2}`; sham positions are spread across the 32 returned positions.

### Confirm 02 (16 target / 16 sham)

- Target: all 16 runs decode both lanes with payload BER 0.0 and exact two-bit accuracy 1.0. Each run has 64 payload symbols; 16 x 64 x 2 = 2048 bit decisions, zero errors.
- Sham: median payload BER lane0 0.46875, lane1 0.5; median exact two-bit accuracy 0.28125 (chance 0.25).
- Selected target positions: lane0 `{5: 6, 24: 6, 28: 4}`, lane1 `{14: 6, 19: 4, 23: 6}`.

### Held-out split calibration (both campaigns)

`preamble_split_analysis.txt` uses only preamble slots 0-31 to select the position and threshold, reserves preamble slots 32-63 as confirmation, and keeps the payload held out. Target payload remains BER 0.0 for both lanes in all runs, with exact two-bit accuracy 1.0. `target_r11` in campaign 02 has one confirmation-preamble symbol error on lane0 (confirm BER 0.03125) but its payload remains 0.0; this illustrates that the confirm set is not the scored payload.

### Combined evidence

Across the two independent campaigns there are 24 target runs, 24 x 64 = 1536 two-bit payload symbols, or 3072 bit decisions, with zero observed errors. The 24 sham runs remain near chance. Nominal payload rate is 2 bit / 10 ms = 200 bit/s; with 64 preamble slots per run the amortized rate is about 100 bit/s.

## Interpretation and limits

- This confirms two parallel, separately decoded lanes under the synchronized, public-preamble protocol above. It is stronger than the aggregate activity-count result because each lane is decoded from its own selected returned position and both lanes are active in the payload.
- The selected positions are not a fixed address-to-TCC map. The successful target runs fall into three observed position pairs: 28/19, 24/23 and 5/14, selected again in each run from the preamble. The earlier fixed 26/17 two-lane test failed at 100 ms because positions cannot be reused blindly across allocations.
- Returned positions are `VECTOR_SLOT` values, not verified physical TCC identities. The public preamble, same-UID boundary, synchronized slots, synthetic workload, and measured atomic dose bound the claim. This is not a cross-UID attack or real-secret recovery.
- The profiler permission/lock warning is present in these runs as in the other device-counting experiments. The result is subject to the same caveat; the counter features and sham control are reported rather than treating the warning as a run failure.
- These are two independent seeds in the same environment. For a final publication claim, retain the full archives and the run-quality tables; an independent implementation or further seed is still useful.

## Reproduction

```bash
python3 scripts/run_tcc_busy_preamble_two_lane.py --device 0 \
  --runs-per-group 8 --preamble-slots 64 --payload-slots 64 \
  --slot-ms 10 --period-us 1000 --ops-per-lane-dispatch 131072 \
  --dispatches-per-slot 40 --max-slot-jitter-us 5000 \
  --seed 20261223 --out results/tcc_busy_preamble_two_lane_10ms_01

python3 scripts/run_tcc_busy_preamble_two_lane.py --device 0 \
  --runs-per-group 16 --preamble-slots 64 --payload-slots 64 \
  --slot-ms 10 --period-us 1000 --ops-per-lane-dispatch 131072 \
  --dispatches-per-slot 40 --max-slot-jitter-us 5000 \
  --seed 20261224 --out results/tcc_busy_preamble_two_lane_10ms_02
```

The archives are `tcc_busy_preamble_two_lane_10ms_01.tar.gz` and `tcc_busy_preamble_two_lane_10ms_02.tar.gz` in the repository's `results/` directory. The four-lane extension keeps the two-lane files intact and adds the generic `run_tcc_busy_preamble_multi_lane.py` path.
