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

The final validation summary gives the actual held-out metrics:

- target strict bit errors = 1018 / 130304 = 0.0078125 (0.78125% BER);
- target exact 32-bit symbol accuracy = 4072 decisions, 837 errors,
  0.7944499;
- calibration bandwidth = 3103.0303 bit/s;
- primary goodput = 3103.0303 x (1 - 0.0078125) = 3078.7879 bit/s;
- calibration overhead = 0.030303 (3.03%);
- sham bit BER = 0.50115; sham exact 32-bit symbol accuracy = 0.

There are 4072 target symbol decisions out of a possible 4096 (24 missing
payload symbols; the same 99.414% coverage appears in the bit denominator).

Compared with the old one-hot 32-lane/10 ms point (strict BER 0.006127, exact
symbol accuracy 0.811765, goodput 343.826 bit/s), coded calibration gives about
8.95x goodput.  The coded BER is slightly higher and exact symbol accuracy
slightly lower in this four-run validation; that is not yet a controlled
equal-run comparison and needs the full coded batch or an 8+8 confirmation for
32 lanes/10 ms.  The coded calibration mapping itself was confident in 4/4
target runs and 0/4 sham runs.
