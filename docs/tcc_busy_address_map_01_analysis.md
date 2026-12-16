# `tcc_busy_address_map_01` 结果

## 完整性

归档的 `complete.json` 记录 8/8 个 profiler runs 完成、4,096 个测量 dispatch，`failed_tasks.json` 为空。每个地址每个 run 有 8 次嵌套 dispatch；独立统计单位是完整 profiler run。

## 观察结果

- 64 个 256B 步进的相对偏移，在 8/8 个 runs 中都有稳定的 TCC_BUSY dominant ordinal；这些偏移总共覆盖 32 个 ordinal，每个 ordinal 对应两个候选地址。
- TCC_BUSY 和 TCC_REQ 的 dominant ordinal 在全部 64×8=512 个“地址×run”对照中完全一致。序列每 32 个地址重复，间隔为 32×256B=8KiB，与此前 TCC_REQ 地址扫描相符。
- 两个计数器的集中程度不同：TCC_REQ 的 dominant share 中位数约 93.6%；TCC_BUSY 约 19.4%（64 个偏移范围约 18.6%–24.9%）。BUSY 的最大实例可稳定排名第一，但仍有大量读数落在其它实例。
- 同一 run 内 8 次嵌套 dispatch 的 BUSY winner stability 中位数为 81.25%，范围 62.5%–100%；跨完整 runs 的聚合 winner 更稳定。这意味着映射适合先做较长的校准，不应假设短窗口也同样可靠。
- 归一化 BUSY 与 REQ 实例向量的余弦相似度中位数约 0.665，实例间 Pearson 相关中位数约 0.703。两者胜出实例相同，但完整分布并不相同。

## 结论与边界

当前数据支持有限结论：在 MI210、该 atomicAdd 探针和 rocprofiler 采集条件下，allocation-relative offset 可稳定预测逐实例计数器向量中的 dominant ordinal；TCC_BUSY 的 dominant ordinal 与 TCC_REQ 对齐。用户的“单地址访问可用计数器定位到一个响应实例”思路有数据支撑。

不能据此说该地址只访问一个物理 TCC。BUSY share 较分散，且 ordinal 只是 profiler 返回向量的位置，不是已经确认的物理 TCC 编号。实验也未检验并发地址是否在 BUSY 向量里形成可区分的多峰，或普通用户态跨进程采样能否实时取得同样的 32 实例向量。

## 下一步

用 offset 0 和 8192（同一 dominant ordinal 26）作为同组映射对照，用 offset 0 和 256（ordinal 26 与 17）作为异组映射对照。比较两个地址并发时的 BUSY/REQ 向量与两个单地址向量之和的相似程度。若异 ordinal 对照也无法被向量区分，就停止扩展 32 路并行假设，先重新检查计数器含义或采样粒度。
