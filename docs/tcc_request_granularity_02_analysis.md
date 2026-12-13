# TCC 请求步长实验 02：结果与解释

## 数据完整性

- 设备：fpga05 上 AMD Instinct MI210（gfx90a）。
- 完成 8 个独立进程重复；每个重复有 traffic 与 cache 两个独立 profiler 执行。
- 总计 1024 个测量 dispatch，失败任务为空。
- 每个被测 dispatch 固定执行 262,144 次 32-bit 操作；每次前有独立的 64 MiB scrub kernel。
- read 校验只做一个全局 sink store，避免每个 block 的校验写入污染 TCC 请求统计。

## 主要结果

下表给出 traffic profile 的跨运行中位数。`R` 为 volatile read，`W` 为 write，`A` 为不同地址 atomicAdd，`Q` 为所有操作竞争同一地址。数字是每个 dispatch 的事件计数；`TCC_BUSY` 是 32 个可见实例的 busy-cycle 总和，不是利用率。

| 条件 | TCC_READ | TCC_REQ | TCC_BUSY | profiler dispatch 中位数 |
|---|---:|---:|---:|---:|
| R4 | 8,416 | 8,417 | 174,540 | 5.76 µs |
| R32 | 131,296 | 131,297 | 504,158 | 11.88 µs |
| R64 | 262,368 | 262,369 | 837,111 | 17.96 µs |
| R128 | 262,368 | 262,369 | 1,016,638 | 21.12 µs |
| R256 | 262,368 | 262,369 | 1,299,839 | 26.32 µs |
| W4 | 224 | 16,608 | 57,157 | 3.04 µs |
| W64 | 224 | 262,368 | 1,216,062 | 24.36 µs |
| W128 | 224 | 262,368 | 1,873,056 | 36.16 µs |
| W256 | 224 | 262,368 | 2,307,876 | 44.60 µs |
| A4 | 224 | 16,608 | 174,439 | 5.64 µs |
| A64 | 224 | 262,368 | 1,933,353 | 38.52 µs |
| A128 | 224 | 262,368 | 3,530,696 | 68.72 µs |
| A256 | 224 | 262,368 | 4,222,731 | 83.40 µs |
| Q (one address) | 224 | 4,320 | 26,097 | 5.24 µs |

### 可以支持的结论

1. **地址步长稳定改变 TCC 请求和负载。** 对 read，TCC_READ/TCC_REQ 从 stride 4B 的约 8.4k 增至 64B 的约 262k；从 64B 增至 128B、256B 后请求计数持平，但 TCC_BUSY 和执行时间继续增加。write 与独立地址 atomic 的 TCC_REQ 也在 64B 到达约 262k 后持平，TCC_BUSY 仍随 128B/256B 增大。相对 4B 基线的主要计数和执行时间差异，在 8 个独立重复中方向一致。

2. **同地址原子操作与独立地址原子操作产生不同的 TCC 流量。** Q 和 A4 的操作数相同，但 TCC_REQ 中位数分别为 4,320 与 16,608，TCC_BUSY 分别约 26.1k 与 174.4k；Q−A4 的 TCC_REQ、TCC_BUSY、TCC_HIT、TCC_MISS 在 8/8 重复中均为负。结果与同一 wavefront 内的同地址请求在到达 TCC 之前或 TCC 处发生合并/聚合相符，但现有计数器不能定位合并发生在哪一级，也不能单独证明具体硬件机制。

3. **读流量校验基本通过。** 对 R 条件，TCC_REQ−TCC_READ 恒为 1，与唯一的全局 sink store 相符。这说明本轮 read kernel 的验证写入污染已被大幅削减。

4. **观察与 MI2XX 的 128B cache-line 文档一致，但并没有反推出地址 hash。** AMD ROCm 文档说明 CDNA2 MI2XX 的 L2/TCC cache line 为 128B；请求步长实验观察到地址跨度影响请求和 busy 事件。TCC_REQ 是在 tag block 处测得的请求工作量，不等于唯一 cache line 数，也不直接标识某次请求去了哪个 TCC。因此不能把 64B 饱和点解释成 cache-line 大小，亦不能据此宣称已恢复 TCC 地址映射。

## 目前仍未知

- `TCC_BUSY` 是 raw cycle 总和；不同 TCC 可能并行忙碌，所以不能除以一个周期数直接解释成 GPU 利用率。
- `TCC_HIT`/`TCC_MISS` 是硬件事件分类，不应将总和简单转换成普通应用语境的缓存命中率。AMD 文档指出 CDNA 的 L2 使用 hit-on-miss 统计：同一 cache line 的 miss 尚未返回时，后续请求可能被计为 hit。
- 当前 JSON 为 32 个计数器实例保留了数组值，但没有稳定的物理 TCC 名称。之前同地址 Q 的最大 ordinal 在独立进程之间有变化；ordinal 不能直接当作物理 channel 编号。
- stride 同时改变地址跨度、每条 cache line 上的访问数以及并发请求形态。这一批没有隔离所有这些因素。

## 下一步

下一轮在同一分配中固定同一原子操作和操作数，比较：

- `I0..I31`：一个 128B 对齐区域内的 32 个 word offset（4B 到 124B）。
- `L0..L31`：相邻地址相隔 128B，观察多个 cache line 的响应分布。

脚本会对每个地址记录设备地址和 32 项 TCC counter vector，在同一次 profiler 执行内比较 ordinal 响应分布，并跨独立进程重复。结果只用于定位对齐/偏移是否影响可见的 instance vector；没有标签时仍不把 ordinal 当成已确认的物理 TCC。

## 参考资料

- AMD ROCm Compute Profiler，L2/TCC：MI2XX cache line 为 128B，并介绍 TCC 请求与 fabric 事务：[官方文档](https://rocm.docs.amd.com/projects/rocprofiler-compute/en/docs-7.14.0/conceptual/cdna/l2-cache.html)。
- AMD ROCm MI200 performance counters：`TCC_BUSY` 是 L2 busy cycles，`TCC_REQ` 是 tag-block 请求，`TCC_READ`、`TCC_HIT`、`TCC_MISS` 的定义：[官方文档](https://rocm.docs.amd.com/en/docs-6.0.0/conceptual/gpu-arch/mi200-performance-counters.html)。
