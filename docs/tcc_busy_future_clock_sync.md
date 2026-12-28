# TCC_BUSY slot synchronization: shared monotonic future-start protocol

This implements the synchronization choice from the literature survey:
**shared `CLOCK_MONOTONIC` + an agreed future start time**. It is separate from
the per-allocation position/threshold calibration.

## Protocol

1. The runner waits until the victim and monitor are ready.
2. From one instant it computes:

   ```text
   wall_start    = time.time()      + lead
   steady_start  = time.monotonic() + lead
   ```

   with `lead = 3.0 s`.
3. `start_at.txt` now contains both numbers:
   `wall_epoch steady_epoch`.
4. The victim and monitor read both and wait on `std::chrono::steady_clock`
   for `steady_start`.
5. The victim's per-slot begins, dispatch times, and slot ends are also
   scheduled on `steady_clock`. The final 1 ms of the start and slot-boundary
   waits is a short `yield`-spin instead of a long `sleep_until`, reducing
   wake-up overshoot. Per-dispatch waits use ordinary `sleep_until`; spinning
   inside every 0.25 ms dispatch interval would burn the CPU for the whole
   slot and was fixed after the first sync test showed target-only failures.
6. The monitor's sampling end time is also on `steady_clock`.
7. Wall-clock (`system_clock`) timestamps remain in `samples.csv` and
   `victim.csv` so existing analysis and `start_epoch` metadata still work.
8. Old single-number start files are still accepted: the processes derive a
   steady deadline from the wall deadline. New runners write both values.

The future start is shared between the sender and receiver; it is not a
per-symbol preamble. The sync assumption is a common monotonic clock and a
pre-agreed start, as in same-host microarchitectural covert-channel papers.

## What this does not fix

This is not a calibration fix. The coded 4-lane position/threshold issue and
the coded-calibration anomalies remain a separate problem. The 16-lane victim
overrun can still happen if host scheduling delays a slot beyond the configured
limit; the monotonic deadline and short spin reduce wake-up jitter but do not
make a CPU scheduler real-time.

The slot-timing gate remains visible in the analysis. A future experiment should
measure whether the new deadline reduces `max_begin_drift` and victim overruns;
no claim about that is made here.

## Files

- `scripts/run_tcc_busy_preamble_multi_lane.py`: writes both start deadlines.
- `src/tcc_busy_preamble_32lane_victim.cpp`: waits and schedules slots on
  steady time.
- `src/tcc_device_counter_probe.cpp`: waits on the same steady deadline for
  start and end of sampling.

## Timing gate correction

Early sync tests showed runs with `max_begin_drift` of 5--10 ms but only about
21 us of end-of-slot lateness. A late wake at slot start does not by itself mean
the transmitted slot missed its end or that the channel failed. The runner and
both analyzers now keep `max_abs_slot_begin_drift_us` as a diagnostic and only
use end-of-slot lateness (`max_slot_lateness_us <= timing_tolerance`) as the
hard timing gate. Whole-run rejection for that diagnostic was an experiment
harness artifact, not a synchronization requirement.
