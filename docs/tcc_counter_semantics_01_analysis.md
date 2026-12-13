# TCC counter behavior campaign 01

## Data integrity and platform

The archive reports 16/16 profiler tasks complete, zero failed tasks, and 832 measured dispatches. The independent replication unit is a complete profiler process; there are eight such repeats per counter set. The run environment identifies `fpga05`, MI210 access through `/dev/kfd`, UID/EUID 46190, and `CapEff=0`. This campaign measured a process profiling its own kernels; it does not establish cross-process counter visibility.

## Findings

1. **Read locality strongly changes TCC hit/miss and busy counts.** The stream and hotspot kernels issue the same number of loads. For the 16 MiB footprint, hotspot minus stream produced median paired changes of `+126,510 TCC_HIT`, `-126,976 TCC_MISS`, and `-266,180 TCC_BUSY`; for 64 MiB, the changes were `+516,716`, `-520,192`, and `-1,008,091`. The direction was consistent in all eight repeats at both sizes. `TCC_READ` changed by less than 1% in the aggregate, so the hotspot result is mainly a hit/miss and busy-state change rather than a large change in read-request count.

2. **Writes and atomics affect TCC_REQ without a comparable increase in TCC_READ.** At 1, 16, and 64 MiB, the write and atomic kernels each had median `TCC_READ=224`, while `TCC_REQ` was 16,608, 262,368, and 1,048,800, respectively. Those request totals equal payload bytes / 64 + 224. Write and atomic request counts matched at each size. `TCC_BUSY` was consistently higher for atomics than stores: about 3.0x at 1 MiB, 1.26x at 16 MiB, and 1.20x at 64 MiB. The raw busy counts are sums over 32 TCC instances and are not utilization percentages.

3. **The first read kernel added a measurable store side effect.** It wrote one checksum per workgroup. For the read cases, `TCC_REQ - TCC_READ` equals the number of workgroups: 1,024 at 1 MiB, 16,384 at 16 MiB, and 65,536 at 64 MiB. The compute control also wrote once per workgroup. This does not erase the read-locality result, because the paired read cases have the same group count, but it makes their total `TCC_REQ` and `TCC_BUSY` less clean as read-only measurements. The next campaign reduces read validation to one global store.

4. **Do not treat this run's HIP event duration as kernel duration.** The archive's HIP event measurements are much larger than ROCprofiler dispatch timestamps (for example, a 1 MiB store is about 118 us by HIP events but about 2.9 us by dispatch timestamps). The next campaign uses ROCprofiler dispatch timestamps as the duration measure and omits the divergent HIP event figure.

## Architectural interpretation and limits

AMD's MI200 counter documentation defines `TCC_REQ` as requests of all types measured at the tag block, `TCC_READ` as read requests, and `TCC_BUSY` as busy cycles. Thus, the observed low `TCC_READ` alongside increasing `TCC_REQ` for stores and atomics is consistent with the documented distinction. The MI200 documentation also identifies L2 as TCC and says it has 32 counter instances. [MI200 performance-counter definitions](https://rocm.docs.amd.com/en/docs-6.0.0/conceptual/gpu-arch/mi200-performance-counters.html)

ROCm's architecture guidance states that MI2XX/CDNA2 L2 uses 128-byte cache lines and warns that the hit counter uses “hit-on-miss” accounting: a later request to a line while the miss is pending can be counted as a hit. The sharply increased hotspot hits are therefore useful evidence of a changed access pattern, but `TCC_HIT/(TCC_HIT+TCC_MISS)` should not be presented as a simple conventional cache hit rate. [ROCm L2/TCC guidance](https://rocm.docs.amd.com/projects/rocprofiler-compute/en/docs-7.14.0/conceptual/cdna/l2-cache.html)

The exact write/atomic relation `TCC_REQ = payload_bytes/64 + 224`, together with roughly half hits and half misses, is a useful clue about the write-side request granularity. It is not yet proof of how a 128-byte line is split or how addresses map to TCC instances. The stride sweep in campaign 02 is designed to test that clue. No address-to-instance mapping or attack channel is established by this dataset.

## Next experiment

Campaign 02 fixes every read, write, and atomic workload at 262,144 32-bit operations and varies the address stride across 4, 32, 64, 128, and 256 bytes. It also compares unique-address atomics with the same number of atomic operations to one shared address. Validation writes one sink value rather than one value per workgroup. The design allows address spacing, access type, and same-address atomic contention to be compared separately.
