# TCC map calibration 01

## Research question

The previous sweep accessed 32,768 addresses over spans from 4 MiB to 256 MiB. Its per-instance `TCC_REQ` vectors were nearly uniform for all tested strides. This follow-up asks a narrower question: after subtracting a matched no-input-read control, do small power-of-two base-offset perturbations produce repeatable changes in the per-instance read-counter vector?

This is a mapping calibration step. It does not measure contention or establish a covert channel.

## Design

- Counters: `TCC_READ`, `TCC_REQ`, and `TCC_BUSY`. Before the main runs, a two-kernel preflight verifies that all three counters are available and each returns 32 instance values.
- Each stride/offset condition launches one read kernel and one control kernel. Both use a fixed 256-block × 256-thread grid, the same active-thread count, shared-memory reduction, and output stores. The read kernel loads one `uint32_t` per active thread; the control substitutes arithmetic for that input load.
- Strides: 128 B through 8 KiB. Base offsets: 0 and powers of two from 128 B through 64 KiB. Each pattern covers an 8 MiB address span; consequently, address counts range from 65,536 at 128 B stride to 1,024 at 8 KiB stride.
- Each stride/offset pair is assigned a disjoint 10 MiB region in one allocation. The region size is aligned to all tested strides. Region slots are randomized independently for each run, so the same input lines are not revisited between patterns and the slot number is not fixed to an offset.
- There are 77 stride/offset pairs × 2 conditions = 154 profiled launches per run, with 8 independent runs by default. The script checks GPU free memory before allocating; the full allocation is about 770 MiB.
- The analyzer forms per-instance `read - control` vectors, then compares each offset with offset zero of the same stride and run. The complete run is the independent unit; launches within a run are paired measurements.

The offset and region slot are GPU virtual allocation offsets. They are not physical addresses, and adding a power-of-two virtual offset does not by itself prove that one physical address bit was toggled. A repeatable result nominates an offset effect for follow-up; it does not identify physical TCC numbers.

## Run on the MI210 server

From the repository root:

```bash
git pull --ff-only
python3 scripts/run_tcc_map_calibration.py \
  --plan-only --device 0 --runs 8 \
  --out results/tcc_map_calibration_01

mkdir -p results
set -o pipefail
python3 scripts/run_tcc_map_calibration.py \
  --device 0 --runs 8 \
  --out results/tcc_map_calibration_01 \
  2>&1 | tee results/tcc_map_calibration_01.console.log
```

The preflight runs automatically. If it fails, the script stops before the eight-run sweep and creates a partial archive for diagnosis. If a run is interrupted or fails, inspect its log and resume the same output directory with `--resume` after resolving the cause.

## Completion check and files to return

The sweep is complete when the console log ends with `Complete:` and this count is 8:

```bash
find results/tcc_map_calibration_01/run_* -name complete.json -type f | wc -l
```

Check that the archive is readable:

```bash
tar -tzf results/tcc_map_calibration_01.tar.gz >/dev/null && echo ARCHIVE_OK
```

Send `results/tcc_map_calibration_01.tar.gz` and `results/tcc_map_calibration_01.console.log`. The archive contains the environment, plans, profiler JSON, raw per-instance vectors, paired offset effects, and analysis summary.

## Interpretation limits

- `TCC_READ` is closer to read activity than `TCC_REQ`, but the no-read control does not make hardware counters perfectly additive. Keep raw read and control vectors alongside their difference.
- `TCC_BUSY` measures pending-request cycles and can reflect latency or scheduling effects as well as mapping.
- The JSON records repeated `DIMENSION_INSTANCE` values without a per-value instance ID. The analyzer calls their serialized positions ordinals; do not call them physical TCC IDs without a separate calibration.
- If offset effects vary with randomized region slots or fail to repeat across independent runs, do not proceed to targeted contention. First determine whether allocation placement, counter noise, or another shared resource explains the result.
