# 20 ms sync test 02: 1 and 16 lane complete

Campaign: `results/tcc_busy_sync_test_20ms_02`
Protocol: coded_hadamard32, 32 calibration slots, 1024 payload slots, 20 ms,
4 target + 4 sham per combination, shared monotonic future start and
end-of-slot lateness gate.
Code: `b3e2da8` (per-dispatch spin fixed), `2a7fb11` (begin drift is diagnostic,
slot-end lateness is the hard gate).

Both combinations completed in one attempt:

```text
lanes01_window20ms: 104.5 s, complete, 4 target + 4 sham, target bijective 4/4
lanes16_window20ms: 212.1 s, complete, 4 target + 4 sham, target bijective 4/4
```

Measured metrics:

| lanes | target bit errors / decisions | strict bit BER | 32-bit symbol accuracy | calibrated bandwidth | goodput | sham bit BER |
|---:|---:|---:|---:|---:|---:|---:|
| 1 | 2 / 4087 | 0.0004893565 (0.048936%) | 0.9995106 | 48.4848 bit/s | 48.4611 bit/s | 0.51408 |
| 16 | 23 / 65328 | 0.0003520696 (0.035207%) | 0.9958364 | 775.7576 bit/s | 775.4845 bit/s | 0.49820 |

Both target runs have `target_bijective_runs=4/4`, full 8 runs timing valid, and
`complete=True`. Sham symbol accuracy is at chance (0 for 16-bit symbols;
roughly 0.5 for one-bit symbols), while target symbol accuracy is near 1.

The calibrated bandwidth already includes the 32 real calibration slots
(`32/(32+1024) = 3.03%`). The goodput values therefore count the calibration
overhead.

This resolves the two sync-test questions:

- the previous `a1c5d11` target-only victim exit was caused by applying the
  1 ms busy spin inside every dispatch wait; `b3e2da8` limits spinning to start
  and slot boundaries;
- the remaining 1-lane rejects were only slot-start wake jitter with about
  21 us end-of-slot lateness; `2a7fb11` treats that as a diagnostic instead of a
  hard failure.

The 16-lane/20 ms point now works with coded calibration: it is not limited to
1/2/8/32 lanes. This is evidence that the clock-synchronization problem is
separate from the 4-lane calibration issue. The 4-lane coded calibration still
needs a separate repair (short one-hot fallback or redesign); it must not be
classified as a synchronization failure.
