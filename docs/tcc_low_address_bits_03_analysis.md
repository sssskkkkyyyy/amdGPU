# MI210 TCC low address-bit scan 03: results

## Data integrity

- The campaign completed **8/8 independent runs** on fpga05, MI210 device 0, ROCm 6.3.4-76, using code commit `2253198299e2d4049fc6a84ec5b6426ce6a98aaa`.
- Each run completed 1,024 planned profiler dispatches. Both 2 MiB-aligned allocation bases passed the selected-bit isolation check in every run (16/16 allocations).
- The scan used 16 baseline residues spaced 8 KiB apart, two allocations per run, and two randomized read/control repeats per candidate. There are 512 nested paired comparisons per bit (8 runs × 2 allocations × 16 residues × 2 repeats); the independent unit is the complete run, **n=8**.
- `TCC_READ` and `TCC_REQ` read-control vectors are identical in this dataset, so they are not independent corroboration. The primary evidence is the `TCC_READ` vector.

## Results

| Bit | Dominant ordinal changed | Fully disjoint profiles | Ordinal transform across runs | Interpretation |
|---:|---:|---:|---|---|
| 6 | 23/512 (4.5%) | 0/512 | XOR 0 in all runs | Same-line negative control; indistinguishable from repeat noise |
| 7 | 23/512 (4.5%) | 0/512 | XOR 0 in all runs | No clear effect at this resolution |
| 8 | 512/512 (100%) | 460/512 (89.8%) | XOR 11 was modal in 8/8 runs and all 16 run-allocation groups; run modal share 90.6–98.4% | Strong, repeatable relative ordinal remapping |
| 9 | 498/512 (97.3%) | 470/512 (91.8%) | XOR 18 modal in 6/8 runs; XOR 22 in 2/8; modal share about 45–50% | Strong profile change, but no stable single XOR rule |
| 10 | 512/512 (100%) | 475/512 (92.8%) | Run modal XOR split between 1 and 3 | Strong profile change, transformation is not a stable XOR constant |
| 11 | 512/512 (100%) | 454/512 (88.7%) | Run modal XOR split between 2 and 6 | Strong profile change, transformation is not a stable XOR constant |
| 12 | 512/512 (100%) | 475/512 (92.8%) | XOR 4 in 484/512 pairs (94.5%); modal in 8/8 runs and all 16 run-allocation groups | Strongest candidate mapping rule |

For bit 12, the per-run XOR-4 share ranged from **92.2% to 98.4%**. Across the 16 run-allocation groups, XOR 4 remained the modal transform, with a modal share of 87.5–100%. Bit 8 also had one modal transform (XOR 11) in all 16 groups, although its within-group share was lower (84.4% minimum).

The total `TCC_READ` difference between flipped and baseline patterns stayed between −2 and +2, with a median of 0 for every bit. The dominant change is therefore a redistribution among the profiler's 32 serialized values, not a substantial increase in total reads. Median profile L1 distance was 0.7 for bits 6–7, matching the repeated-pattern noise, and 2.0 for bits 8–12, the maximum normalized distance.

## What this establishes

This completes the first low-bit **feasibility scan**. Bit 6 validates as a negative control; bit 7 is also noise-level. Bits 8–12 consistently change the observed profiler ordinal/profile. In particular, bit 8 has a repeatable XOR-11 dominant-ordinal transform, and bit 12 has a repeatable XOR-4 transform. These give concrete low-address-bit hypotheses for the next mapping or contention experiment.

It does **not** recover the physical TCC hash. The labels are profiler ordinals, not validated physical TCC IDs. The conditional map in the generated LOPO files covers only 9 of 32 baseline ordinals and is not bijective; its roughly 94–97% top-ordinal score is not evidence of a full 32-state mapping (the identity baseline is already about 95% for the negative controls). Treat the XOR rules as partial, ordinal-level relations for the tested allocations and residues.

The results do not demonstrate cross-process contention, timing leakage, BER, or a covert channel. The total counter differences remain near zero, and `TCC_REQ` is identical to `TCC_READ` here.

## Recommended follow-up

Use a narrow, preregistered confirmation of bit 12 across a denser set of baseline residues: run only bit 12 with `--residue-step 128 --residue-count 32`. This covers 32 line-aligned addresses in the lower 4 KiB while keeping bit 12 clear before the flip. Keep 8 complete runs and both allocations; report the run-level XOR-4 share and the number of distinct baseline ordinals. If the relation persists across a wider baseline set, freeze those address pairs for a contention test. Do not call the result a physical hash until the ordinal-to-hardware mapping is independently identified.

## Reproducible artifacts

The complete archive contains `address_bit_summary.csv`, `address_bit_run_summary.csv`, `address_bit_pairs.csv`, `address_bit_lopo_validation.csv`, `address_bit_map_structure.csv`, the raw profiler JSON, and each run's `complete.json`. The analysis is also summarized in the generated `address_bit_analysis.txt`.
