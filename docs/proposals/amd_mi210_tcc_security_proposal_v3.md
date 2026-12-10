# AMD MI210 TCC 微架构逆向与跨进程安全影响：三项近期验证

## 汇报摘要

本研究不把目标设为“把 NVIDIA 缓存信道搬到 AMD”。我们要回答一个 AMD MI210/CDNA 2 特定问题：公开资料说明 MI2xx 的 L2/TCC 具有 32 个实例、地址交错与 hash 路由，但未公开完整路由规则；我们已观测到 MI210 地址位翻转会系统性重排 TCC profiler 的主导实例 ordinal，在共享 allocation 双进程实验中观察到同组地址产生更强延迟，并在新一轮 device-counting 测试中看到另一个进程的读活动对应强烈的 `TCC_BUSY` 增量。

现在有**架构逆向、共享 allocation 竞争和跨进程 device-counter 可见性的正面可行性证据**，但还没有私有显存侧信道、秘密恢复或 covert channel。计数器结果仍是小样本 pilot，且 ROCprofiler 明确警告当前进程缺少 `SYS_PERFMON`，读数可能不准确；因此需要独立复现后再形成安全结论。

## 背景与研究动机

MI210 是 CDNA 2 单 GCD Instinct GPU。AMD 的 MI200/ROCm 资料描述 32 个 TCC/L2 通道、128B L2 line、256B 地址交错以及 hash 路由；可用的 TCC 计数器包括按实例输出的 `TCC_READ`、`TCC_REQ`、`TCC_BUSY`。公开资料没有给出完整地址 hash，也没有回答不同进程的 TCC 请求是否会形成可被普通用户利用的可观察信号。

NVIDIA 上已有 GPU cache/多 GPU 信道工作，故“AMD 上复现一条信道”不足以构成创新。可检验的 AMD 特定贡献应是：测量 MI210 TCC 地址位到 profiler 实例的重排规律；量化 TCC 组间竞争如何影响同卡另一个进程；并确定该平台的设备级 TCC 计数器权限边界。只有最后两者的安全威胁模型被实验厘清后，才决定论文主线是计数器辅助的监听还是无需计数器的 timing side channel。

## 目前已经得到的数据

| 证据 | 已有结果 | 能支持什么 | 不能支持什么 |
|---|---|---|---|
| 普通用户 dispatch-counter smoke | fpga05 / MI210 / ROCm 6.3.4 下，普通用户运行 `rocprofv3` 成功采到 `TCC_REQ`、`TCC_BUSY`，各返回 32 个实例值 | 该账号/工具链可 profile 自己被测 kernel 的 TCC dispatch counters | 尚未审计 sampler 的 `CapEff`；不等于默认无额外 capability；更不等于能监听另一个进程 |
| device-counting 跨进程可见性（`tcc_counter_visibility_02`） | 3 个 read、3 个 sham run；read 中 `TCC_BUSY` 正增量 AUC 为 1.000/1.000/1.000，sham 为 0.711/0.559/0.412。采样 UID 非 root、`CapEff=0`，但属于 `video` 组且可读写 GPU 节点 | 当前有 GPU 节点访问权限的账户可用 device-counting 读到与同账号另一进程 GPU 读活动相关的强 `TCC_BUSY` 信号 | `SYS_PERFMON` 缺失导致每轮都有计数器精度警告；仅 3 个独立 run/条件；不是进程专属计数器，也未证明无 GPU 设备权限的用户可监听 |
| 地址位 16–20 映射（`tcc_address_bits_03`） | 8 个独立 run、16 个 allocation、14,336 个 dispatch。bit16–20 的 dominant ordinal 改变为 990–1,024/1,024 个嵌套配对；按基准 ordinal 条件化后，leave-one-run-out 中位准确率 93.8%–95.3%。bit13 负对照仅 5.6% 改变 | 地址位确实可重复重排 dominant profiler ordinal；结果呈现可检验的 32 态置换结构 | 不是物理 TCC 编号或完整 hash；五位模型不能解释完整 profile，第二分量预测准确率仅约 2%–5% |
| 同组/异组双进程竞争（`tcc_contention_role_reversal_01`） | 共享 HIP IPC allocation，8 个独立 run。forward 与 reverse 的 same-minus-different 延迟差在 8/8 run 为正，中位数分别 25,666.182 µs、25,665.854 µs；sham 与 compute controls 接近零 | 在 MI210 上有跨进程、与 profiler ordinal 组别相关的差分时延，且角色反转后复现 | 仍是共享 allocation 的机制实验；event latency 混有 queue/dispatch；不是私有显存信道或端到端攻击 |
| 独立 allocation counter-blind 实验代码 | `tcc_private_counterblind_01` 已准备：计时前/计时中不读 counter，probe/victim 各自 allocation，结束后再标注 ordinal | 已有下一步可直接运行的泛化实验 | 尚无运行结果 |

### 现阶段最稳妥的结论

我们已在 MI210 上观察到一个稳定的**dominant profiler ordinal 地址位变换结构**，在共享 IPC 显存的双进程机制测试中看到“预测同组”比“预测异组”产生更大 probe 延迟，并在当前 GPU-access 账户权限下观察到另一进程的读活动与 device-level `TCC_BUSY` 增量强相关。地址映射的第二分量仍未解释，ordinal 也没有与物理 TCC ID 对应；竞争仍须在独立 allocation 上复现，计数器可见性也须扩大独立重复并处理 `SYS_PERFMON` 精度警告。当前没有证据表明已建立 covert channel 或恢复了秘密数据。

## 接下来并行收敛的三个研究问题

### 方向一：继续逆向低位地址映射

现有冻结映射验证 `tcc_address_bits_04` 针对 bit16–20，不能回答更低位。新实验 `tcc_low_address_bits_01` 将以每 8 KiB 取一个基准地址，扫描 bit6–12。bit6 是 128B cache line 内的负对照；bit7–12 改变 line address。8 个独立 run、每 run 两块 allocation，预计总计 8,192 个 TCC profile dispatch。

**阶段门：**bit6 应基本保持同 ordinal/profile；bit7–12 的变化率和 dominant-ordinal 转移规律应跨 run 与 allocation 复现。若 bit6 也剧烈变化，先检查 cache-line、访问生成和 counter noise，不能直接把 bit7–12 解释为 hash。

### 方向二：把 TCC 竞争推进到私有显存

运行已经准备好的 `tcc_private_counterblind_01`。probe 与 victim 是不同进程、不同 allocation；计时前及计时期间冻结地址规则且禁用 counter profile，完成全部 timing 后才采集计数器作标签。8 个 allocation pairs，每对 8 个条件、16 个随机 0.5 秒 slot，名义计时 512 秒，另有 128 个事后 profile dispatch。

**阶段门：**事后计数器需确认所选组标签；forward/reverse 的同组减异组 timing contrast 至少 7/8 pair 为正，且大于 sham/compute。若组标签没泛化，原始 timing 仍可报告，但不能归因为同 TCC 竞争；若独立 allocation 下时延差消失，当前共享 IPC 结果只能作为机制效应，不能声称攻击者可用。

### 方向三：复核设备级 TCC 计数器能否观察另一进程

已完成 `tcc_counter_visibility_02`：一个不发 GPU kernel 的 spy 进程通过 ROCprofiler-SDK device counting service 以 100 ms 周期采样；另一个进程在随机 active/idle slot 中循环读自己的 64 MiB allocation。另设同样随机标签、但不发 kernel 的 sham。3 个 read 与 3 个 sham run 全部完成。`TCC_BUSY` 正增量在 read 的三个 run 中 AUC 均为 1.000，sham 中位 AUC 为 0.559；`TCC_READ/TCC_REQ` 正增量 read AUC 均为 0.875，sham 均为 0.500。逐 run 统计见[分析报告](../tcc_counter_visibility_02_analysis.md)及[汇总 CSV](../tcc_counter_visibility_02_run_summary.csv)。

ROCprofiler 文档把 dispatch counting 与 device counting 明确区分：前者按 dispatch 归因并串行化 kernel，后者提供设备时间窗口计数。之前的 smoke 和竞争实验没有在 victim 活动期间同时读取设备级计数器。本测试才对应“攻击者通过 TCC counter 监听另一进程”。

**当前结论：**本次 sampler 为非 root 且 `CapEff=0`，不过它属于 `video` 组并可读写 `/dev/kfd` 和 render nodes。因此当前证据支持“拥有 GPU 设备访问权限的普通账户可以读取与同账号 victim 活动相关的设备级信号”，不能泛化为任意本地用户。device counting 是 GPU 范围时间窗计数，不是进程归属计数；每轮还出现缺少 `SYS_PERFMON`、计数可能不准确的警告，且只有 3 个独立 run/条件。

**下一阶段门：**使用相同无 effective capabilities 的权限配置，以新 seed 至少重复 8 个 read + 8 个 sham 独立 run；要求 `TCC_BUSY` 的 run-level active/idle 分离跨重复保持，sham 不呈现一致的伪标签效应，并检查 `TCC_READ/TCC_REQ` 的弱信号是否能解释。如果可行，再单独比较一个没有 GPU 节点访问权限的账号；只有在获得该账号访问许可的情况下做边界验证。不要将 slot/sample 数当成独立重复，也不要仅凭非 root 身份称作“无特权攻击者”。

## 三项实验的建议运行顺序

1. 先复核 `tcc_counter_visibility_02` 的强 `TCC_BUSY` 信号，并记录当前 `SYS_PERFMON` 警告下的权限边界。
2. 做独立 allocation counter-blind 竞争，判断共享 allocation 的效果能否泛化到私有显存；这也是计数器不可用时的 timing-only 分支。
3. 再推进低位 bit6–12 映射，把它作为解释机制与地址规则的支撑，而不是当前可行性判断的唯一阶段门。

三批实验都应在 fpga05、同一 ROCm/driver 环境、无其他 profiler campaign 并发的状态下运行。完成依据统一采用 run-level `complete.json` 与 `.tar.gz` archive；把完整归档发回分析，不把 slot/sample 当作独立重复。

## 可行性和主要风险

- **低位映射：可行性较高。** 当前扫描脚本已支持 bit6–20；bit6 控制和每 8 KiB 的基准布局用于避免地址碰撞。主要不确定性是低位变化可能只表现为 cache-line 内/组内细节，不能预设形成全 32 态映射。
- **私有 allocation 竞争：可行性中等。** 共享 IPC 实验效应稳定，现有 blind 实验将直接检验 allocation 泛化。最大风险是 profiler ordinal 对每次 allocation 重标号，冻结规则因此失效。
- **用户态 counter listener：初步可行，结论范围受权限与精度限制。** 设备级计数采样程序已经成功观察到同账号另一进程的 TCC 读活动；spy 无 effective capability，但拥有 `video` 组/GPU 节点访问权。`SYS_PERFMON` 警告和小样本意味着需先独立复现；当前不能说无 GPU 节点权限的任意用户都能监听。

## 对老师汇报时的主张边界

可以说：**“我们在 MI210 上已发现可重复的 TCC profiler ordinal 地址位重排和共享 allocation 下跨进程选择性竞争。新 pilot 还显示，在一个无 Linux effective capabilities、但有 GPU 设备访问权限的普通账户中，device-level `TCC_BUSY` 能稳定区分另一进程的 GPU 读活动与空闲；不过 profiler 报告缺少 `SYS_PERFMON` 时计数器可能不准确，因此我们正在做独立重复。下一步还要验证私有 allocation timing 泛化。”**

目前不应说已逆向完整 TCC hash、已识别物理 TCC 通道、已做出私有显存侧信道、已建成隐蔽信道，或没有 GPU 设备访问权限的任意普通用户都能监视其他进程的 TCC counter。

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
- [counter visibility 02 结果分析](../tcc_counter_visibility_02_analysis.md)
