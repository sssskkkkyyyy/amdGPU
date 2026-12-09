# MI210 TCC 高位地址映射 03：结果分析

## 数据完整性

- 8/8 个独立 run 完成；每个 run 1,792 个目标 dispatch，共 14,336 个。
- 每个 run 的两块 GPU allocation 都通过 2 MiB 对齐检查，共 16/16 个 allocation。
- 每个 bit 有 1,024 个嵌套配对（8 runs × 2 allocations × 32 residues × 2 repeats）。独立统计单位仍是 **8 个 run**。
- 运行代码来自 commit `bc0b1154bbd12ab3865699ce9008ce86e1d44b77`。

## 直接观测

bit13 负对照仅有 57/1,024（5.6%）改变 dominant ordinal，且没有 profile 完全分离。bit16–20 则分别有 1,024、990、1,024、1,024、1,024 个配对改变 dominant ordinal；各位的 profile 完全不重叠比例约为 90%–91%。翻位前后的总 `TCC_READ` 差值都只在 −2 到 +2 左右，现象主要是计数在实例 ordinal 之间重新分配，而不是总读量显著变化。

直接统计 `baseline_ordinal XOR flipped_ordinal` 会低估规律：bit16–19 的全局 XOR 众数占比只有约 47%–48%，看起来不像简单 XOR 常数。进一步按**基准 dominant ordinal** 条件化后，出现了明显更稳定的映射。

## 条件映射结果

定义映射 `F_b(s)`：基准地址的 dominant ordinal 为 `s` 时，地址翻转 bit `b` 后最常见的 dominant ordinal。每个位有 32 个输入 ordinal；每个输入的目标 modal share 中位数为：

| 翻转位 | 每个 source ordinal 的 modal share 中位数（最小） | 整 run 留出预测准确率中位数 | 留出 run 范围 |
|---|---:|---:|---:|
| 16 | 95.4%（85.3%） | 95.3% | 92.2%–97.7% |
| 17 | 93.9%（84.4%） | 93.8% | 90.6%–96.9% |
| 18 | 93.9%（85.3%） | 94.1% | 89.1%–98.4% |
| 19 | 93.9%（85.3%） | 94.1% | 92.2%–96.9% |
| 20 | 96.8%（84.8%） | 93.8% | 93.0%–96.1% |

留一 run 验证每次用其余 7 个完整 run 学映射，在完全留出的第 8 个 run 上评分；每个准确率的分母是该 run 中 128 个嵌套地址配对。bit13 的 identity 预测准确率中位数是 94.5%，其拟合映射没有优于 identity，符合“没有位翻转效应”的负对照表现。完整结果在 `address_bit_lopo_validation.csv`。

对 bit16–20 的 32 态映射，汇总后每个位都是一个双射和 involution（`F_b(F_b(s)) = s`），五个位之间两两交换。它们生成 32 个变换，并在 32 个 ordinal 上形成单一轨道。这意味着：**就 dominant ordinal 这一统计量而言，存在一种重新编号方式，使五个地址位变换等价于五个独立的二进制位翻转。**这与“profiler ordinal 是某种内部通道编号的未知置换”相容，也解释了为什么 bit20 在 ordinal 标签上恰好呈现 XOR4，而其他位的 XOR 众数看起来不稳定。

按单个 run 分别拟合时，40 个 bit/run 映射中有 38 个与 pooled map 的 32 个状态完全一致；例外是 run_05 的 bit18 和 run_08 的 bit20，各有一个 source ordinal 的众数目标不同。也就是说，代数结构是强线索，但还不是无噪声恒等式。

冻结的 03 映射表保存在 [tcc_address_bits_03_ordinal_map.csv](tcc_address_bits_03_ordinal_map.csv)，包含 bit13 负对照及 bit16–20 的 32 态映射。组结构和两两交换检查见 `address_bit_map_structure.csv` 与 `address_bit_map_commutation.csv`。

## 关键限制：映射只解释 dominant ordinal

这个发现不能直接写成“恢复了 MI210 TCC hash”。留一 run 映射能以约 91%–98% 准确率预测**最大计数的 ordinal**，但不能预测完整 32 项 counter profile：按该映射置换基准 profile 后，bit16–20 的中位 L1 距离仍为 0.70（不置换时为 2.00），余弦相似度中位数约 0.775；第二大 ordinal 按同一映射预测的准确率只有约 2%–5%。7,168 个候选 profile 中，6,885 个有两个正计数分量；最大和第二大分量的中位份额分别为 65% 和 35%。因此映射主要跟踪最大分量，另一个分量没有被这个五位模型解释。

这是当前最重要的实质性问题：我们有可重复的 dominant-ordinal 变换结构，但尚未证明它代表完整 TCC 路由，也不知道这两个正分量分别对应什么硬件行为。报告仍只使用 profiler 的序列 ordinal；JSON 没有给出各值的硬件 TCC ID。TCC_READ 与 TCC_REQ 差值向量相同，也不是两份独立佐证。

## 当前结论

这是一项积极的逆向可行性结果：完整 32 个 256 B residue、两 allocation 和 8 个 run 中，bit16–20 对 dominant ordinal 的条件变换稳定；跨 run 留出预测远高于 identity 基线。组合关系呈现一个可检验的五维二进制结构。这个结构为后续研究提供了可复现假设，但还不是物理通道 hash，也没有证明同通道争用、定时解码或隐蔽信道。

## 下一步：冻结映射的独立地址验证

先不做双进程竞争。用本批 `tcc_address_bits_03_ordinal_map.csv` 作为**冻结模型**，在新分配和新 run 上逐项预测翻位后的 dominant ordinal，不允许用新批数据重新拟合预测表。若预测能跨新分配复现，再研究 profile 第二分量和 TCC 计数含义；随后才用小规模同卡双进程实验验证 predicted-same 与 predicted-different 地址对是否产生局部争用差异。

新实验命令、完成检查与判读门槛见 [tcc_address_bits_04_protocol.md](tcc_address_bits_04_protocol.md)。
