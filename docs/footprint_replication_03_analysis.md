# Footprint replication 03: result and next experiment

## Archive checks

The returned `footprint_replication_03.tar.gz` contains 32 completed runs. All 32 have a `complete.json` with 16 populated windows and `run.json` exit codes `[0, 0]`. For each active condition, the peer transferred 64 MiB per measured batch as sixteen 4 MiB `hipMemcpyAsync` calls. The reused condition touched 4 MiB; the spread conditions touched 64 MiB. The peer's median active rates were closely matched: 26.405 GB/s for reuse, 26.365 GB/s for same-group spread, and 26.345 GB/s for cross-group spread.

## Result

- `same_fp4_reuse`: median run delta +0.127 us, bootstrap CI crosses zero, 4/8 positive runs, median window AUC 0.516. This is indistinguishable from a weak or absent positive signal in this campaign.
- `same_fp64_spread`: median run delta -0.106 us, with all eight raw deltas negative. The high-latency-is-active AUC is 0.148, equivalent to 0.852 when lower latency predicts active. The shift is opposite to the earlier positive signal and only about -0.0045% of probe latency.
- `cross_fp64_spread`: median -0.162 us, high-latency AUC 0.008 (lower-latency AUC 0.992). This also raises a possible reverse-direction signal, but it is not specific to the same-group topology.
- `sham`: median +0.213 us and median AUC 0.512. Its CI crosses zero, as expected for randomized pseudo-labels; the positive median also shows that sub-microsecond run differences occur without peer copies.

As an exploratory diagnostic, fitting a within-run linear slot-index term changed the same-group spread median from -0.106 us to -0.058 us and left only 3/8 adjusted run coefficients negative. The median AUC after subtracting a linear slot trend moved from 0.148 to 0.305 for same-group spread and from 0.008 to 0.289 for cross-group spread. These diagnostics weaken the raw result but do not settle it; they are not the preregistered primary analysis. Treat lower-latency classification as a candidate reverse-direction signal that needs confirmation, not as a demonstrated channel.

## Interpretation

The campaign rules out a simple claim that touching 64 MiB of host addresses is sufficient to reproduce the earlier positive effect: with 16 matched 4 MiB copies, changing reuse to spread did not produce a positive latency shift. It does not yet tell us why the earlier 64 MiB single-copy condition produced a much larger positive result. That condition also had a larger individual DMA operation and about 28.64 GB/s measured peer rate, versus about 26.36 GB/s for the current 16-copy batches. Copy granularity and transfer rate were therefore still confounded across campaigns.

The next campaign, `copy_granularity_01`, places the old 64 MiB single-copy pattern and the two matched 16×4 MiB patterns in the same randomized blocks. It also adds a single-copy condition paced to a 26.4 GB/s average rate, plus cross-group single-copy and sham controls. That will distinguish a reproducible single-copy effect from a simple average-rate effect. Pacing matches average rate, not instantaneous DMA rate during each copy, so those mechanisms may still need a later experiment.

This remains a synthetic H2D mechanism study. A timing shift by itself is not evidence of an exploitable victim-data side channel.
