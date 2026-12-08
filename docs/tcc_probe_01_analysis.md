# tcc_probe_01 初步分析

## 数据与完整性

上传归档内的 `progress.json` 显示 136/136 runs 完成；`analysis.txt`、`analysis.json`、`mapping.csv` 和 `plan.json` 可恢复。`plan.json` 记录本批运行于 MI210 / gfx90a（HIP device 0，BDF `0000:68:00.0`），代码提交 `31048a8186861b5ecd6253d55913f42114c0cf8d`。

但上传的 `tcc_probe_01.tar.gz` 压缩流在中途截断，Windows tar 与 Python 均报告缺少归档尾部。汇总文件位于可恢复部分，因此下面能分析偏移矩阵；部分后续原始 CSV 和日志无法从此归档读取。以下数字来自归档中的 `mapping.csv` 和自动生成的分析摘要。

## 实验结果

- 计划为 32 个 victim 候选偏移各 4 个独立 run，另有 8 个 sham run，共 136 runs；每 run 12 个随机 active/idle 窗口。
- 1024 个 victim/probe 偏移组合的 active-minus-idle 时延差中位数为 **+146.038 μs**，范围 **+128.078 到 +177.117 μs**；每个组合的 4/4 run 差值均为正。
- 高延迟预测 active 的 AUC 中位数为 **0.9985**。
- Sham 偏移组合的时延差中位数为 **−0.020 μs**，范围 **−0.360 到 +0.240 μs**；AUC 中位数为 **0.4993**。
- 所有 32 个 victim 偏移对所有 32 个 probe 偏移都显示明显正差。对同一个 victim 偏移，32 个 probe 偏移间时延差的极差中位数只有 **5.54 μs**（范围 3.24–8.64 μs），远小于普遍出现的 128–177 μs active 效应。

## 当前结论

这批数据支持一个有限但清楚的观察：在该 MI210、该合成读 kernel 和当前 HIP 计时方法下，探测进程能够区分同卡另一进程是否正在运行受害者 kernel；sham 对照没有呈现类似差异。

它**没有**显示出清晰的偏移选择性：时延上升广泛出现在所有 probe 候选偏移上，而不是只在某个 victim/probe 偏移组合上突出。最高分 `victim=20, probe=13` 是从 1024 个组合中筛出的最大值；同一 victim 偏移的其他 probe 值也几乎同样高。因此该 top pair 不能解释为 TCC 通道碰撞，也不是确认性的映射结果。

可能解释包括共享 L2/TCC 带宽、GPU 上下文调度或 CU 争用、显存控制器、时钟变化等。当前计时结果还不能区分这些机制。AUC 是 run 内大量相关样本上的描述指标，独立 run 每格只有 4 个；不要把样本数当成独立重复数。

## 建议的下一步

1. **先做机制校准，不再扩大 32×32 盲扫。** 用 MI200 的 TCC per-instance 计数器观察候选 kernel 的 `TCC_REQ` / `TCC_BUSY` 等指标，确认 256B 偏移和 8192B 步长是否真的改变了通道分布。
2. **区分计算调度与缓存争用。** 加入 compute-only、L2-resident read 和不同 working-set 条件，尽量匹配 kernel launch 数、占用和运行时间；检查 active 延迟变化是否仍然广泛影响全部 probe offsets。
3. **只有计数器确认映射后**，才预先挑选少量可能同通道/异通道组合做更大独立重复，并用新数据确认偏移特异性。若差异始终对所有偏移均匀，则应把方向改写为 GPU 同卡进程活动检测/调度侧信道，而不是 TCC 通道 hash 逆向。
4. 需要进一步检查原始时间序列时，请从服务器重新打包并确认 `tar -tzf results/tcc_probe_01.tar.gz` 正常结束后再上传；本次上传件的压缩流不完整。
