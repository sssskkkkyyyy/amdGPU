# 从 MI210 TCC 地址组到跨进程选择性争用

**提案讨论稿｜2026 年 12 月 10 日**

## 摘要

本研究考察 AMD CDNA 2 MI210 上，GPU 地址模式是否会影响 L2/TCC 请求的分布，以及这种分布能否造成另一个进程可测量的选择性干扰。研究先用 AMD 的逐实例 TCC 性能计数器观察路由，再以独立进程的计时结果检验地址组之间的竞争，最后才评估不读取计数器、使用私有显存时是否还能推断受害进程活动。

目前已有两类积极证据：一是 bit16–20 的翻转能以较高的留出 run 准确率预测 dominant profiler ordinal 的变化；二是在共享 HIP IPC allocation 的双进程实验中，计数器校准为“同组”的读请求造成的探测延迟明显高于“异组”请求。它们支持继续验证机制，但还没有证明恢复了物理 TCC hash，也没有形成私有内存侧信道或隐蔽信道。下一阶段应首先做反向角色验证，再做计数器盲测和私有 allocation 泛化；如果信号不能跨过这两道门槛，就停止把该方向表述为 TCC 攻击。

## 研究问题与假设

MI210/CDNA 2 的公开资料描述了 32 个 L2/TCC channel、256 B 地址交错和地址 hash 路由，但没有公开 MI210 完整的地址映射函数。这里研究的核心不是“GPU 是否有共享缓存”，而是：**MI210 上可控的地址变化能否影响 TCC 请求分布；通过这种分布形成的竞争，能否在不同进程和不共享显存时留下稳定的 timing 信号？**

- **H1：地址变化假设。** 在固定 kernel 和请求数时，特定 GPU 地址位翻转会稳定改变 TCC 逐实例计数中的主导 ordinal。
- **H2：选择性争用假设。** 两个进程访问计数器判定为同组的地址集，比访问异组地址集造成更大的探测端延迟；这种差异随 probe/victim 角色互换仍然成立。
- **H3：安全可观察性假设。** 不使用在线 TCC 计数器、且 probe 与 victim 使用独立私有 allocation 时，冻结的地址选择策略和 timing-only 解码仍能区分受害者活动状态。

H1 已有较强的 ordinal 级证据，H2 得到初步支持但尚需排除特定地址组和调度解释，H3 尚未测试。成功验证 H1 或 H2 不自动代表 H3 成立。

## 已有实验结果

独立统计单位以完整 run 为准。地址配对、kernel dispatch、计时样本和 slot 都是 run 内的重复观测，不能当作独立样本扩大显著性。

| 阶段/批次 | 主要结果 | 目前能支持的结论 |
|---|---|---|
| 计数器 smoke、`tcc_map_sweep_01` | MI210 上可采集 TCC 逐实例计数，每项有 32 个 ordinal。初始 8-run 宽扫描的有效实例数中位数约 31.913/32，未见明显集中。 | 计数器路径可用；宽工作集容易平均化地址差异，不能据此推断映射。 |
| `tcc_map_calibration_01/02` | calibration 02 的 1,232 个 dispatch 中，616 个 read/control 配对有 612 对的总 `TCC_READ` 差精确等于输入地址数，其余误差为 −1 或 +2；校正后输入读流仍覆盖多数实例，offset 方向未跨 run 稳定。 | 计量控制得到改善，但这组实验本身没有发现稳定的 offset 映射。`TCC_REQ` 与 `TCC_READ` 的差值一致，不能算两份独立证据。 |
| `tcc_feasibility_01` | 4 个 run、576 个 dispatch；重复向量余弦中位数 0.988，跨 run ordinal 余弦 0.996；模式间 profile L1 中位数 0.0547，与重复噪声相当；有效实例数 31.71–31.96/32。 | 计数器重复性良好，但这批聚合地址模式没有显示足够的路由选择性。 |
| `tcc_single_line_01` | 单地址扫描中，同 allocation 的 32 个 256 B 候选偏移在 8/8 个 allocation 里产生 32 个不同的 dominant ordinal；重复配对一致率 93.4%。相同相对偏移跨 allocation 的 ordinal 一致率只有 50%，跨 run 为 41.7%。 | 单地址 profile 对偏移敏感；绝对 ordinal 标签跨 allocation 不稳定。ordinal 仍不是已验证的物理 TCC ID。 |
| `tcc_address_bits_01/02` | bit16–20 显著改变 dominant ordinal。独立的 address_bits_02 有 8 个 run、完整 32 个 residue；bit20 在 1,024/1,024 个嵌套配对中改变 dominant ordinal，其中 955/1,024 呈 XOR4；bit13 负对照仅 61/1,024 改变且接近重复噪声。总 `TCC_READ` 基本不变。 | 高位变化主要重新分配逐实例计数，而非明显改变总请求数；bit20 的相对 ordinal 变换已在新 run 复现。 |
| `tcc_address_bits_03` | 8 个 run、14,336 个 dispatch、每 run 两个 2 MiB 对齐 allocation、完整 32-residue scan。bit16–20 的条件映射留一 run dominant-ordinal 准确率中位数为 93.8%–95.3%（各 bit 留出范围约 89.1%–98.4%）；五个映射构成双射、involution、彼此交换的 32 态结构。 | 这是目前最强的地址映射结果，但只预测最大计数 ordinal。映射 profile 后的中位 L1 距离仍为 0.70、余弦约 0.775，第二大 ordinal 准确率仅约 2%–5%；尚未恢复完整 TCC 路由。 |
| `tcc_probe_01` | 136 个计划 run 的摘要显示，另一进程活动时所有 32×32 probe/victim 偏移组合都出现约 +128 至 +177 µs 的普遍延迟差；sham 接近零。单一 probe 偏移没有清晰优势。归档尾部截断，部分原始数据无法复核。 | 支持同卡活动可被计时观察，但没有显示 offset 特异性；不能将普遍变慢解释成 TCC 碰撞。 |
| `tcc_contention_pilot_02` | 6 个独立 run、24 个 timing trials。每 run 32/32 个基准 residue 得到不同 dominant ordinal，18/18 目标组校准通过；目标 `TCC_READ` dominant share 为 99.56%–99.58%。共享 IPC allocation 中，同组、异组、compute、sham 的 run 级 active-minus-idle 探测延迟中位数分别为 **33,264.846、7,305.918、79.399、−0.120 µs**。同组减异组在 6/6 run 为正，中位差 **25,956.525 µs**，范围 25,703.056–26,792.249 µs。 | MI210 上获得了明确的机制可行性信号：计数器引导的地址组与更大跨进程干扰相关。但 probe/victim 显式共享 IPC allocation，使用 profiler 选择地址标签，尚非私有内存攻击。异组请求仍造成显著变慢。 |
| 传输信道支线 `granularity_rate_sweep_01` | 既有实验记录中，合作式 H2D 粒度编码在 8 bit/s 档的 8 个独立 run 为零 BER；10 bit/s 档误码约 18%，跨组与 sham 接近随机。 | 是 DMA 传输时序信号的旁支结果，不证明 TCC 地址映射或非合作 victim 泄漏，不作为本提案核心贡献。 |

### Pilot 02 的解释边界

Pilot 02 每个活动 slot 发出约 288–304 个 victim kernel，空闲 slot 没有 victim kernel；同组与异组的 kernel 数基本匹配。这个控制降低了“只是工作量不同”的可能性，但还不能单独证明差异来自 L2/TCC service time：探测指标是包围 kernel launch 的 HIP event 时间，可能包含 dispatch、queue 等待和 kernel 执行时间。事件数量也随延迟变化：同组活动时约 100 个 probe 样本/run，空闲时约 1,560 个；因此不能用嵌套样本计算独立性。

本批六个 run 的 bootstrap 区间只能作为描述性范围，不能替代更多独立 run。另一个需要关注的信号是 allocation 漂移：run 02–06 的 residue→ordinal 基线映射一致，run 01 与其相差一个冻结的 bit-19 ordinal 变换。所有相关指针视图均为 2 MiB 对齐，但这不证明物理地址或页面放置相同。计数器 ordinal 也尚未被映射到硬件物理 TCC 编号。

## 研究方案与阶段门

### 阶段 A：反向角色验证（下一步）

在新鲜的共享 IPC allocation 上反转 pilot 02 的角色：probe 固定为 ordinal 1，比较 victim 访问 ordinal 1（同组）与 ordinal 0（异组）。保留同等 kernel 数、工作时长、访问数、launch 配置和随机化 slot 次序；保留 compute-only、sham、空闲控制。重新采集 profiler 计数仅用于确认地址组标签。建议至少 8 个完整独立 run，冻结分析脚本和主要指标。

实现方案同时包含正向与反向两种 probe 组，每个方向都有 same/different、compute、sham 条件；运行步骤和完成判据见 [role-reversal 01 protocol](../tcc_contention_role_reversal_01_protocol.md)。

主要指标为每个 run 的 `same − different` active-minus-idle 延迟差；同时记录 HIP event 延迟、trial host wall time、victim kernel 数、地址组计数器校准和进程指针视图。预先约定可行性筛查条件：两种角色方向的同组减异组差各自至少 7/8 个 run 为正，且其中位数高于各自 compute/sham 对照差；这只是筛查标准，不是统计显著性结论。若差异只跟 ordinal 0 或某种 probe/victim 配置走，不随“同组关系”互换，则 H2 不通过。

### 阶段 B：计数器盲测与地址组泛化

生成全新的独立私有 allocation。先冻结 address_bits_03 映射和只依赖攻击进程可见信息的选址规则；新批次中不得用 TCC counter 选取 timing 目标或调参。计时结束后才允许采集计数器作盲测标签，检验预先预测的同组/异组是否成立。以完整 allocation/run 留出，报告预测准确率和 run-level 变化，不允许按窗口随机拆分训练集和测试集。

阶段 B 的关键问题是 allocation 会造成 ordinal 基线重标记。地址模型必须说明如何在不知道在线 counter 的情况下找到目标组；若模型仅在每次 allocation 都先靠 profiler 校准才有效，就不能称为攻击者可用策略。建议先用一小批独立 allocation 做明确的 go/no-go：冻结选址至少能稳定区分候选组，并且 timing 差异在计数器盲测期间仍存在。失败时停止扩展 covert-channel 编码，回到地址模型的泛化问题。

### 阶段 C：私有显存 timing-only 安全验证

只有阶段 A、B 均通过后，再让两个进程使用彼此独立的 HIP allocation，不通过 IPC 共享显存。先做非合作 victim 的二分类活动检测：victim 执行真实或代表性 GPU 工作负载，spy 只使用自身计时；训练与测试按完整 run/工作负载留出，报告 ROC/AUC、TPR/FPR、误报漏报及不同工作负载下的稳定性。counter 仅在实验完成后用于解释结果。

如果活动检测成立，再独立开展合作式二进制传输，报告 BER、净 bit rate、时序参数和跨 run/跨 allocation 泛化。侧信道活动检测与合作 covert channel 是两项不同结果，不能互相替代。信道速率不预设目标；先证明泄漏稳定存在，再讨论编码效率。

## 相关工作与预期贡献

GPU cache covert channel 已在 NVIDIA GPU 上被系统研究。Naghibijouybari 等在 MICRO 2017 研究 GPU 共驻留、调度和缓存/执行单元争用，并在三种 NVIDIA GPU 上报告超过 4 Mbps 的无误码带宽；更早工作也展示了 GPU L1/L2 cache channel。Dutta 等的 *Spy in the GPU-box* 研究 NVIDIA 多 GPU 系统，通过跨 GPU L2 争用实现 covert/side channel。它们证明 GPU 共享资源可形成信道，但实验架构、资源映射与我们 MI210 的 TCC 路由并不相同。

AMD 侧，*The MALL is Open* 分析 MI300A、MI300X 和 MI250X 的缓存/延迟层次；它包含 CDNA 2 的 MI250X，但研究问题不是 MI210 TCC 地址映射或跨进程安全攻击。AMD ROCm 文档明确给出 MI100/MI2XX 的 32 个 L2 channel、256 B interleaving 和 hash 分发机制，MI200 文档公开逐实例 TCC 指标。这些资料提供了架构动机和可观测接口，不等于公开了实际 hash 或安全影响。

因此，AMD 独特性不能只靠“把 NVIDIA 实验搬到 MI210”。本项目可成立的贡献应是：

1. 在 CDNA 2 MI210 上刻画地址位到 TCC profiler ordinal 的可重复变换及其 allocation 依赖，清楚区分 ordinal 模型和物理 hash。
2. 用地址组预测去解释跨进程干扰，完成“AMD 路由观测 → 竞争差异 → counter-blind 私有显存可观察性”的因果验证。
3. 若攻击假设失败，给出边界明确的负结果：已测的 MI210/ROCm 配置中，counter 引导的共享 allocation 争用不能泛化为私有 allocation timing 泄漏。

目前只能说在已查阅的公开文献中未找到直接针对 MI210 的同类实验；正式声称“首个”前，仍须系统检索安全、体系结构、GPU 微基准和学位论文数据库，并核验每篇工作的 GPU 型号、进程边界、是否共享内存及计数器依赖。

## 可行性、风险和止损

| 关键问题 | 当前判断 | 处理方式 |
|---|---|---|
| MI210 上能否测到逐实例 TCC 计数 | 已具备 | 保留每批计数器预检、read/control 校准和原始 profile。 |
| 地址高位是否影响 profile | 强正面，但只到 dominant ordinal | 后续模型按完整 run 留出；不把 ordinal 直接写作物理 TCC 编号。 |
| 同组是否比异组造成更大干扰 | pilot 02 初步支持，n=6 | 角色互换；匹配工作量；增加独立 run；区分 event 时间与 host 时间。 |
| 是否真是 TCC 而非排队/调度 | 未完全隔离 | 角色反转和 matched controls；若需进一步归因，再加不同 working set/并发时序控制。 |
| 是否能成为真实安全泄漏 | 未知，是最大风险 | 阶段 B 禁止在线 counter 选址，阶段 C 使用独立私有 allocation；任一失败即不宣称攻击成立。 |
| 新颖性是否足够 | 有 AMD 特定研究问题，但未兑现 | 贡献聚焦 MI210 路由结构与安全后果，不以“移植成功”作为创新；完成正式文献审查后再界定优先权。 |

**整体可行性判断：** 机制研究可行性较高，地址位对 dominant ordinal 的影响有跨 run 数据支持；从机制走到真实攻击的可行性仍不确定。最关键且成本合理的验证是角色反转，其次是计数器盲测的私有 allocation 泛化。研究不需要先恢复完整物理 hash 才能推进，但在 counter-blind 验证通过前，不能声称已得到攻击者可用的 TCC 信道。

## 本次提案的核心结论

> 我们在 MI210 上观察到 bit16–20 的地址变化会以可重复方式重排 TCC profiler 的主导实例 ordinal；在共享 IPC 显存的双进程 pilot 中，计数器校准为同组的读地址比异组地址造成更大的探测延迟。这个结果说明 AMD CDNA 2 的 TCC 路由值得继续做安全验证，但还不是物理 hash 逆向，也不是隐蔽信道。下一步先反转 probe/victim 地址组，确认干扰跟随“同组关系”；若通过，再测试不读计数器、使用私有显存时地址预测和 timing-only 泄漏能否泛化。

## 参考资料

- AMD, [CDNA 2 Architecture White Paper](https://www.amd.com/content/dam/amd/en/documents/instinct-business-docs/white-papers/amd-cdna2-white-paper.pdf).
- AMD ROCm, [L2 cache (TCC), ROCm Compute Profiler](https://rocm.docs.amd.com/projects/rocprofiler-compute/en/docs-6.3.1/conceptual/l2-cache.html).
- AMD ROCm, [MI200 performance counters](https://rocm.docs.amd.com/en/docs-6.0.0/conceptual/gpu-arch/mi200-performance-counters.html).
- AMD, [MI210 system acceptance guide](https://instinct.docs.amd.com/projects/system-acceptance/en/latest/gpus/mi210.html).
- H. Naghibijouybari and N. Abu-Ghazaleh, [Covert Channels on GPGPUs](https://doi.org/10.1109/LCA.2016.2590549), IEEE Computer Architecture Letters, 2016.
- H. Naghibijouybari, K. N. Khasawneh, and N. Abu-Ghazaleh, [Constructing and Characterizing Covert Channels on GPGPUs](https://doi.org/10.1145/3123939.3124538), MICRO, 2017.
- S. B. Dutta et al., [Spy in the GPU-box: Covert and Side Channel Attacks on Multi-GPU Systems](https://doi.org/10.1145/3579371.3589080), ISCA, 2023.
- Y. Tee et al., [The MALL is Open: Exploring Shared Caches and Latency in AMD CDNA™ 3 GPUs](https://doi.org/10.1145/3731599.3767487), SC Workshops, 2025.

## 仓库内的结果明细

- [MI210 TCC 地址位映射 03 分析](../tcc_address_bits_03_analysis.md)
- [MI210 TCC contention pilot 02 分析](../tcc_contention_pilot_02_analysis.md)
- [TCC probe 01 分析](../tcc_probe_01_analysis.md)
- [旧版 TCC 提案与实验历史表](amd_mi210_tcc_security_proposal.md)
