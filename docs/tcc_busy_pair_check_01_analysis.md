# `tcc_busy_pair_check_01` 结果

## 完整性

归档记录 16/16 个 profiler runs 完成、640 个测量 dispatch，失败任务为空。每种条件在一次完整 profiler run 中重复 8 次；独立统计单位是完整 run。

## 地址 ordinal 对照

使用上轮得到的 allocation-relative 映射：A=0B→ordinal 26，B=8192B→ordinal 26，C=256B→ordinal 17。A/B 是同 ordinal 对照，A/C 是不同 ordinal 对照。它们仍是 profiler vector ordinals，不是已确认的物理 TCC ID。

- 当前半剂量单地址控制（每个地址 131,072 次 atomicAdd）中，TCC_REQ 的 A/B/C winner 在 16/16 次都符合映射；TCC_BUSY winner 符合映射的次数分别为 A 3/16、B 2/16、C 2/16，剩余多数以 ordinal 14 为最大项。这说明 BUSY 的单地址 winner 对负载剂量或背景项敏感，不能把“最大项”无条件当作地址标签。
- 同 ordinal pair S（A+B）在 16/16 次中 BUSY winner 都是 ordinal 26；ordinal 26 占 BUSY 总量中位数 93.04%。TCC_REQ 中位数为 99.91%。
- 不同 ordinal pair D（A+C）中，BUSY 在 ordinal 26 与 17 上各占约 46.5%，两者合计中位数 93.06%；TCC_REQ 两者各约 49.96%，合计 99.92%。这两组份额的运行范围不重叠：S 的 ordinal 26 share 高于所有 D runs，D 的 ordinal 17 share 高于所有 S runs。
- S/D 的 pair kernel 总 atomicAdd 数相同，都是 262,144。Profiler dispatch 时间中位数分别为 170.159 µs 和 86.080 µs；16/16 个配对 run 都是同 ordinal 更慢，中位差 84.000 µs（中位比约 1.98）。这支持同 ordinal 竞争造成明显额外成本的假设。

## 需要避免的误读

原始自动摘要用当前半剂量单地址 winner（BUSY 多数是 ordinal 14）定义 pair 的“目标 ordinal”，所以得到约 1.5% 的目标 share。这不是对上一轮地址映射的检验。按上一轮标定的 ordinal 26/17 重新计算，S 与 D 的 BUSY 目标份额分别约为 93.04% 和 93.06%。代码已修正为同时输出两种集合，并单独报告半剂量控制是否重现先前映射。

双地址 BUSY 向量与半剂量单地址向量之和的 cosine 较低（S 0.403，D 0.377），而 REQ 较高（S 0.994，D 0.988）。这说明 BUSY 响应随并发状态非线性变化，不能假设多个通道的读数简单相加。它不削弱 pair 状态能把活动集中到预期 ordinal 集合的观察，但限制了从单地址样本线性预测并发向量的做法。

## 结论与下一步

这是比单地址扫描更直接的空间可分辨性证据：预先映射到同一 ordinal 的两个地址并发时，BUSY 峰集中在该 ordinal；映射到两个 ordinal 的 pair 则在两处形成近似均分的峰，并且同 ordinal pair 慢约 2 倍。当前结果来自一个进程内被 profiler 逐 kernel 采集的受控 probe，尚未构成跨进程实时侧信道或隐蔽信道，也没有证明 ordinal 的物理身份。

下一步应实现两个独立 bit lane 的跨进程时隙实验：分别用 offset 0/256B 产生两路活动，以 ordinal 26/17 的 BUSY 增量独立解码 00、01、10、11；先用 10ms 时隙，再评估 5ms。需要保持同组训练/测试、随机顺序、sham 与 idle 控制，按完整 run 统计 BER 和吞吐。
