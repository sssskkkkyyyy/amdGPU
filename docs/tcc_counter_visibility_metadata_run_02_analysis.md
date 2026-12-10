# TCC counter record metadata check 02

## Result

The 4-run short campaign completed on the revised code (`d7d575239b2e32eaade53235e4e10b53afb090fc`). It confirms that ROCprofiler returns 32 value rows for each of `TCC_BUSY`, `TCC_READ`, and `TCC_REQ`, but this device-counting path still does not provide a usable per-row instance coordinate through the current query.

For all four runs and all 50 samples per run:

- The counter dimension descriptor was `DIMENSION_INSTANCE`, dimension ID **7**, extent **32**.
- Querying the position with that dimension ID returned status **0** (success) and position **0** for every row.
- The raw `record_id` was identical across all 32 value rows for a given counter, and remained the same across all four runs: `TCC_BUSY=381117118466228224`, `TCC_READ=425590164786511872`, and `TCC_REQ=426716064693354496`.
- Each sample contains 96 rows total. `record_index` 0–31 holds the 32 `TCC_BUSY` values, 32–63 the `TCC_READ` values, and 64–95 the `TCC_REQ` values.

The values themselves are not duplicates: `TCC_BUSY` had 30–32 distinct values per sample, while `TCC_READ`/`TCC_REQ` had 10–17. Thus the service supplies a 32-value vector, but the record IDs and queried coordinate do not identify which value belongs to which physical TCC. The serialized positions may be treated only as anonymous output-order positions until their stability is tested.

This does not affect the previous active/idle result, which sums all records for each counter. It does block claims that the current device-counting experiment identifies individual physical TCCs or that a given vector coordinate corresponds to a specific TCC.

## API ambiguity and next diagnostic

The ROCprofiler-SDK 6.3.x API page says the dimension argument to `rocprofiler_query_record_dimension_position` currently allows only `0`, while the SDK's counter-record example iterates dimensions and passes `dim.id`. On this server the enumerated ID is 7; passing it reports success but produces only zero coordinates. This discrepancy is unresolved. The sampler has therefore been patched to log the result of querying both the enumerated ID and dimension ID 0 in a new `dimension_zero_probe` column. The patch is not part of this archive.

Run a short 2-read + 2-sham campaign with that patch. If dimension ID 0 yields positions 0–31, the API's documented restriction explains the earlier result. If it also yields only zero while each counter still has 32 distinct values, treat the values as anonymous ordinals and test same-pattern vector repeatability before attempting an equal-workload pattern classifier. Do not assign physical TCC labels from row order alone.

The run completed with the expected `SYS_PERFMON` warning. It is a metadata diagnostic, not a new security result. The top-level completion record reports 4/4 runs complete.

## Files and source

The archive's de-identified data are retained under the ignored `results/` directory locally. The sampler source now also probes dimension ID 0; see [`tcc_device_counter_probe.cpp`](../../src/tcc_device_counter_probe.cpp).

- AMD ROCm, [ROCprofiler-SDK 6.3.3 counter API](https://rocm.docs.amd.com/projects/rocprofiler-sdk/en/docs-6.3.3/_doxygen/html/counters_8h_source.html).
- AMD ROCm, [counter collection services](https://rocm.docs.amd.com/projects/rocprofiler-sdk/en/docs-6.3.2/api-reference/counter_collection_services.html).
