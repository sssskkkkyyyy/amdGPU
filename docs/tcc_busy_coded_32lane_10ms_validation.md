# Coded 32-lane, 10 ms calibration validation

Command campaign: `results/tcc_busy_coded_32lane_10ms_01` on the server.
Protocol: `coded_hadamard32`, 32 simultaneous calibration slots, 1024 held-out
payload slots, 32 lanes, 10 ms window, 4 target + 4 sham runs.

Observed analysis lines:

```text
- target: runs=4, mapping_confident=4/4, minimum mapping margin=140902;
  median per-lane payload BER range=0.000000..0.034446;
  median exact 32-bit accuracy=0.800891 (chance=2.33e-10);
  distinct positions=32/32.
- sham: runs=4, mapping_confident=0/4, minimum mapping margin=-323688;
  median per-lane payload BER range=0.476934..0.516651;
  median exact 32-bit accuracy=0.000000 (chance=2.33e-10);
  distinct positions=32/32.
```

This is the first GPU validation of the simultaneous 32-slot coded calibration.
All four target runs recover a confident 32-lane mapping; no sham run recovers a
confident mapping, and sham payload BER remains around chance.  This shows the
coded mapping works without the 528-slot per-lane one-hot preamble.

The coded protocol pays 32 real calibration slots and sends 1024 payload slots:

- calibration overhead = 32 / 1056 = 3.03%;
- raw payload bandwidth = 3200 bit/s;
- calibration-amortized bandwidth = 3103.0 bit/s;
- actual goodput = 3103.0 x (1 - strict aggregate bit BER), which requires the
  per-lane error counts from the decoded summary or CSV, not the median exact
  symbol accuracy.

The observed median exact 32-bit accuracy is 0.800891, slightly below the old
one-hot 32-lane/10 ms value of 0.811765, though the comparison is across only four
runs and does not yet establish equivalence.  Per-lane payload BER ranges from
0 to 3.44% in this validation.  Do not treat the 3.08 kbit/s estimate based on
the old one-hot BER as measured coded goodput until the actual strict bit BER is
computed.  Next, run the full coded batch (or at least 8 target + 8 sham runs for
32 lanes/10 ms) and preserve the 4+4 validation as the first coded-calibration
check.
