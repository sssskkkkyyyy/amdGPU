# TCC_BUSY 双地址并发验证

## 目的

验证地址映射表能否预测两个地址同时访问时的逐实例计数器向量。比较“映射到同一 ordinal 的两个地址”与“映射到不同 ordinal 的两个地址”，同时以两个单地址读数之和作为向量基线。

## 地址和访问方式

根据 `tcc_busy_address_map_01`：

- A：allocation base + 0，映射到 ordinal 26。
- B：allocation base + 8192，映射到 ordinal 26，与 A 相隔 8 KiB。
- C：allocation base + 256，映射到 ordinal 17。
- S：一个 kernel 并发访问 A 和 B；D：一个 kernel 并发访问 A 和 C。每个 pair kernel 发出 262,144 次 atomicAdd，线程交替访问两地址，各地址 131,072 次；A/B/C 单地址对照各做 131,072 次。

实验收集 `TCC_READ`、`TCC_REQ`、`TCC_BUSY` 的 32 实例向量，每次测量前运行 64 MiB scrub。独立统计单位是一整次 profiler 执行，单次 kernel dispatch 是嵌套样本。

## 运行

```bash
python3 scripts/run_tcc_offset_phase_probe.py \
  --busy-pair-check --device 0 --repeats 16 --rounds 8 \
  --seed 20261219 --out results/tcc_busy_pair_check_01 \
  --plan-only
```

确认计划后，移除 `--plan-only` 正式运行。该设置共 640 个目标 dispatch 和 640 个 scrub dispatch。

## 输出和判断

- `pair_comparison.csv`：按完整 profiler 执行报告 S/D 的 BUSY、REQ 向量相对单地址向量和的余弦相似度、目标 ordinal 集合所占比例、总计数器比值及运行时长。
- `instance_vectors.csv`：每个地址条件的逐实例数据。
- `analysis.txt`、`run_summary.csv`、profile 日志：完整摘要和复现信息。

如果 pair 向量在 BUSY 上能稳定覆盖两个不同 ordinal，且与两个单地址向量和的相似度较高，就支持计数器具有多地址空间分辨能力。若同 ordinal 与异 ordinal pair 没有稳定差异，或 BUSY 向量相似度低，则现阶段不应据此宣称存在可扩展的 32 路并行信道。无论结果如何，本实验仍只验证 profiler ordinal，不证明其为物理 TCC 编号，也不替代跨进程实时采样和 BER 测量。
