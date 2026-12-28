# 32-lane, fixed total payload bits B=16384: 5/10/20 ms results

Campaign: `results/tcc_busy_coded_32lane_fixedbits16384_01`.
Protocol: coded_hadamard32, 32 calibration slots, payload_slots = 16384/32
= 512, 4 target + 4 sham per window. Calibration is treated as fixed setup
cost; primary rates below are payload-only.

| window | complete | target decoded/bijective | bit errors/decisions | strict BER | 32-bit symbol accuracy | payload bandwidth | payload goodput | status |
|---:|:---:|---:|---:|---:|---:|---:|---:|---|
| 5 ms | True | 4 / 3 | 1740 / 48896 | 3.55857% | 0.340969 | 6400 bit/s | 6172.25 bit/s | complete but only 3/4 mapping-bijective |
| 10 ms | True | 4 / 4 | 436 / 65152 | 0.66920% | 0.828094 | 3200 bit/s | 3178.59 bit/s | complete, 4/4 bijective |
| 20 ms | True | 4 / 4 | 59 / 65248 | 0.090424% | 0.980873 | 1600 bit/s | 1598.55 bit/s | complete, 4/4 bijective |

Interpretation:

- fixed total payload bits improve completeness: all three windows are complete;
- 20 ms is clean and low-BER; 10 ms is also fully mapping-valid, with about 2x
  payload goodput but 0.669% BER and 82.8% exact 32-bit symbol accuracy;
- 5 ms is complete but one target run is not mapping-bijective. Its strict
  metrics use only three target runs; the 3.56% BER and 34.1% exact-symbol
  accuracy are therefore a warning, not a final reliable-channel result;
- the 5 ms issue is a calibration/mapping problem, not a clock-start problem.

The calibration overhead if counted would be 32/544 = 5.88%; primary rates
exclude it by the fixed setup-cost assumption. The counted diagnostic fields
remain in the batch summary.

Artifacts: `results/coded_32lane_fixedbits16384_plots/` in the workspace.
