# 面向 AMD CDNA 2 MI210 的 TCC 路由逆向与跨进程安全影响

> **版本说明：** 本文是 2026-12-10 较早的讨论稿，阶段计划和“当前结论”没有包含 `tcc_contention_pilot_02`。请以[更新版提案](amd_mi210_tcc_security_proposal_v2.md)中的证据、阶段门和下一步为准；本文保留作历史实验记录与相关工作背景。

**提案讨论稿｜2026 年 12 月 10 日**

## 一句话提案

不把 NVIDIA 的 GPU 信道直接搬到 AMD，而是利用 MI210 可读的逐实例 TCC 性能计数器，研究 AMD CDNA 2 的 L2/TCC 地址路由能否被用户态微基准稳定区分；若能，再验证同一张卡上的另一个进程是否会因访问相同 TCC 资源而产生可由计时器观察的选择性干扰。

## 研究动机与架构依据

AMD CDNA 2 白皮书描述：每个 GCD 有共享 L2，按 32 个 slice 物理分布，合计 8 MiB，16 路组相联；slice 与内存控制器相连。ROCm 文档进一步称 MI2xx 有 32 个 L2/TCC channel，采用 256 B 地址交错，并由 hash 将请求分发到 channel。公开资料没有给出 MI210 完整的地址到 TCC 映射函数。这里的研究缺口不是“AMD 有缓存”，而是：**在 MI210 上，软件可控制的 GPU 地址模式如何影响 TCC 分布；这种分布能否预测另一个进程的局部争用与泄漏。**

AMD 的性能计数器提供 `TCC_REQ[n]`、`TCC_READ[n]`、`TCC_BUSY[n]` 等 0–31 实例计数，可用于观察请求和繁忙度。但 AMD 同时说明，`TCC_REQ` 在 tag block 计数，可能多于实际到达 TCC 的请求。因此计数器用于校准/机制解释，不能未经验证地当成地址事务真值，也不应作为最终攻击者必须拥有的观测接口。[CDNA 2 白皮书](https://www.amd.com/content/dam/amd/en/documents/instinct-business-docs/white-papers/amd-cdna2-white-paper.pdf)；[ROCm TCC 架构说明](https://rocm.docs.amd.com/projects/rocprofiler-compute/en/docs-6.3.1/conceptual/l2-cache.html)；[MI200 性能计数器定义](https://rocm.docs.amd.com/en/docs-6.0.0/conceptual/gpu-arch/mi200-performance-counters.html)

MI210 是单 GCD 的 PCIe 卡，104 个 CU、64 GiB HBM2e；本服务器有 4 张 MI210。MI210 与 MI250X 同属 CDNA 2，但 MI250X 是双 GCD 产品，不能把它的拓扑和结果直接当作 MI210 事实。[AMD MI210 平台资料](https://instinct.docs.amd.com/projects/system-acceptance/en/latest/gpus/mi210.html)

## 研究问题

1. **计数器是否足以区分访问模式？** 固定请求规模后，地址步长、基址偏移和地址集合改变时，逐实例 TCC 计数是否呈现稳定差别？计数器输出中的实例序列位置能否跨运行稳定对应？
2. **能否得到可重复的映射模型？** 在独立分配、不同 run 及合理工作集变化下，能否识别哪些地址模式倾向落到相同或不同的 TCC 资源？若无法获取物理地址，结论限定为虚拟分配条件下的经验映射，不声称恢复物理地址 hash。
3. **映射能否预测安全相关的干扰？** 在总访问量、工作时长和 CU 占用匹配后，两个不同进程访问“预测同一组”资源，是否比访问“预测不同组”更明显地改变探测端延迟？若成立，攻击端不读取 profiler，只用自己的计时信号能否在独立留出 run 上识别受控活动或普通 victim 状态？

## 已有实验：证据与边界

| 已有批次 | 结果 | 对提案的作用 |
|---|---|---|
| `tcc_counter_smoke_01` | MI210/ROCm 6.3.4 上，普通用户态成功采集 `TCC_REQ`、`TCC_BUSY`；每个计数器输出 32 个实例值。顺序读取的分布接近均匀。 | **计数器路径已打通**；均匀结果只是 sanity check，不是映射发现。 |
| `tcc_map_sweep_01` | 8 个独立 run、896 个模式记录；所测 7 种 stride 和 16 种 offset 没有形成可见 TCC 集中，`TCC_REQ` 有效实例数中位数约 31.913/32。 | 第一轮地址模式太宽、请求平均化明显；说明不能仅靠盲目扩大扫描。 |
| `tcc_map_calibration_01` | 8 个独立 run、1,232 个 dispatch；三个计数器预检均返回 32 个值。`TCC_REQ−TCC_READ` 固定多 256，匹配输出 partial 写活动；read/control 总差通常多约 56，且高 stride 的实例差值出现负数，跨 run offset 向量方向不稳定。 | 采集可靠，但旧的两个 kernel 控制设计不够匹配；**没有找到稳定 TCC 映射**。下一批须先修正基线。 |
| `tcc_map_calibration_02` | 8 个独立 run、1,232 个 dispatch；同一 kernel 的 read-control 总差在 616 对中有 612 对精确等于预期地址数，其余误差仅 −1 或 +2。校正后的输入读向量有效实例数从 32.00/32 降至 28.55/32；offset 向量跨 run 余弦中位数为 0。 | **校准基线明显改善，但未发现稳定 offset 选择性或地址 hash**。control 的固定活动本身集中在约 3.92/32 个有效实例，解释了旧版 raw read 向量看起来偏斜。详见 [calibration 02 分析](../tcc_map_calibration_02_analysis.md)。 |
| `tcc_feasibility_01` | 4 个独立 run、576 个 dispatch；固定 4,096 次读取，在两个 allocation 中重复。read-control 总差每组精确为 4,096；重复向量余弦中位数 0.988，跨 run ordinal 余弦 0.996。 | **观测链路和 ordinal 重复性通过；地址路由选择性未通过**。模式间 profile L1 中位数 0.0547，与重复噪声相同；有效实例数 31.71–31.96/32。详见 [分析](../tcc_feasibility_01_analysis.md)。 |
| `tcc_single_line_01` | 4 个独立 run、1,024 个 dispatch。每个 dispatch 让 65,536 个 lane 广播读取同一地址；同一 allocation 的 32 个 256 B 候选偏移在 8/8 个 allocation 中得到 32 个不同的主导 profiler ordinal。两次重复的主导 ordinal 配对一致率 239/256（93.4%）。 | **单地址级逐实例选择性初步通过**，说明此前聚合工作集把信号平均掉可能是失败原因。但相同相对偏移跨两个 allocation 仅 50% ordinal 一致、跨 run 仅 41.7%；ordinal 仍不是已验证的物理 TCC ID。没有证明 hash、争用或信道。详见[分析](../tcc_single_line_01_analysis.md)。 |
| `tcc_address_bits_01` | 4 个独立 run、2,304 个 dispatch；每 allocation 8 个 residue，分别翻 bit13–20。bit16–20 在 126–128/128 个嵌套配对中改变 dominant ordinal，profile L1 中位数均为 2.0；bit13–15 的差异与重复噪声相当。bit20 有 121/128 个配对呈 ordinal XOR4。翻位前后总 `TCC_READ` 差值中位数为 0、范围 −2 到 +2。 | **高位地址影响 counter profile 的强正面可行性证据**，但仅 4 个独立 run、8 个低位 residue，且 profiler ordinal 尚未映射到物理 TCC ID。`TCC_REQ` 与 `TCC_READ` 差值完全相同，不是独立佐证。需新 run、完整 32 个 residue 复现 XOR4。详见[分析](../tcc_address_bits_01_analysis.md)。 |
| `tcc_address_bits_02` | 8 个新独立 run、6,144 个 dispatch、完整 32 个 residue；bit20 目标、bit13 负对照。bit20 在 1,024/1,024 个嵌套配对中改变 dominant ordinal，955/1,024 呈 XOR4，且每个 run 均复现；bit13 仅 61/1,024 改变、profile 距离接近重复噪声。翻位前后总 `TCC_READ` 差值范围 −2 到 +2。 | **bit20 的相对 ordinal 变换已独立复现**；这是 MI210 地址高位影响实例 profile 的强证据，但不是物理 hash 恢复。跨 allocation 的绝对 ordinal 仍非完全稳定。详见[分析](../tcc_address_bits_02_analysis.md)。 |
| 传输信道支线：`granularity_rate_sweep_01` | 已有提案记录：同组跨 GPU、合作式 H2D 粒度编码在 8 bit/s 测试档 8 个独立测试 run 为零 BER；10 bit/s 误码约 18%，跨组与 sham 接近随机。 | 证明这台机器上存在可测的传输时序信号，但它是主动编码的传输信道，**不证明 TCC 映射、TCC 争用或非合作 victim 泄漏**，也不足以单独回应“只是迁移 NVIDIA”。 |

因此，当前最扎实的正面结果已推进到“单地址 profile 对偏移敏感，bit16–20 会在 allocation 内重排逐实例计数，且 bit20 的 XOR4 相对变换已在新 run 和完整 residue 范围复现”。它仍未证明 ordinal 等于物理 TCC ID、已恢复完整 hash、跨 allocation 的绝对映射可预测，或 TCC 选择性争用/攻击成立。

## 方法与阶段门

### 阶段 1：修正计数器校准（已完成）

Calibration 02 已让 read 与 control 共用同一个 `tcc_cal_probe` kernel 代码对象和 launch 配置，仅用运行时参数决定是否执行输入 load。616 个配对中 612 对的 `TCC_READ` 总差精确等于输入地址数，其余仅差 −1 或 +2；但逐实例差值仍有少量负值，且 base-offset 向量没有跨 run 稳定方向。完整解释见 [实验分析](../tcc_map_calibration_02_analysis.md)。

**阶段结论：** 总量控制基本通过；地址映射识别尚未通过。raw `TCC_READ` 集中度随 stride 下降主要来自 control-path 固定活动；校正后所测输入流仍覆盖大多数实例。因此不进入争用攻击，也不重复相同宽扫描。

### 阶段 2：窄化并检验地址路由假设

可行性侦察 01 的聚合模式未能显示选择性；[tcc_single_line_01](../tcc_single_line_01_analysis.md) 与 [tcc_address_bits_01](../tcc_address_bits_01_analysis.md) 观察到 allocation 内单地址 profile 随偏移及 bit16–20 明显变化。随后 [tcc_address_bits_02](../tcc_address_bits_02_analysis.md) 在 8 个新 run、完整 32 个 residue 中复现 bit20 的 XOR4 相对 ordinal 变换，并验证 bit13 负对照接近噪声。下一步按 [tcc_address_bits_03](../tcc_address_bits_03_protocol.md) 补齐 bit16–19 的完整 residue 映射；地址是 GPU 虚拟地址，页面放置和 profiler ordinal 语义仍是解释限制。

**通过条件：** bit20 的 profile 重排/XOR4 已通过独立复现；下一门槛是 bit16–19 的完整 residue 变换能否跨 run 复现，再核验 ordinal 到硬件 TCC 实例的对应关系。即使都通过，也只得到经验映射模型，不等于恢复完整 channel hash。

### 阶段 3：跨进程选择性争用

只在阶段 2 通过后开展。两个不同进程同卡运行，比较阶段 2 预测的“重叠”与“分离”地址模式。固定读请求总量、kernel 数量、执行时长和占用；加入 compute-only、流量匹配但地址模式不同、sham，以及空闲基线。以完整 run 为独立单位，按 run 划分训练/测试；报告延迟差、效应区间、误报和漏报。Profiler 只用于归因，不进入 timing-only 解码器。

**通过条件：** 重叠组的计时干扰在独立 run 上稳定强于分离组，且 sham、compute-only、总带宽、HBM 与时钟变化不足以解释该差异。

### 阶段 4：有限安全演示

若阶段 3 通过，再用合作式 bit 编码验证 timing-only 信号，并另设非合作 victim 工作负载评估能否推断粗粒度活动/阶段。二者分别报告：合作 covert channel 不等于真实 victim side channel。按完整 run 留出测试，报告 BER、有效 bit rate、误报/漏报及跨分配稳定性；不把相关窗口数当独立样本。

## 相关工作与新意边界

GPU 共享缓存、地址映射和信道并非新概念：早期工作已在 NVIDIA GPU 上逆向 block placement 并构造 L1/L2 covert channel；`Spy in the GPU-box` 研究了 NVIDIA 多 GPU 系统中的远端 L2 争用。GPU TLB indexing 也已有逆向与通道研究。AMD 的 `The MALL is Open` 使用 pointer-chasing 研究 MI300 系列及 MI250X（CDNA 2）的缓存/延迟特征，但不是 MI210 TCC 地址 hash 或安全攻击研究。[Covert Channels on GPGPUs](https://www.cs.ucr.edu/~nael/pubs/cal17.pdf)；[Spy in the GPU-box](https://arxiv.org/abs/2203.15981)；[The MALL is Open DOI](https://doi.org/10.1145/3731599.3767487)

初步文献检索尚未找到直接针对 **MI210 上 TCC 地址路由逆向并验证跨进程选择性泄漏** 的公开工作；这只是目前检索范围内的观察，不能写成“首个”或“无人做过”。正式主张新颖性前，还要系统查 ACM/IEEE/USENIX/NDSS/EuroSys/HPCA 及学位论文，并核对 AMD GPU cache/TLB/channel 相关论文的平台型号与代码路径。

因此，可能的论文贡献应是组合性的、证据驱动的：

1. 给出 MI210/CDNA 2 上可复现的 TCC 路由测量方法，并说明虚拟地址、页分配和计数器限制。
2. 证明或否定地址模式预测的 TCC 分布能否预测跨进程干扰，补上“架构测量→安全后果”的因果证据链。
3. 若安全演示成立，量化 profiler 不可用时的 timing-only 可观察性；若不成立，给出当前 AMD 用户态接口/隔离条件下未观察到 TCC 选择性泄漏的边界结果。

单纯报告“MI210 上也能做 NVIDIA 式 covert channel”、单次计数热点或 counter 可读，均不足以构成核心新意。

## 可行性判断与关键风险

| 项目 | 判断 | 依据/应对 |
|---|---|---|
| 平台与观测工具 | **高** | 4× MI210 可用；`rocprofv3` 已成功采集 32 个 TCC 实例值，calibration 02 的 1,232 个 dispatch 全部完成。 |
| 单地址及 bit20 profile 规律 | **强正面，已独立复现** | address_bits 02 的 8 个独立 run 中，bit20 变化 1,024/1,024 配对的 dominant ordinal，955/1,024 呈 XOR4；bit13 对照近噪声。 |
| bit16–19 映射与物理 hash 恢复 | **尚未确定，最大科学不确定性** | bit16–19 只在 address_bits 01 的稀疏 residue 中筛查过；ordinal 与物理 TCC ID、物理页放置的关系未知。下一步全 residue 扫描，再决定是否可建立泛化模型。 |
| 选择性争用和攻击转化 | **中/条件性** | 已有同卡/传输时序可测经验，但 TCC 因果尚未建立；必须用“映射预测重叠 vs 分离”及负对照区分全局带宽、CU、HBM 和时钟因素。 |
| 论文新意 | **有潜力，尚未兑现** | AMD 架构差异本身不是贡献；必须得到 MI210 特定路由证据及其安全含义。最终文献核对前不做优先权断言。 |

### 最大风险及止损

最关键风险是 ordinal 是否能对应稳定的物理路由，以及地址高位/页放置能否解释跨 allocation 漂移。single_line 01 已解决“是否能看到单地址差异”这一阶段门，但没有恢复 hash。下一步先执行 [address_bits_01](../tcc_address_bits_01_protocol.md)；如果高位效应无法跨 allocation/run 重复，就停止追求可预测的完整 hash，评估是否转向可重复的 allocation 内映射或回到 DMA 支线，不把当前结果包装成 TCC 攻击。

## 当前汇报可用的结论

> 我们已经确认 MI210 上可采集 32 个 TCC 逐实例计数器。单地址扫描显示 allocation 内 profile 随偏移变化；高位扫描发现 bit16–20 会改变 profile。随后用 8 个新独立 run、完整 32 个 256 B residue 复现 bit20：1,024 个嵌套配对全部改变 dominant ordinal，其中 955 个呈 XOR4；bit13 负对照接近重复噪声，翻转前后总 `TCC_READ` 数基本不变。这是地址高位影响 MI210 实例 profile 的强正面结果，但 ordinal 尚未对应物理 TCC ID，也没有做出争用或信道。下一步补齐 bit16–19 的完整映射；若规律稳定，再进入预选地址对的双进程争用验证。

## 参考资料

- AMD, [CDNA 2 Architecture White Paper](https://www.amd.com/content/dam/amd/en/documents/instinct-business-docs/white-papers/amd-cdna2-white-paper.pdf).
- AMD ROCm, [L2 cache (TCC), ROCm Compute Profiler 6.3.1](https://rocm.docs.amd.com/projects/rocprofiler-compute/en/docs-6.3.1/conceptual/l2-cache.html).
- AMD ROCm, [MI200 performance counters](https://rocm.docs.amd.com/en/docs-6.0.0/conceptual/gpu-arch/mi200-performance-counters.html).
- AMD, [MI210 Customer Acceptance Guide](https://instinct.docs.amd.com/projects/system-acceptance/en/latest/gpus/mi210.html).
- Naghibijouybari and Abu-Ghazaleh, [Covert Channels on GPGPUs](https://www.cs.ucr.edu/~nael/pubs/cal17.pdf), 2017.
- Dutta et al., [Spy in the GPU-box](https://arxiv.org/abs/2203.15981), ISCA 2023.
- Tee, [The MALL is Open](https://doi.org/10.1145/3731599.3767487), SC Workshops 2025.
