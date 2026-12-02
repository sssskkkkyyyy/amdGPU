# Granularity channel 01: blind decoding result

## Integrity and protocol

The archive contains 48/48 completed runs across same-group, cross-group, and sham conditions. The same-group odd repeats (1, 3, 5, 7, 9, 11, 13, 15) trained one threshold; the eight even same-group runs were held out. All peer and probe processes exited successfully. The decoder used probe timing features and the public 0.5-second symbol clock; it did not use test labels, the peer CSV, or the schedule when producing predictions. Labels were loaded only after the predictions were saved.

Bit 0 was sixteen 4 MiB H2D operations and bit 1 was four 16 MiB operations. Each symbol transferred 64 MiB over the same 64 MiB host span. Median peer rates were 26.378 GB/s for bit 0 and 26.399 GB/s for bit 1, a difference of about 0.08%.

## Results

- Training medians: bit 0 = 2334.801 us; bit 1 = 2342.934 us. The fixed threshold was 2338.867 us.
- Same-group held-out test: 8/8 runs decoded all 32 bits correctly (256/256 held-out bits; run accuracy 1.000, BER 0). The median per-run bit-class latency separation was about 8.12 us.
- Cross-group control: 16 runs, mean accuracy 0.498 (run-bootstrap 95% CI [0.482, 0.512]).
- Sham control: 16 runs, mean accuracy 0.504 (run-bootstrap 95% CI [0.500, 0.512]).

This is strong proof that a same-group MI210 timing channel can carry and decode transfer-granularity symbols across independent runs, while the tested cross-group and idle controls do not decode with the same threshold. The run-level bootstrap interval for same-group accuracy is degenerate at 1.0 because all eight held-out runs were perfect; it does not establish a population BER of exactly zero. The independent units remain eight held-out runs, not 256 independent bits.

## Research interpretation and next step

This is a controlled timing-channel demonstration: the sender deliberately selected copy granularity to encode a bit. It does not yet show that a non-cooperating victim's secret changes its transfer pattern. The important next step is to test a plausible victim behavior, such as variable-length or condition-dependent H2D transfers, while keeping the attacker limited to probe timing. Train the detector on separate victim runs, hide the test inputs/labels until predictions are fixed, and retain the cross-group and sham controls. Until then, describe the result as a transfer-granularity timing channel, not a demonstrated secret-recovery attack.
