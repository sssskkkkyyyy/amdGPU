# Fixed-total-payload-bits protocol (calibration as fixed setup cost)

Decision: hold the **total payload bits per run** constant across lane counts,
and treat the per-allocation calibration as a fixed setup cost outside the
payload bandwidth.

The batch runner now accepts:

```text
--total-payload-bits B
payload_slots = B / lanes
```

So at fixed `B = 16384` payload bits per run:

| lanes | payload slots | per-lane payload bits/run | calibration slots (fixed) | payload bits/run |
|---:|---:|---:|---:|---:|
| 1 | 16384 | 16384 | 32 | 16384 |
| 2 | 8192 | 8192 | 32 | 16384 |
| 4 | 4096 | 4096 | 32/80 | 16384 |
| 8 | 2048 | 2048 | 32 | 16384 |
| 16 | 1024 | 1024 | 32 | 16384 |
| 32 | 512 | 512 | 32 | 16384 |

The `32` calibration slots are reported in `preamble_slots` and
`calibration_overhead_fraction`, and the counted-calibration diagnostic fields
(`amortized_bps`, `target_goodput_bps`) remain in `batch_summary.csv`.  They are
not the primary rates now.  Primary visualizations use:

```text
payload bandwidth = lanes / window_seconds
payload goodput   = payload bandwidth * (1 - strict BER)
```

which exclude the fixed calibration slots by the modeling assumption.  The
counted-calibration values remain available for reviewers who want the finite
run cost.

For the first 32-lane fixed-total-bits test use:

```bash
python3 scripts/run_tcc_busy_preamble_batch.py \
  --preamble-design coded_hadamard32 \
  --total-payload-bits 16384 \
  --lanes 32 --windows-ms 20,10,5 \
  --runs-per-group 4 --max-attempts 2 --device 0 \
  --out results/tcc_busy_coded_32lane_fixedbits16384_01
```

At 32 lanes this is the same payload length as `--payload-slots 512`:
16,384 payload bits/run, 512 payload slots.  The difference from the old
`--payload-slots 512` runs is that the plan now records a constant total bit
budget across lane counts when a full lane sweep is run.

Caveats:

- fixed total bits makes low lane counts require proportionally more slots and
  longer runs (e.g. 1 lane at 16384 slots); this is intended by the equal-bit
  design but is expensive for a full 30-combination batch;
- per-lane sample count is `B/lanes` per run; at `B=16384` and 32 lanes it is
  512 bits/run and 2048 bits/lane over 4 target runs, which is reasonable but
  smaller than the old 1024-slot-per-lane design;
- calibration is still performed (position mapping and threshold); treating it
  as a fixed setup cost is a paper-level assumption, not a claim that the pilot
  is physically free.
