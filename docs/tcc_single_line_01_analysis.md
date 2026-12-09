# 单地址 TCC 路由正对照 01 结果

## 完整性

- `fpga05` / MI210 / `gfx90a` / ROCm 6.3.4-76；执行代码 commit `8e840ef28d8d8538cf6a68aeebf8a71e178b4b76`。
- 4/4 个独立 run 完成，共 1,024 个目标 dispatch、512 组 read/control 配对。
- `TCC_READ`、`TCC_REQ`、`TCC_BUSY` 预检各返回 32 个实例值。
- 对同一地址的每组 `TCC_READ(read)-TCC_READ(control)` 总差中位数 104，范围 102–106；总请求数不是 65,536，因为同 wavefront 重复 lane 访问会被合并，L1 也可能减少到达 L2 的请求。

## 单地址信号和重复性

- 归一化正差值向量的主导实例份额中位数为 **65%**，正差值有效实例数中位数为 **2.07/32**。与 feasibility 01 中 31.7–32/32 的近均匀分布相比，单地址模式产生了明显集中。
- 两次重复的主导 ordinal 在 **239/256（93.4%）** 的地址×allocation×run 组中相同。整体向量余弦中位数为 0.775、profile L1 中位数为 0.70，说明主导实例通常重现，但其余较小的正负差值仍有波动；差值向量不是逐通道的精确流量账本。
- 每个 run 的两个 allocation 分别都满足：32 个 256 B 候选偏移的主导 ordinal 覆盖了 **32/32 个不同 ordinal**（8/8 个 allocation 通过）。同一 allocation 内，候选地址之间的归一化 profile L1 中位数为 2.0，明显高于重复测量噪声 0.70。

这表明在当前 `rocprofv3` 观测条件下，地址偏移可以产生可区分的逐实例 TCC 读向量。结合 AMD 对 MI2xx 256 B TCC interleave 的描述，这是本项目第一次获得**单地址级路由选择性**的正面证据；它仍不是完整 hash 函数，也没有验证跨进程争用。[ROCm L2/TCC 说明](https://rocm.docs.amd.com/projects/omniperf/en/docs-6.2.4/conceptual/l2-cache.html) 将 MI2xx 描述为 32 个 TCC channel、256 B 地址交错；`TCC_READ[n]` 统计发往 L2 的读请求。[MI200 counter 定义](https://rocm.docs.amd.com/en/docs-6.0.0/conceptual/gpu-arch/mi200-performance-counters.html)

## 分配依赖是主要限制

- 同一 run 的两个 allocation 对相同 offset 给出相同主导 ordinal 的比例为 **50%**（64/128）。各 allocation 内部都有 32-to-32 的一一覆盖，但绝对映射不总能跨 allocation 复用。
- 以同一 buffer 编号和 offset 比较不同 run，所有 run-pair 的主导 ordinal 匹配比例为 **41.7%**（160/384）；整体 ordinal cosine 中位数仅 0.063。排序后 profile L1 中位数为 0，表示分布形状相同、主要峰值强度相近，但峰落在不同 ordinal。
- 事后对照 8 个 run×allocation 的 32 项映射表：其中 7 个表能与一个参考表通过 offset 索引循环移位 0 或 16 项完全对齐；剩下 1 个最多对齐 16/32 项。这个结果可能反映 allocation/page base 改变了通道映射相位，但目前没有物理地址或硬件 TCC ID，不能据此宣称已恢复 hash，也不能排除 ordinal 元数据解释。

## 当前判断

**地址路由的测量可行性获得了初步正面证据；路由规则的跨 allocation 稳定性和安全影响仍未证明。** 不能再说“没有任何地址选择性信号”；更准确的结论是：单地址、256 B 偏移扫描显示了集中且 allocation 内一一覆盖的 ordinal 选择性，但同一相对偏移在不同 allocation/run 下不保证落到相同 ordinal。

这使 TCC 逆向路线从“是否能观察到通道选择性”进入“哪些更高地址位/页放置因素改变路由”的阶段。当前还没有选择性争用或隐蔽信道结果，不能启动带攻击结论的双进程实验。

## 下一步

固定低 5 个 256 B interleave 位，逐个翻转地址的 bit 13–20，在同一 allocation 内再次用单地址正对照测量。这样可以检验高地址位如何改变 ordinal，并区分简单 interleave 与 allocation/page 相关 hash。只有映射对高位翻转呈现可重复规律后，才构造“同 ordinal / 不同 ordinal”访问对进入双进程争用验证。
