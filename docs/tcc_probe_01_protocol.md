# MI210 TCC/L2 偏移争用筛查协议

## 研究动机

MI210 属于 CDNA2/gfx90a。AMD 的 CDNA2 白皮书说明每个 GCD 有 32 个 L2 slices、总计 8 MiB；ROCm profiler 文档将 MI2xx TCC 描述为按 256B 地址交错的 32 个通道，并说明请求映射经过 hash。MI200 性能计数器文档公开了各 TCC 实例的 busy、request、hit、miss 等指标。

公开文档没有给出足够的地址 hash 细节。本实验先扫描一组相对地址偏移，观察同一 GPU 上独立进程之间是否出现 offset-dependent timing contention，为后续用 ROCm counter 校准映射、再做独立确认提供筛选结果。

参考资料：

- [AMD CDNA 2 Architecture White Paper](https://www.amd.com/content/dam/amd/en/documents/instinct-business-docs/white-papers/amd-cdna2-white-paper.pdf)
- [ROCm Omniperf: L2 cache (TCC)](https://rocm.docs.amd.com/projects/omniperf/en/docs-6.2.1/conceptual/l2-cache.html)
- [ROCm MI200 performance counters](https://rocm.docs.amd.com/en/docs-6.0.0/conceptual/gpu-arch/mi200-performance-counters.html)
- [MI210 Customer Acceptance Guide](https://instinct.docs.amd.com/projects/system-acceptance/en/latest/gpus/mi210.html)

## 候选映射与 kernel

- 32 个候选偏移为 `0, 256, ..., 31×256` 字节。
- 每个 probe 集合包含 512 个依赖指针节点，节点相隔 8192 字节，触及约 32 KiB 的 cache lines；每个样本做 2048 次依赖加载，以减少对主机提交耗时的依赖。
- victim 分配 64 MiB GPU 缓冲区，以 `offset + i×8192` 地址模式反复读取 2048 个地址。若这些地址都落入同一 TCC slice，名义 64B cache-line footprint 约为 128 KiB，低于白皮书所述约 256 KiB/slice 容量；实际分布仍由 hash 决定。每轮选定一个候选 offset；探测进程则轮转测量全部 32 个候选 probe offset。
- 假设 8192B 步长在简单 256B interleave 下保持候选低位通道选择；实际实现可能 hash 更高位，因此这只是可检验假设，不是已确认的映射。

两个进程先分别完成 GPU 初始化，再由本机共享的 start file 对齐开始时间。每轮有随机交错且数量平衡的 active/idle 窗口，边界留 guard interval。Sham 仍有随机 label，但 victim process 不运行 kernel。

## 输出与统计单位

- `probe.csv`: GPU event 计时、窗口标签、probe offset、样本时间。
- `victim.csv`: 每个窗口内的 kernel launch 数和 victim offset。
- `run.json`, `schedule.csv`, `probe.log`, `victim.log`: 命令、设备、随机种子、实际计划和诊断信息。
- `mapping.csv`: 对每个 victim/probe offset 组合输出 run-level active-minus-idle 差、bootstrap 区间、正差比例及高延迟 AUC。
- `analysis.txt` / `analysis.json`: 探索性结果摘要。

独立统计单位是 complete run。同一 run 内的窗口和 kernel 样本不当作独立重复。默认 32 个 victim offset 各 4 个 run，另有 8 个 sham run。因为从 1024 个 offset pair 中筛选最大差值，这批实验仅用于提名后续确认条件；不能直接把 top pair 当作显著信道。

## 解释边界

这批实验用 GPU kernel 测 TCC/L2 争用，不测 SDMA、PCIe 或 H2D/D2H。探测者访问自己的 GPU 分配，不读取 victim 数据。即使出现可复现差异，也需要用 per-TCC counter 验证 channel 映射，并用预先选定的 offset pair、更多独立 run、sham 与不同地址分配做确认。调度、时钟和其他共享资源仍可能解释延迟变化。

当前计时 probe 不需要性能计数器。若计数器权限不可用，可保留 timing-only 筛查，但需要降低“已经确认 TCC 映射”的表述强度。
