# TCC_BUSY 地址候选映射实验

## 目标

检验“对某个地址产生大量访问，再读取 32 个 TCC_BUSY ordinal 的向量，可以把该地址分到一个稳定 ordinal”这一前提。输出的是 allocation 内的相对偏移候选；ordinal 暂不等同于已证实的物理 TCC 编号。

## 实验设计

- 沿用已有的 HIP 单地址 `atomicAdd` 探针：每次只对一个候选地址执行 262,144 次原子操作，前面读取独立的 64 MiB 缓冲区作为 cache scrub。
- 扫描 64 个候选地址，地址相对 allocation base 每次增加 256B，覆盖 16 KiB。
- 每个候选地址在一次 profiler 执行中重复 8 次；做 8 次独立 profiler 执行。整体次序随机化。
- 同一轮采集 `TCC_BUSY` 与 `TCC_REQ` 的 32 元素向量。地址归类只根据 BUSY 的 dominant ordinal；REQ 用来检查两个计数器是否把同一地址指向相同 ordinal。
- 只有 8 次独立执行都出现非零 BUSY 且 dominant ordinal 一致的地址，才列为稳定候选。每个 ordinal 选择 BUSY dominant share 最高的偏移，同时保留所有候选和 share，避免隐藏歧义。

## 运行

```bash
python3 scripts/run_tcc_offset_phase_probe.py \
  --busy-address-map --device 0 --repeats 8 --rounds 8 \
  --seed 20261218 --out results/tcc_busy_address_map_01 \
  --plan-only
```

确认计划后，移除 `--plan-only` 运行；完整实验会自动编译探针、执行预检、采集 8 组、生成分析并打包 tar.gz。预估 8 次 profiler 执行、每次 512 个目标 dispatch 和 512 个 scrub dispatch。

## 主要输出

- `busy_address_map.csv`：每个稳定 BUSY ordinal 的推荐相对偏移及其跨运行强度。
- `busy_address_candidates.csv`：所有 64 个偏移的 BUSY/REQ ordinal、跨运行稳定性、counter share 与 allocation 中实际地址。
- `instance_vectors.csv`：每次 dispatch 的逐实例计数器值。
- `analysis.txt`、`environment.json`、profile 日志及 `complete.json`：实验摘要、环境与运行完整性。

## 解释边界和下一步

该实验只验证受控单进程 atomic 流量的地址到 profiler ordinal 关系。它不会单独证明 ordinal 是物理 TCC ID，也不会证明 32 个偏移能在并行访问时保持彼此隔离。若 BUSY 映射稳定，下一步先选两条不同 ordinal 的地址做同时访问和分离访问对照，再逐步扩大并行路数，并以跨进程接收端实测 BER 与有效速率；若 BUSY 映射不稳定，则不应据此直接构造 32 路信道。
