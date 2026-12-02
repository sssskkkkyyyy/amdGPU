# Copy granularity 01: result and next experiment

## Integrity and design

The returned archive contains 48/48 completed runs across six conditions, with 8 runs per condition. Every run has 16 populated windows and both processes exited successfully. Active peer batches transferred 64 MiB total. The main contrast is a single 64 MiB asynchronous copy versus sixteen 4 MiB asynchronous copies; the 16-copy cases either reuse a 4 MiB host span or spread over 64 MiB. All runs use the same GPU0 H2D probe. Peer GPU1 is in the same PCIe group; peer GPU2 is the cross-group control.

## Main results

| Condition | Median active-minus-idle | Run bootstrap 95% CI | Positive runs | Median high-latency AUC | Median peer rate |
|---|---:|---:|---:|---:|---:|
| Same-group, one 64 MiB copy, native rate | +11.450 us | [11.337, 11.622] us | 8/8 | 1.000 | 28.659 GB/s |
| Same-group, one 64 MiB copy, paced | +10.181 us | [10.090, 11.036] us | 8/8 | 1.000 | 25.845 GB/s |
| Same-group, sixteen 4 MiB copies, 4 MiB reused | -0.055 us | [-0.137, 0.362] us | 3/8 | 0.289 | 26.372 GB/s |
| Same-group, sixteen 4 MiB copies, 64 MiB spread | -0.042 us | [-0.356, 0.675] us | 3/8 | 0.383 | 26.348 GB/s |
| Cross-group, one 64 MiB copy, native rate | -0.083 us | [-0.125, 0.137] us | 2/8 | 0.324 | 28.749 GB/s |
| Sham | +0.036 us | [-0.020, 0.096] us | 5/8 | 0.492 | — |

The same-group paced single-copy rate was about 1.9% below the sixteen-copy rate, yet its timing effect remained large. Pairing repeats by randomized block, the median difference between paced single-copy and sixteen-copy spread was +10.293 us (8/8 blocks positive; run-bootstrap 95% CI [9.976, 10.724] us). Native single-copy exceeded paced single-copy by a smaller +1.299 us median paired contrast (8/8 positive; 95% CI [0.406, 1.399] us). This suggests peer rate may modulate the effect, but average rate alone cannot explain it.

The cross-group single-copy control ran at a peer rate slightly above the same-group native condition and showed no corresponding probe increase. Sham also remained near zero. The current evidence therefore points to an interaction between a large, contiguous DMA operation and the shared same-group path, rather than host-buffer footprint or total average throughput alone.

## Limits

The paced case inserts a delay between 64 MiB batches; it does not reduce the instantaneous rate during a DMA copy. Its observed average was 25.845 GB/s against the 26.4 GB/s target, about 1.9% below the 16×4 MiB control. The native and paced one-copy results still show that rate alone is not a sufficient explanation, but more precise rate control would sharpen that claim.

Window AUC is descriptive within each run, not a trained attacker evaluated on held-out runs. These results establish a reproducible synthetic timing effect, not yet leakage of victim secrets or a practical attack.

## Recommended next experiment

Map the DMA operation-size threshold while holding total transfer and host footprint at 64 MiB: use per-copy sizes 4, 8, 16, 32, and 64 MiB on GPU1, with all operations covering the same 64 MiB span and randomized run blocks. Include sham and cross-group 64 MiB controls. Record both native and paced throughput; for paced runs report the actual achieved rate rather than assuming the requested target. This will show whether the signal appears gradually with operation size or only for a single 64 MiB operation. If the threshold is confirmed, the next stage should test whether a held-out attacker can classify victim transfer activity across independent runs and realistic transfer sizes.
