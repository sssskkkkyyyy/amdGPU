# MI210 TCC 高位地址扫描 01：结果分析

## 数据完整性

- `fpga05` / MI210 / `gfx90a`；归档中的计划记录执行代码 commit `0cf325b8c401a2b6faeb22205c518c11a807cc72`。
- 4/4 个完整 run 成功，1,152 组 read/control 配对、2,304/2,304 个目标 dispatch 完成。
- 每个 run 使用两个 GPU allocation；两根 allocation base 指针都通过 2 MiB 对齐检查，因此本轮 offset 对 bit 13–20 的加法确实隔离了对应 GPU 虚拟地址位。
- 每个地址在每个 allocation 中做两次随机顺序 read/control 配对。地址对、重复和 allocation 是 run 内嵌套观测；独立统计单位仍是 **4 个完整 run**。

## 核心结果

对每个地址计算 `TCC_READ(read) - TCC_READ(control)`，将正差值归一化后比较 dominant profiler ordinal 与 32 项 profile：

| 翻转位 | dominant ordinal 改变 | profile 完全不重叠（L1=2） | profile L1 中位数 | 翻转前后总 TCC_READ 差值 |
|---|---:|---:|---:|---:|
| 13 | 8/128 | 0/128 | 0.70 | median 0，范围 −2 到 0 |
| 14 | 15/128 | 0/128 | 0.70 | median 0，范围 −2 到 +2 |
| 15 | 8/128 | 0/128 | 0.70 | median 0，范围 −2 到 +2 |
| 16 | 128/128 | 108/128 | 2.00 | median 0，范围 −2 到 +2 |
| 17 | 126/128 | 116/128 | 2.00 | median 0，范围 −2 到 +2 |
| 18 | 128/128 | 110/128 | 2.00 | median 0，范围 −2 到 +2 |
| 19 | 128/128 | 117/128 | 2.00 | median 0，范围 −2 到 +2 |
| 20 | 128/128 | 121/128 | 2.00 | median 0，范围 −2 到 +2 |

表中的 128 是 4 runs × 2 allocations × 8 residues × 2 repeats 的**嵌套配对数**，不是 128 个独立样本。高位效应的关键是它在每个独立 run 都出现：bit 16、18、19、20 的每个 run 中均为 32/32 配对改变 dominant ordinal；bit 17 每个 run 为 31/32 或 32/32。低位 bit 13–15 的变化比例则为 6.3%、11.7%、6.3%，profile 距离与同地址重复噪声（L1 中位数 0.70）相当。

bit 20 还呈现一个值得验证的 ordinal 关系：**121/128 个嵌套配对满足 `baseline_ordinal XOR flipped_ordinal = 4`**。按 run 汇总，该关系分别为 31/32、32/32、30/32、28/32。它是目前最清楚的映射候选，但仍是对 profiler ordinal 的事后观察，尚不能直接等同于物理 TCC 编号上的 XOR hash。

翻位前后的总 `TCC_READ` 差值中位数为 0，范围仅 −2 到 +2；也就是说，主要现象是计数分布在实例 ordinal 间**重新分配**，而不是总请求量明显增加。`TCC_REQ` 的 read-control 差值向量在 36,864 个 ordinal 记录中与 `TCC_READ` 完全相同，不能把它当成独立佐证。`TCC_BUSY` 的变化噪声较大，本次不作为路由结论依据。

## 当前能下的结论

这是 TCC 地址选择性逆向的**强正面可行性结果**：在指针 2 MiB 对齐的 MI210 allocation 内，bit 16–20 的单独翻转会稳定改变单地址的逐实例 `TCC_READ` profile，而 bit 13–15 基本不会；总读请求数近似不变。该结果比“存在可观测计数器”更进一步，说明某些高地址位会改变当前 counter 实例分布。

仍不能声称已经恢复 MI210 的物理 TCC hash。当前仅有 4 个独立 run；每个位只抽样 8 个低位 residue；profile 的 32 项是 rocprof JSON 序列 ordinal，数据没有给每项附上明确的硬件 TCC 实例 ID。GPU 虚拟地址到物理页的映射也未知。因此应将 bit 20 的 XOR4 关系视为一个待独立复现的候选规律，而不是结论。

本轮没有两个进程之间的争用测量，也没有 timing-only 解码、BER 或 covert-channel 结果。安全攻击尚未实现。

## 下一步

做单一预注册确认：以每 256 B 一个 residue 覆盖完整 8 KiB 低位范围（32 个 residue），重点翻转 bit 20，并把 bit 13 作为负对照；运行 8 个新独立 run、每个 run 两个 allocation、每个地址两次重复。确认 bit 20 的 profile 分离与 XOR4 关系能否跨完整 offset 集和新 run 保持，再讨论更完整的映射拟合。只有这个关系独立复现，才进入预先选定地址对的双进程争用实验。

完整可复核数据表见归档生成的 `address_bit_pairs.csv`、`address_bit_run_summary.csv`、`address_bit_summary.csv`、`tcc_feasibility_deltas.csv` 和每个 run 的 `complete.json` / `plan.csv`。
