# tcc_counter_smoke_01 结果

## 结论

**阶段 0 通过：这台服务器上的普通用户进程可以用 ROCm 6.3.4 的 `rocprofv3` 对 MI210 实际采集 `TCC_REQ` 和 `TCC_BUSY`。** HIP 编译和 profiler 运行均返回 0；采集输出对每个被测 kernel 的两个计数器各给出 32 个 `DIMENSION_INSTANCE` 值。

这只是计数器路径的 sanity check。被测 kernel 按顺序读取完整 64 MiB 工作集，32 个实例的请求数近乎均匀，因此它没有揭示地址 hash，也没有测量争用。

## 环境与结果

- 主机：`fpga05`；ROCm：`6.3.4-76`；GPU0：AMD Instinct MI210，`gfx90a`。
- `build.exit=0`，`profile.exit=0`；kernel 完成并输出 checksum。
- `rocprofv3` 实际接受了 `TCC_REQ,TCC_BUSY`，Profiler JSON 中也记录了这两个计数器及实例维度。
- 每个读 kernel 的 `TCC_REQ` 汇总约为 2.104 百万，32 个值分布在约 65.7–66.0 千之间；`TCC_BUSY` 也返回了 32 个非零实例值。
- smoke kernel 读取 64 MiB × 4 遍。若以 MI200 的 128B L2 line 估算，期望请求数约为 2,097,152；实测高约 0.35%。`TCC_REQ` 按文档定义统计 tag block 上的各类请求，计数可能多于到达 TCC 的请求，因此这个接近程度只作路径检查，不作精确事务模型。

压缩包中的 `rocprofv3-avail` 辅助程序不存在，所以 `available_pmc.txt` 和 `pmc_check.txt` 记下的是缺少该程序，并非 TCC 计数器采集失败。实际 `rocprofv3 --pmc ...` 成功，是更直接的兼容性与权限证据。旧脚本已增加对 `rocprofv3 --list-avail` 的回退。

## 解释限制

ROCm 6.3.4 的 JSON 中，`TCC_REQ` 和 `TCC_BUSY` 各自以 32 条重复计数记录输出，并在维度元数据中标出 `DIMENSION_INSTANCE` 大小为 32；每条值没有单独的实例编号字段。后续映射分析先按 JSON 序列位置标记 `ordinal 0..31`，并用跨独立进程的相同访问模式检查顺序和分布是否稳定。在这一点确认前，不把 ordinal 直接称为硬件 TCC 编号。

## 下一步

运行 [单进程 TCC 地址模式 sweep](../scripts/run_tcc_map_sweep.py)：每个独立进程重新分配 256 MiB 缓冲区，访问地址数固定为 32,768，只改变 128B–8KiB 步长和 0–1,920B 基址偏移。每个地址均按 128B 对齐；每种组合采集逐实例 `TCC_REQ/TCC_BUSY`。该实验用于找出可能产生非均匀请求分布的模式，不代表同通道争用或侧信道成立。
