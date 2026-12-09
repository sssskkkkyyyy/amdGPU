# MI210 TCC bit-20 确认 02：结果分析

## 数据完整性

- `fpga05` / MI210 / `gfx90a`；代码 commit `ce5252bdf31a622028766af2a73218fe381ef115`。
- 8/8 个独立 run 完成；每轮 768 个、共 6,144 个目标 dispatch 均成功。无失败 run。
- 每轮两个 allocation base 都通过 2 MiB 对齐检查，共 16/16 个 allocation。
- 每个 bit 有 1,024 个嵌套比较（8 runs × 2 allocations × 32 residues × 2 repeats）；统计独立单位仍是 **8 个完整 run**。

## 主要结果

| 条件 | dominant ordinal 改变 | XOR4 | 正差值 profile 完全不重叠 | profile L1 中位数 | 总 `TCC_READ` 差值范围 |
|---|---:|---:|---:|---:|---:|
| bit 13 负对照 | 61/1,024（6.0%） | 0/1,024 | 0/1,024 | 0.70 | −2 到 +2 |
| bit 20 目标 | 1,024/1,024（100%） | 955/1,024（93.3%） | 933/1,024（91.1%） | 2.00 | −2 到 +2 |

bit20 的 XOR4 比例在每个 run 都较高，分别为 **95.3%、93.0%、93.8%、93.0%、93.0%、87.5%、94.5%、96.1%**；每个 run 的 128 个嵌套配对都改变 dominant ordinal。bit13 的变化率为 2.3%–10.9%，没有出现 profile 完全分离，和此前观察到的重复噪声一致。

翻转前后总 `TCC_READ` 计数的中位差为 0、最大偏差仅 ±2。信号表现为逐实例 profile 重排，不是总请求数明显变化。`TCC_REQ` 的 read-control 差值在所有记录中与 `TCC_READ` 完全相同，不能视为独立复现；`TCC_BUSY` 不作为本结论证据。

## 当前结论

bit20 的**相对 ordinal 变化规律已得到独立复现**：在完整 32 个低位 residue、两个 allocation 和 8 个新 run 中，翻转 bit20 始终改变 dominant profiler ordinal，并在约 93% 的嵌套配对中满足 XOR4；bit13 负对照仍接近重复噪声。这比 address_bits_01 的稀疏初筛更有力，支持“MI210 的高地址位会影响单地址逐实例 TCC counter profile”这一微架构结论。

这仍不等于恢复了物理 TCC hash。ordinal 还未与明确的硬件实例编号关联；跨 run/allocation 的绝对 ordinal 关系并非完全稳定（综合 profile 的 dominant-ordinal 匹配率 58.9%），因此 XOR4 应限定为同一 allocation 中翻 bit20 的可复现相对变换。数据没有两个进程同时争用、延迟解码、BER 或信息泄露结果。

## 下一步

补齐 bit16–19：使用同一 full-residue 方案，以 bit20 作已知正对照、bit13 作负对照，检查 bit16–19 的 dominant-ordinal XOR 众数能否跨 residue、allocation 和 run 复现。只有高位变换有可预测关系，才把按计数器 profile 预选的“重叠/分离”地址对送入跨进程争用实验。

完整结果可在归档生成的 `address_bit_pairs.csv`、`address_bit_run_summary.csv`、`address_bit_summary.csv`、`tcc_feasibility_deltas.csv` 及 8 个 run 的 `complete.json` / `plan.csv` 中复核。
