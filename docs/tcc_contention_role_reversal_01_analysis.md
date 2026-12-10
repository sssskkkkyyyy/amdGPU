# MI210 TCC ordinal 竞争反向验证 01：结果分析

## 数据完整性

- 上传归档可完整读取；顶层 `complete.json` 报告 8/8 run 完成，实际包含 8 个 run-level `complete.json` 和 64 个 trial-level `complete.json`。
- 构建成功（exit code 0）；运行平台为 fpga05、MI210 device 0、ROCm 6.3.4-76；归档记录代码提交 `05b6f6abfe980077c4218b1854a52e24e2a2b153`。
- 八个独立 allocation 的 32 个 baseline residue 全部得到 32 个不同的主导 ordinal；相对于 run 01，run 02–08 的 residue→ordinal 向量完全相同。
- 四种地址集合在每个 run 均通过目标校准，共 32/32 组；`TCC_READ` 主导 share 范围为 **99.551%–100%**。所有记录的 owner、校准、初始化、probe 和 victim 指针视图均为 2 MiB 对齐。
- 正向与反向的同组/异组读条件在 8 个 run 中有 6 个同时严格匹配 kernel 总数；run 03 两个方向、run 08 的反向各相差一个 16-launch slot（2400 对 2384 或 2416），差异不超过 0.7%。

## 主要结果

每个 trial 的延迟指标是活动 slot probe latency 中位数减去空闲 slot 中位数。独立统计单位为完整 run；trial 内样本和 slot 不是独立重复。

| 方向/条件 | active−idle 延迟中位数 | run 范围 |
|---|---:|---:|
| Forward same：probe ordinal 0，victim ordinal 0 | **32,962.727 µs** | 32,947.127–33,054.805 µs |
| Forward different：probe ordinal 0，victim ordinal 1 | **7,301.385 µs** | 7,250.829–7,729.867 µs |
| Forward compute | 80.080 µs | 79.040–80.560 µs |
| Forward sham | 0.160 µs | −0.319–1.040 µs |
| Reverse same：probe ordinal 1，victim ordinal 1 | **33,001.123 µs** | 32,785.371–33,054.967 µs |
| Reverse different：probe ordinal 1，victim ordinal 0 | **7,367.468 µs** | 7,299.789–7,377.867 µs |
| Reverse compute | 72.919 µs | 71.600–74.560 µs |
| Reverse sham | 0.001 µs | −0.160–1.280 µs |

同组减异组的 run-level 差值如下：

| Run | Forward same−different (µs) | Reverse same−different (µs) |
|---|---:|---:|
| 1 | 25,705.720 | 25,653.250 |
| 2 | 25,660.703 | 25,483.022 |
| 3 | 25,671.661 | 25,680.780 |
| 4 | 25,602.858 | 25,678.458 |
| 5 | 25,599.656 | 25,683.657 |
| 6 | 25,701.499 | 25,508.943 |
| 7 | 25,751.336 | 25,438.862 |
| 8 | 25,315.744 | 25,679.337 |

两个方向的差值均为 **8/8 run 正值**。Forward 中位差为 **25,666.182 µs**，Reverse 为 **25,665.854 µs**；相应 run-level 范围分别是 25,315.744–25,751.336 µs 和 25,438.862–25,683.657 µs。以完整 run 为单位重采样得到的中位数 95% percentile 区间分别约为 [25,599.656, 25,705.720] µs 和 [25,483.022, 25,680.780] µs；这只是 n=8 的描述性区间，不替代独立重复或统计推断。

同组与异组 active−idle 中位差约相差 **4.5 倍**；compute 和 sham 对照比同组结果小约三个数量级。这个方向反转结果降低了“只有 ordinal 0 的地址特别扰动”或“只有某个 probe 地址集特别敏感”的解释可能性：干扰在 probe 目标为 0 和 1 时都随同组条件出现。

## 重要限制与判读

1. **机制筛查通过，不是端到端攻击。** 两进程仍通过 HIP IPC 使用同一个 backing allocation，只访问不同地址页；实验没有 BER、bit rate 或非合作 victim 泄漏结果。
2. **不同 ordinal 也有明显延迟。** 异组 active−idle 约 7.3 ms，说明组间并非互相隔离。选择性体现为同组额外约 25.7 ms，而不是“同组变慢、异组完全不变”。
3. **计时样本率随延迟大幅下降。** 同组 active probe 每 trial 约 95–103 个样本，idle 约 1,558–1,574 个；异组 active 约 370–394 个。长事件使样本数减少，统计时必须继续以 run 为单位，不能把样本数当作证据量。
4. **延迟不是纯 TCC 服务时间。** 指标使用包围 probe kernel 的 HIP event 时间，可能包含 GPU dispatch/queue 等待。matched read 条件的 victim kernel launch 数几乎完全相同，compute/sham 很小，且角色反转复现；这些证据支持地址组相关竞争，但仍不能完全分离 TCC 内部排队、全局调度和事件计时影响。
5. **ordinal 是实验可重复的 profiler 标签。** 每个地址组的计数器 profile 高度集中，但本实验未独立验证 ordinal 与物理 TCC 通道编号的映射，也不应把该结果表述成完整物理 hash 逆向。

## 当前结论与下一步

**当前最强结论：** MI210 上，计数器校准为同一主导 ordinal 的地址组会比异组地址组造成更强的跨进程 probe 延迟；该差异在两个 probe ordinal 方向、8 个完整独立 run 中都复现。相较 pilot 02，这次反向实验确认了效应随“同组关系”变化，而不是固定 ordinal 0 的现象。

下一阶段应转向**彼此独立的显存 allocation**。在计时之前冻结选址策略，不用逐 allocation 的 counter 结果挑选地址；计时结束后再以计数器给两个 allocation 的实际地址组做盲测标签。主要问题是冻结的 bit16–20 模型能否跨 allocation 预测同组/异组。若预测和延迟差均能泛化，再推进 timing-only 的 victim 活动检测；若只在共享 IPC allocation 或在线 counter 选址时成立，就不能声称已有攻击者可用信道。

本批 8/8 个 allocation 的 baseline ordinal 向量完全相同，因此已将 run 01 保存为[冻结 baseline 参考表](tcc_role_reversal_01_baseline_reference.csv)，用于下一批盲测。它是训练/选址输入，不是对下一批 allocation 预测成功的证据。

## 相关记录

- [反向验证实验 protocol](tcc_contention_role_reversal_01_protocol.md)
- [冻结的 baseline residue→ordinal 参考表](tcc_role_reversal_01_baseline_reference.csv)
- [Pilot 02 分析](tcc_contention_pilot_02_analysis.md)
- [更新版提案](proposals/amd_mi210_tcc_security_proposal_v2.md)
