# TCC map calibration 01 结果

本文件保留 calibration 01 的历史结果。后续的同 kernel read/control 校准方案见 [calibration 02 protocol](tcc_map_calibration_02_protocol.md)。

## 完整性

- 归档可正常读取。计数器预检通过；`TCC_READ`、`TCC_REQ`、`TCC_BUSY` 各返回 32 个实例值。
- 8/8 个独立 run 成功，共 1,232 个目标 kernel dispatch（每 run 154 个）。环境为 `fpga05`、GPU 0、MI210 / `gfx90a`、ROCm `6.3.4-76`；代码提交 `87feb55a59582f26d824102822db3e2f66c8643b`。
- 每个 run 包含 77 种 stride/offset 模式，每种有 read 与 control 两次 dispatch。独立统计单位是完整 run，而不是 616 对条件或 1,232 个 dispatch。
- 归档 `analysis.txt` 把 region slot 写成 16 MiB；`plan.json` 和实际代码记录的是 10 MiB。这里是摘要文案错误，不影响采集数据；后续分析脚本已改为从计划读取 slot 大小。

## 观测

### 计数器路径

`TCC_REQ - TCC_READ` 在全部 1,232 个 dispatch 上都等于 256；每个 dispatch 中有 8 个序列位置各多 32 次。这与 256 个 block 各写一个 partial 结果相符，说明 `TCC_REQ` 混入了输出写请求，地址读分布应优先看 `TCC_READ`。

### Read/control 差值仍有固定残差

每个 read dispatch 的 `TCC_READ` 总量通常是 `address_count + 784`；control 总量通常为 728。因此 `read - control` 总量通常是 `address_count + 56`（616 对里 612 对恰为 +56，其余为 +55 或 +57）。这个固定残差在 1,024 个地址时已占约 5.5%，不能当成地址读取本身。

而且，高 stride 下逐实例的 `read - control` 向量出现负值：2 KiB、4 KiB、8 KiB stride 分别约有 9.3%、9.4%、11.8% 的实例差值为负。输入读取本身不可能产生负请求数，说明这个 control 尚不能作为逐 TCC 的可加性基线。它有助于估计总量，但不能直接给出每个 TCC 的纯输入请求数。

### 没有可重复的 offset 向量变化

- stride/offset 之间的 `TCC_READ` offset effect 绝对 L1 中位数约为 **224 次**，从 128 B 到 8 KiB stride 基本不变。
- 报告中的归一化比例从约 **0.34%** 升到约 **20.7%**，主要因为每个模式的地址数随 stride 从 65,536 降到 1,024，分母缩小了 64 倍。不能把这个比例升高解释成高 stride 的信道增强。
- 对相同 stride/offset 的 offset-effect 向量，跨 run 成对余弦相似度中位数约为 **0**；各序列位置变化方向也不稳定。效应大小重复，但效应落在哪些序列位置不重复。
- 原始 read 向量的有效实例数随 stride 从约 31.97 降到 13.63。小地址数时固定计数残差和有限样本会占更大比例；由于逐实例 control 基线不成立、向量方向也不跨 run 重复，目前不能把这解释成 TCC 地址映射。

## 当前结论

计数器采集路径可靠，`TCC_READ` 比 `TCC_REQ` 更适合作为后续读映射探针。但这批结果**没有证明某个 offset 能稳定地选择某组 TCC**。最重要的缺陷不是 run 数，而是 read/control 两个 kernel 的代码对象不同：固定的 56 次读计数残差和负的逐实例差值表明 control 没有匹配掉读 kernel 的固定访问开销。

因此不进入争用或信道攻击。下一步先重做校准：read 和 control 使用**同一个 kernel、同一代码对象**，都执行相同地址计算、active mask、归约和输出写；只通过运行时参数选择“读取输入”或“不读取输入”。再检查总量残差是否消失、每实例 offset-effect 向量是否跨 8 个独立 run 保持方向一致。

## 数据解释边界

`DIMENSION_INSTANCE` 值在该 ROCm JSON 中没有逐值实例编号，报告里的 `ordinal` 是序列位置，不是经确认的物理 TCC 编号。GPU 指针和 region slot 是虚拟地址分配信息，不能直接当作物理地址位。
