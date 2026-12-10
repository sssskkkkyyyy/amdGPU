# AMD MI210 TCC 微架构逆向与跨进程安全影响：三项近期验证

## 汇报摘要

本研究不把目标设为“把 NVIDIA 缓存信道搬到 AMD”。我们要回答一个 AMD MI210/CDNA 2 特定问题：公开资料说明 MI2xx 的 L2/TCC 具有 32 个实例、地址交错与 hash 路由，但未公开完整路由规则；我们已观测到 MI210 地址位翻转会系统性重排 TCC profiler 的主导实例 ordinal，在共享 allocation 双进程实验中观察到同组地址产生更强延迟，并在 11 个 read run 中观察到同账号另一进程的读活动与 device-level `TCC_BUSY` 增量强相关。pilot 阈值在 8 个新 run 的 256 个随机 active/idle slot 上零错误，展示了约 2 bit/s 的受控二进制活动信号。

现在有**架构逆向、共享 allocation 竞争和跨进程 device-counter 可见性的正面证据**。同 UID 的控制实验已形成低速二进制活动信号：pilot-only 阈值在 8 个新 read run 的 256 个 500 ms slot 上零错误，名义测量窗口速率为 2 bit/s。它还不是秘密依赖恢复或有跨用户威胁模型支撑的实用攻击。所有 run 仍有 ROCprofiler 关于缺少 `SYS_PERFMON`、计数可能不准确的警告。

## 背景与研究动机

MI210 是 CDNA 2 单 GCD Instinct GPU。AMD 的 MI200/ROCm 资料描述 32 个 TCC/L2 通道、128B L2 line、256B 地址交错以及 hash 路由；可用的 TCC 计数器包括按实例输出的 `TCC_READ`、`TCC_REQ`、`TCC_BUSY`。公开资料没有给出完整地址 hash，也没有说明 ROCprofiler device-counting 的权限边界和它对并发进程活动的可观察程度。

NVIDIA 上已有 GPU cache/多 GPU 信道工作，故“AMD 上复现一条信道”不足以构成创新。可检验的 AMD 特定贡献应是：测量 MI210 TCC 地址位到 profiler 实例的重排规律；量化 TCC 组间竞争如何影响同卡另一个进程；并确定该平台的设备级 TCC 计数器权限边界。只有最后两者的安全威胁模型被实验厘清后，才决定论文主线是计数器辅助的监听还是无需计数器的 timing side channel。

## 目前已经得到的数据

| 证据 | 已有结果 | 能支持什么 | 不能支持什么 |
|---|---|---|---|
| 普通用户 dispatch-counter smoke | fpga05 / MI210 / ROCm 6.3.4 下，普通用户运行 `rocprofv3` 成功采到 `TCC_REQ`、`TCC_BUSY`，各返回 32 个实例值 | 该账号/工具链可 profile 自己被测 kernel 的 TCC dispatch counters | 尚未审计 sampler 的 `CapEff`；不等于默认无额外 capability；更不等于能监听另一个进程 |
| device-counting 跨进程可见性（pilot 02 + confirmation 01） | 共 11 个 read + 11 个 sham run；11/11 read 的 `TCC_BUSY` 正增量 AUC=1.000，sham AUC 中位数 0.500、范围 0.355–0.711。pilot-only 阈值在 confirmation 的 8 个 read run 上将 256 个 active/idle slot 全部分类正确（观察到 0/256 错误，500 ms/symbol 对应名义 2 bit/s） | 无 Linux effective capabilities、但有 GPU 节点访问权的非 root sampler，可观察同账号另一个进程运行该读 kernel 的 device-wide 信号 | 所有 run 均有 `SYS_PERFMON` 锁定警告；sampler/victim 同 UID；未测试不同 workload、不同 UID、无 GPU 节点权限用户或 secret recovery。metadata run 02 中 dimension ID 7 查询状态成功但坐标全为 0，且每个 counter 的 32 条记录共用同一 record ID；逐实例编号尚未建立 |
| 地址位 16–20 映射（`tcc_address_bits_03`） | 8 个独立 run、16 个 allocation、14,336 个 dispatch。bit16–20 的 dominant ordinal 改变为 990–1,024/1,024 个嵌套配对；按基准 ordinal 条件化后，leave-one-run-out 中位准确率 93.8%–95.3%。bit13 负对照仅 5.6% 改变 | 地址位确实可重复重排 dominant profiler ordinal；结果呈现可检验的 32 态置换结构 | 不是物理 TCC 编号或完整 hash；五位模型不能解释完整 profile，第二分量预测准确率仅约 2%–5% |
| 地址位 6–12 映射（`tcc_low_address_bits_03`） | 8 个独立 run、16 个 allocation、8,192 个 dispatch。bit6 和 bit7 各有 23/512 对发生 ordinal 变化；bit8 的 XOR 11 在 8/8 run、16/16 run-allocation 组为主；bit12 的 XOR 4 出现在 484/512 对，且在 8/8 run、16/16 allocation 组为主。bit9–11 改变 profile，但无稳定单一 XOR 变换 | 低地址位影响 profiler ordinal 分布，并给出 bit8/12 的可复验映射假设 | 不是物理 TCC 编号或完整 hash；LOPO map 仅覆盖 9/32 基准 ordinal，嵌套地址对不是独立样本；不能从分类分数推断 32 态映射已恢复 |
| 同组/异组双进程竞争（`tcc_contention_role_reversal_01`） | 共享 HIP IPC allocation，8 个独立 run。forward 与 reverse 的 same-minus-different 延迟差在 8/8 run 为正，中位数分别 25,666.182 µs、25,665.854 µs；sham 与 compute controls 接近零 | 在 MI210 上有跨进程、与 profiler ordinal 组别相关的差分时延，且角色反转后复现 | 仍是共享 allocation 的机制实验；event latency 混有 queue/dispatch；不是私有显存信道或端到端攻击 |
| 独立 allocation counter-blind 实验代码 | `tcc_private_counterblind_01` 已准备：计时前/计时中不读 counter，probe/victim 各自 allocation，结束后再标注 ordinal | 已有下一步可直接运行的泛化实验 | 尚无运行结果 |

### 现阶段最稳妥的结论

我们已在 MI210 上观察到一个稳定的**dominant profiler ordinal 地址位变换结构**，在共享 IPC 显存的双进程机制测试中看到“预测同组”比“预测异组”产生更大 probe 延迟，并在 11 个 read run 中观察到同账号另一进程的读活动与 device-level `TCC_BUSY` 增量强相关。仅用 pilot 设定的阈值在 8 个新的 read run 上正确分类全部 slot。地址映射的第二分量仍未解释，ordinal 也没有与物理 TCC ID 对应；竞争仍须在独立 allocation 上复现，counter 监听也须推进到访问模式推断并检验不同 UID。这构成低速、受控的 counter-based 二进制信号 PoC；尚未恢复秘密数据，也未验证跨 UID 或其他 victim workload 下的安全威胁。

## 接下来并行收敛的三个研究问题

### 方向一：继续逆向低位地址映射

探索性扫描 `tcc_low_address_bits_03` 已完成：bit6/7 符合负对照；bit8 的 XOR-11 和 bit12 的 XOR-4 在独立 run 与两块 allocation 间重复。bit9–11 会明显改变 profiler profile，但简单 XOR 常数跨 run 不稳定。该批的 512 个地址配对/bit 是 run 内嵌套观测，推断单位仍为 8 个完整 run。输出 ordinal 只有部分覆盖（映射结构表覆盖 9/32 个基准 ordinal），没有与物理 TCC 编号对应，因此还不能称为恢复了 TCC hash。

**下一阶段门：**先用 32 个 128B 间隔 residue 对 bit12 做独立密集确认，继续使用 8 个完整 run、双 allocation；评估 XOR-4 份额和 ordinal 覆盖是否保持。之后冻结地址对，交给方向二做竞争泛化测试。完整结果和复现参数见[低位扫描 03 分析](../tcc_low_address_bits_03_analysis.md)。

### 方向二：把 TCC 竞争推进到私有显存

运行已经准备好的 `tcc_private_counterblind_01`。probe 与 victim 是不同进程、不同 allocation；计时前及计时期间冻结地址规则且禁用 counter profile，完成全部 timing 后才采集计数器作标签。8 个 allocation pairs，每对 8 个条件、16 个随机 0.5 秒 slot，名义计时 512 秒，另有 128 个事后 profile dispatch。

**阶段门：**事后计数器需确认所选组标签；forward/reverse 的同组减异组 timing contrast 至少 7/8 pair 为正，且大于 sham/compute。若组标签没泛化，原始 timing 仍可报告，但不能归因为同 TCC 竞争；若独立 allocation 下时延差消失，当前共享 IPC 结果只能作为机制效应，不能声称攻击者可用。

### 方向三：复核设备级 TCC 计数器能否观察另一进程

已完成 pilot 02（3 read + 3 sham）和独立 seed 的 confirmation 01（8 read + 8 sham）。spy 进程不发 GPU kernel，通过 ROCprofiler-SDK device counting service 每 100 ms 采样；另一个进程在随机 active/idle slot 中循环读自己的 64 MiB allocation。合并后 11/11 read run 的 `TCC_BUSY` 正增量 AUC 均为 1.000，11 个 sham AUC 中位数为 0.500、范围 0.355–0.711。仅用 pilot 02 的读活动和空闲数据设定固定阈值后，confirmation 01 的 8 个 read run 中 256/256 个 500 ms slot 均正确分类（0/256 符号错误，名义 2 bit/s）；8 个 sham run 均判为 idle。完整统计见 [confirmation 分析](../tcc_counter_visibility_confirm_01_analysis.md)。

ROCprofiler 文档把 dispatch counting 与 device counting 明确区分：前者按 dispatch 归因并串行化 kernel，后者提供设备时间窗口计数。之前的 smoke 和竞争实验没有在 victim 活动期间同时读取设备级计数器。本测试才对应“攻击者通过 TCC counter 监听另一进程”。

**当前结论：**sampler 为非 root、`CapEff=0`，但属于 `video` 组并可读写 `/dev/kfd` 和 render nodes。复现证据支持“拥有 GPU 设备访问权限的普通账户可以从 device-level TCC counter 观察到同账号另一进程的特定 GPU 读活动”，并通过 active/idle 调制传递低速二进制信号。device counting 是 GPU 范围时间窗计数，不是进程归属计数；所有 22 个 run 都出现缺少 `SYS_PERFMON`、计数可能不准确的警告。不同 UID、其他 victim 工作负载和没有 GPU 节点访问权的账户仍未测试。

**下一阶段门：**停止重复相同的 read/idle 检测。metadata run 02 已确认 32 个值、维度 extent 32，但 descriptor ID 7 查询状态成功仍全部返回 0，且每个 counter 的 32 个值共用同一 record ID。修订版采集器进一步同时探测 dimension ID 0，以核对 SDK 6.3.x API 文档的限制说明；若两种 query 都无效，再用固定地址模式评估匿名序列位置是否稳定。若能获得获准使用 GPU 的第二个账号，可并行用不同 UID 复现 active/idle 解码。编号/顺序校验后，让 victim 在总读量和 dispatch 数匹配的两种访问模式之间随机选择，sampler 观察 32-record counter vector，使用独立训练 runs 冻结分类器，在 held-out runs/sham 上报告 run-level accuracy、BER 和 bit rate。不同 UID 结果与当前同 UID 结果要分别报告。

## 三项实验的建议运行顺序

1. 对 bit12 做密集、预先限定的确认（32 个 128B 间隔 residue、8 个完整 run、双 allocation），验证 XOR-4 关系与 ordinal 覆盖。
2. 用通过确认的地址对运行独立 allocation counter-blind 竞争，判断共享 allocation 的效应是否泛化到私有显存。这是 timing-only 威胁模型的关键阶段门。
3. 不再重复 read/idle counter 检测。获得获准的第二个 GPU 账号后，再测不同 UID；逐记录编号确立后，转向总工作量匹配的访问模式盲分类。
4. 保留 bit9–11 的不稳定变化作为后续建模问题，不将其与 bit8/12 的稳定 ordinal 关系混为同一简单映射。

三批实验都应在 fpga05、同一 ROCm/driver 环境、无其他 profiler campaign 并发的状态下运行。完成依据统一采用 run-level `complete.json` 与 `.tar.gz` archive；把完整归档发回分析，不把 slot/sample 当作独立重复。

## 可行性和主要风险

- **低位映射：已证明 ordinal 级别存在稳定低位效应，完整逆向仍未完成。** bit8/12 是当前最强候选；bit9–11 暗示多位/多分量或其他映射效应，但当前结果不足以确定机制。主要限制是基准 ordinal 覆盖窄，需用密集 residue 扩大覆盖并避免把 ordinal 当物理 TCC ID。
- **私有 allocation 竞争：可行性中等。** 共享 IPC 实验效应稳定，现有 blind 实验将直接检验 allocation 泛化。最大风险是 profiler ordinal 对每次 allocation 重标号，冻结规则因此失效。
- **用户态 counter listener：粗粒度活动检测已稳定复现，攻击性尚待验证。** `TCC_BUSY` 在 11/11 read run 的 AUC 为 1，pilot-only 固定阈值在 8 个 confirmation read run 上分类准确率为 100%；sham 结果接近随机。有效 capability 为零，但账户拥有 `video` 组/GPU 节点访问权。当前结果还只是约 2 bit/s 的粗粒度活动信号；研究贡献需推进到等工作量访问模式推断，并明确同 UID、`SYS_PERFMON` 警告和 device-wide 聚合的边界。

## 对老师汇报时的主张边界

可以说：**“我们在 MI210 上已发现可重复的 TCC profiler ordinal 地址位重排和共享 allocation 下跨进程选择性竞争。device-level `TCC_BUSY` 在 11 个独立 read run 中都区分了同账号另一进程的 GPU 读活动与空闲；仅由 pilot 设定的阈值也正确分类了 8 个新 run 的所有 slot。采样账户没有 Linux effective capabilities，但有 GPU 设备访问权限，且 ROCprofiler 有 `SYS_PERFMON` 精度警告。归档中的实例坐标目前均显示为 0，因此我们先修复并校验记录编号，再测试等工作量访问模式推断。”**

目前不应说已逆向完整 TCC hash、已识别物理 TCC 通道、已做出私有显存 timing 侧信道、已恢复秘密数据，或没有 GPU 设备访问权限的任意普通用户都能监听其他进程。当前只验证了同 UID、具备 GPU 节点访问权条件下的低速活动信号；跨 UID 和真实 victim 信息推断仍待验证。

## 参考资料

- AMD, [CDNA 2 Architecture White Paper](https://www.amd.com/content/dam/amd/en/documents/instinct-business-docs/white-papers/amd-cdna2-white-paper.pdf).
- AMD ROCm, [L2 cache / TCC architecture notes](https://rocm.docs.amd.com/projects/rocprofiler-compute/en/docs-6.3.1/conceptual/l2-cache.html).
- AMD ROCm, [MI200 performance counters](https://rocm.docs.amd.com/en/docs-6.0.0/conceptual/gpu-arch/mi200-performance-counters.html).
- AMD ROCm, [ROCprofiler-SDK counter collection services, ROCm 6.3.2](https://rocm.docs.amd.com/projects/rocprofiler-sdk/en/docs-6.3.2/api-reference/counter_collection_services.html).
- H. Naghibijouybari et al., [Constructing and Characterizing Covert Channels on GPGPUs](https://doi.org/10.1145/3123939.3124538), MICRO 2017.
- S. B. Dutta et al., [Spy in the GPU-box: Covert and Side Channel Attacks on Multi-GPU Systems](https://doi.org/10.1145/3579371.3589080), ISCA 2023.
- Y. Tee et al., [The MALL is Open: Exploring Shared Caches and Latency in AMD CDNA GPUs](https://doi.org/10.1145/3731599.3767487), SC Workshops 2025.

## 仓库内实验记录

- [bit16–20 映射分析](../tcc_address_bits_03_analysis.md)
- [bit6–12 低位扫描 03 分析](../tcc_low_address_bits_03_analysis.md)
- [低位映射 protocol](../tcc_low_address_bits_01_protocol.md)
- [共享 allocation role-reversal 分析](../tcc_contention_role_reversal_01_analysis.md)
- [私有 allocation counter-blind protocol](../tcc_private_counterblind_01_protocol.md)
- [用户态跨进程 counter visibility protocol](../tcc_counter_visibility_01_protocol.md)
- [counter visibility 02 结果分析](../tcc_counter_visibility_02_analysis.md)
- [counter visibility confirmation 01 分析](../tcc_counter_visibility_confirm_01_analysis.md)
- [counter visibility metadata run 02 分析](../tcc_counter_visibility_metadata_run_02_analysis.md)
