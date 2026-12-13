# TCC 地址相位扫描：tcc_offset_phase_01

## 运行完整性

归档记录 16/16 个 profile task 完成、16,384 个测量 dispatch，且 `failed_tasks` 为空。每个任务对 64 个 chunk、4 种 phase 各采 4 次；traffic 与 cache 分属两次 profiler 执行。统计单位应视为完整 profiler 执行，单次 dispatch 是进程内重复观测。

## 主要结果

- 每个地址以 256B 为步长扫描 64 个 chunk，并在每个 chunk 内比较 0、64、128、192B 四种 phase。traffic 的 `TCC_REQ` 与 cache 的 `TCC_HIT` 给出相同的 ordinal 映射：同一 chunk 改变 64B phase，没有改变 dominant ordinal。
- 前 32 个 chunk 覆盖 32 个不同 ordinal；chunk 32–63 与 chunk 0–31 逐项相同。因此在这组分配和访问方式下，观察到 ordinal 序列每 32×256B，即 8KiB，重复一次。
- 前 32 项映射为：`26,17,8,7,25,16,15,6,24,23,14,5,31,22,13,4,30,21,12,3,29,20,11,2,28,19,10,1,27,18,9,0`。8 次重复中映射稳定。
- 主导 ordinal 通常占对应计数器总量约 93.6%；这支持该计数器对目标地址访问有明显的实例偏斜，但不代表其它实例完全没有事件。

## 可支持的结论与边界

结果支持一个有限结论：MI210 上这组单地址 atomicAdd 探针的 profiler ordinal 响应，对 64B phase 不敏感，并呈现 8KiB 周期。它还不能证明 ordinal 就是物理 TCC 编号，不能恢复完整的地址到 TCC hash，也不能单凭本实验把周期归因为某一层缓存或互连结构。Profiler 的 instance ordinal 是结果向量位置；报告中应继续使用“ordinal”，避免称为物理 TCC ID。

这批分配基址均为 1MiB 对齐，没有提供多种 allocation base 低位布局的比较。因此目前未验证映射对不同分配基址、不同进程或其它访问类型是否保持不变。

## 下一步为何翻转 bit 13–19

既然低位索引每 8KiB 重复，下一轮把地址锚点按 1MiB 对齐，固定低 13 bit 和 256B chunk 位置，再分别 XOR 绝对 device address 的 bit 13–19。这样可以检验这些高位是否改变 dominant ordinal，同时避免通过地址加法意外连带改变更高位。结果仍是地址位与 ordinal 变化的经验关联；只有跨 allocation、跨进程复现并辅以竞争测量后，才适合提出更强的映射机制结论。
