# AMD MI210 TCC 微架构逆向与跨进程安全影响：三项近期验证

## 汇报摘要

本研究不把目标设为“把 NVIDIA 缓存信道搬到 AMD”。我们要回答一个 AMD MI210/CDNA 2 特定问题：公开资料说明 MI2xx 的 L2/TCC 具有 32 个实例、地址交错与 hash 路由，但未公开完整路由规则；我们已观测到 MI210 地址位翻转会系统性重排 TCC profiler 的主导实例 ordinal，并在两个进程的共享 allocation 实验中观察到同组地址产生更强延迟。下一步将分别验证低地址位映射、私有显存上的竞争泛化、普通用户能否用设备级 TCC 计数器监视另一进程。

现在有**架构逆向与共享 allocation 竞争的正面证据**，但还没有私有显存侧信道，也没有证明攻击者可读取 victim 的 TCC 计数器。三项新实验是决定研究走向的阶段门，不预设攻击成功。

## 背景与研究动机

MI210 是 CDNA 2 单 GCD Instinct GPU。AMD 的 MI200/ROCm 资料描述 32 个 TCC/L2 通道、128B L2 line、256B 地址交错以及 hash 路由；可用的 TCC 计数器包括按实例输出的 `TCC_READ`、`TCC_REQ`、`TCC_BUSY`。公开资料没有给出完整地址 hash，也没有回答不同进程的 TCC 请求是否会形成可被普通用户利用的可观察信号。

NVIDIA 上已有 GPU cache/多 GPU 信道工作，故“AMD 上复现一条信道”不足以构成创新。可检验的 AMD 特定贡献应是：测量 MI210 TCC 地址位到 profiler 实例的重排规律；量化 TCC 组间竞争如何影响同卡另一个进程；并确定该平台的设备级 TCC 计数器权限边界。只有最后两者的安全威胁模型被实验厘清后，才决定论文主线是计数器辅助的监听还是无需计数器的 timing side channel。

## 目前已经得到的数据

| 证据 | 已有结果 | 能支持什么 | 不能支持什么 |
|---|---|---|---|
| 普通用户 dispatch-counter smoke | fpga05 / MI210 / ROCm 6.3.4 下，普通用户运行 `rocprofv3` 成功采到 `TCC_REQ`、`TCC_BUSY`，各返回 32 个实例值 | 该账号/工具链可 profile 自己被测 kernel 的 TCC dispatch counters | 尚未审计 sampler 的 `CapEff`；不等于默认无额外 capability；更不等于能监听另一个进程 |
| 地址位 16–20 映射（`tcc_address_bits_03`） | 8 个独立 run、16 个 allocation、14,336 个 dispatch。bit16–20 的 dominant ordinal 改变为 990–1,024/1,024 个嵌套配对；按基准 ordinal 条件化后，leave-one-run-out 中位准确率 93.8%–95.3%。bit13 负对照仅 5.6% 改变 | 地址位确实可重复重排 dominant profiler ordinal；结果呈现可检验的 32 态置换结构 | 不是物理 TCC 编号或完整 hash；五位模型不能解释完整 profile，第二分量预测准确率仅约 2%–5% |
| 同组/异组双进程竞争（`tcc_contention_role_reversal_01`） | 共享 HIP IPC allocation，8 个独立 run。forward 与 reverse 的 same-minus-different 延迟差在 8/8 run 为正，中位数分别 25,666.182 µs、25,665.854 µs；sham 与 compute controls 接近零 | 在 MI210 上有跨进程、与 profiler ordinal 组别相关的差分时延，且角色反转后复现 | 仍是共享 allocation 的机制实验；event latency 混有 queue/dispatch；不是私有显存信道或端到端攻击 |
| 独立 allocation counter-blind 实验代码 | `tcc_private_counterblind_01` 已准备：计时前/计时中不读 counter，probe/victim 各自 allocation，结束后再标注 ordinal | 已有下一步可直接运行的泛化实验 | 尚无运行结果 |

### 现阶段最稳妥的结论

我们已在 MI210 上观察到一个稳定的**dominant profiler ordinal 地址位变换结构**，并在共享 IPC 显存的双进程机制测试中看到“预测同组”比“预测异组”产生更大 probe 延迟。地址映射的第二分量仍未解释，ordinal 也没有与物理 TCC ID 对应；竞争仍须在独立 allocation 上复现。当前没有证据表明已建立 covert channel。

## 接下来并行收敛的三个研究问题

### 方向一：继续逆向低位地址映射

现有冻结映射验证 `tcc_address_bits_04` 针对 bit16–20，不能回答更低位。新实验 `tcc_low_address_bits_01` 将以每 8 KiB 取一个基准地址，扫描 bit6–12。bit6 是 128B cache line 内的负对照；bit7–12 改变 line address。8 个独立 run、每 run 两块 allocation，预计总计 8,192 个 TCC profile dispatch。

**阶段门：**bit6 应基本保持同 ordinal/profile；bit7–12 的变化率和 dominant-ordinal 转移规律应跨 run 与 allocation 复现。若 bit6 也剧烈变化，先检查 cache-line、访问生成和 counter noise，不能直接把 bit7–12 解释为 hash。

### 方向二：把 TCC 竞争推进到私有显存

运行已经准备好的 `tcc_private_counterblind_01`。probe 与 victim 是不同进程、不同 allocation；计时前及计时期间冻结地址规则且禁用 counter profile，完成全部 timing 后才采集计数器作标签。8 个 allocation pairs，每对 8 个条件、16 个随机 0.5 秒 slot，名义计时 512 秒，另有 128 个事后 profile dispatch。

**阶段门：**事后计数器需确认所选组标签；forward/reverse 的同组减异组 timing contrast 至少 7/8 pair 为正，且大于 sham/compute。若组标签没泛化，原始 timing 仍可报告，但不能归因为同 TCC 竞争；若独立 allocation 下时延差消失，当前共享 IPC 结果只能作为机制效应，不能声称攻击者可用。

### 方向三：检查普通用户能否用 TCC 计数器监听另一进程

新实验 `tcc_counter_visibility_01` 分开回答两件事：账号是否有额外 profiling capability，以及设备级 TCC counters 是否能看到并行 victim。一个不发 GPU kernel 的 spy 进程通过 ROCprofiler-SDK device counting service 以 100 ms 周期采样；另一进程在随机 active/idle slot 中循环读自己的 64 MiB allocation。另设同样随机标签、但不发 kernel 的 sham。每类 3 个 run，约 96 秒测量；记录 spy 的 UID 和 `/proc/self/status` `CapEff`。

ROCprofiler 文档把 dispatch counting 与 device counting 明确区分：前者按 dispatch 归因并串行化 kernel，后者提供设备时间窗口计数。之前的 smoke 和竞争实验没有在 victim 活动期间同时读取设备级计数器。本测试才对应“攻击者通过 TCC counter 监听另一进程”。

**阶段门：**read 条件中计数器对 active/idle 可重复区分、sham 接近随机，且采样进程以非 root 身份运行、有效 capabilities 与设备权限记录没有显示额外授权，才支持普通用户的 counter-assisted listener。必须报告原始 `CapEff` 并解码，不能只因账号不是 root 就称作无特权。若只有 dispatch 计数可用或 device counting 需要额外授权，研究主线应转为 timing-only，计数器只用于研究者标注和机制校准。

## 三项实验的建议运行顺序

1. 先做 counter visibility 的 `--build-only` 和短 campaign：它最先决定直接 counter 攻击的威胁模型。
2. 做低位 bit6–12 扫描，扩展现有 bit16–20 映射证据。
3. 做独立 allocation counter-blind 竞争，判断共享 allocation 的效果能否泛化到私有显存。

三批实验都应在 fpga05、同一 ROCm/driver 环境、无其他 profiler campaign 并发的状态下运行。完成依据统一采用 run-level `complete.json` 与 `.tar.gz` archive；把完整归档发回分析，不把 slot/sample 当作独立重复。

## 可行性和主要风险

- **低位映射：可行性较高。** 当前扫描脚本已支持 bit6–20；bit6 控制和每 8 KiB 的基准布局用于避免地址碰撞。主要不确定性是低位变化可能只表现为 cache-line 内/组内细节，不能预设形成全 32 态映射。
- **私有 allocation 竞争：可行性中等。** 共享 IPC 实验效应稳定，现有 blind 实验将直接检验 allocation 泛化。最大风险是 profiler ordinal 对每次 allocation 重标号，冻结规则因此失效。
- **用户态 counter listener：可行性待定，但测试成本低。** 普通用户对自身 kernel 的 dispatch counter 已经成功；device counting SDK API 在 ROCm 6.3.x 文档中存在，但本研究新写的采样程序需先在服务器编译，并确认 MI210/ROCm 6.3.4 权限和 device-wide 行为。若失败也能明确划分权限边界，不把 SDK 工具的 profile 权限误称为攻击者权限。

## 对老师汇报时的主张边界

可以说：**“我们在 MI210 上已发现可重复的 TCC profiler ordinal 地址位重排，并获得共享 allocation 下跨进程选择性竞争的正面证据。下一步正在检验更低地址位、私有显存泛化，以及普通用户能否直接读到 victim-correlated 的设备级计数器；这三项结果决定攻击模型。”**

目前不应说已逆向完整 TCC hash、已识别物理 TCC 通道、已做出私有显存侧信道、已建成隐蔽信道，或普通用户已能监视其他进程的 TCC counter。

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
- [低位映射 protocol](../tcc_low_address_bits_01_protocol.md)
- [共享 allocation role-reversal 分析](../tcc_contention_role_reversal_01_analysis.md)
- [私有 allocation counter-blind protocol](../tcc_private_counterblind_01_protocol.md)
- [用户态跨进程 counter visibility protocol](../tcc_counter_visibility_01_protocol.md)
