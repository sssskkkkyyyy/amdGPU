# AMD MI210 不同隔离场景下的 GPU—主机传输时序信道

**研究提案（扩展版）｜2026 年 12 月 3 日**

## 摘要

本研究拟比较 AMD MI210 服务器上三种隔离场景中的 GPU—主机 DMA 时序信号：同一块 GPU 上的不同进程、同一 PCIe 分组内的不同 GPU，以及不同 PCIe 分组内的不同 GPU。核心问题是：一个进程只测量自己对 pinned host memory 的传输延迟，能否检测另一进程的传输活动或传输模式；这种能力是否随隔离边界、传输方向、单次 DMA 大小和 PCIe/主机内存路径而变化。

目前已有结果证明了一个**可控的 MI210 同分组跨 GPU H2D 传输粒度信道**：在总数据量、主机地址范围和平均 peer 速率匹配时，大块单次拷贝能令探测延迟增加约 5–12 μs；跨分组和 sham 对照通常接近零；独立运行上的受控解码达到 8 bit/s 档。结果还不能证明非合作 victim 的秘密会泄露，也不能把现象归因于 PCIe、SDMA 或 IOMMU 中的某个单一部件。

相关工作已覆盖 NVIDIA 同卡 PCIe 争用和跨 GPU 共享主机内存信道；最新的跨 GPU 工作主要报告 D2H 大足迹信号。因而本研究不能以“把 NVIDIA 实验搬到 AMD”作为主要贡献。建议主线定位为：**系统比较 MI210 上的隔离场景与传输方向，解释 H2D 单次传输粒度效应，并检验这种可控信道是否能转化为对非合作 victim 的被动侧信道。**

## 1. 平台、术语与威胁模型

### 1.1 实验平台与数据路径

服务器配置为 **4× AMD Instinct MI210 GPU** 和 **4× AMD SmartSSD FPGA**。MI210 属于 CDNA 2（gfx90a），以 PCIe Gen4 卡连接主机。每卡有独立 HBM；服务器上的 GPU0 和 GPU1 被现有脚本归入同一 PCIe 根分组，GPU2 被归入另一分组，GPU3 尚待纳入进一步复核。设备型号、拓扑分组和实际负载路径须分别记录，不能只凭设备编号推断拓扑。

当前实验不是 GPU 直接向另一 GPU 传数据。它是两个 GPU 分别通过 DMA 访问自己的 pinned 主机缓冲区：

```text
探测进程：主机 pinned buffer ──H2D DMA──> GPU0，测量自己的传输完成时间
发送/受害进程：主机 pinned buffer ──H2D 或 D2H DMA──> GPU1 或 GPU2
```

DMA（直接内存访问）是设备在 CPU 发起和配置传输后直接搬运数据。H2D 是主机内存到 GPU，D2H 是 GPU 到主机。PCIe 是离散 MI210 与主机之间的重要互连路径；但测到的延迟还可能包含 HIP 提交、驱动排队、DMA 完成等待、CPU 调度和主机内存放置等开销。因此，当前数据是**HIP API 到完成同步的主机墙钟计时**，不是 PCIe 线上延迟或 GPU 硬件计数器读数。

### 1.2 攻击者能力与当前证据边界

拟研究的攻击者与 victim 是同一主机上的不同用户态进程。攻击者只能分配自己的 GPU 和 pinned host buffer，并测量自己的传输；不读取 victim 的数据、地址、进程状态或设备计数器，也不要求 root 权限。这个模型与多租户 GPU 服务器相关。

现有发送方主动改变传输大小来编码 bit，属于**合作式 covert channel（隐蔽信道）**。侧信道要求非合作 victim 的正常工作负载本身带有可区分的传输状态，而攻击端无需配合即可推断它。当前尚未完成后者。

## 2. 相关工作与本研究的位置

### 2.1 主机—GPU PCIe 与 DMA 争用

| 工作 | 平台和主要结果 | 与本研究的关系 |
|---|---|---|
| [Invisible Probe](https://doi.org/10.1109/SP40001.2021.00059)，IEEE S&P 2021 | NVIDIA GTX 1080 Ti 与 Intel Xeon Platinum 8260 服务器，含 PEX8747 PCIe switch 和 RDMA NIC；攻击者探测自己 NIC/SSD 的时延，推断 GPU 工作负载、按键时序和网页。 | 证明不同 PCIe 设备可通过共享 I/O 路径耦合。探测器是 NIC/SSD，不是另一 GPU 的 H2D copy。它说明 PCIe 拓扑值得测，但不能说明我们的信号一定来自 PCIe 争用。 |
| [LockedDown](https://doi.org/10.1109/EuroSP53844.2022.00025)，IEEE EuroS&P 2022 | NVIDIA Quadro RTX 6000 和 Tesla V100 虚拟化环境；两个 VM 的 vGPU 共用同一物理 GPU。接收端测 pinned host memory 到 GPU 的 H2D 延迟，约 32 KiB probe；论文报告最高约 90 kbit/s。 | 与“同卡不同进程”最接近。该场景已有研究，因此在 MI210 上复现同卡信道本身不足以支撑强贡献；应与跨卡拓扑、H2D/D2H 和匹配传输量联合分析。 |
| [A Footprint-Sensitive Cross-GPU Timing Channel](https://arxiv.org/abs/2611.27115)，arXiv 预印本，2026 | NVIDIA workstation 实验使用 2× RTX 6000 Ada、Xeon w7-3565X，GPU 接在不同 PCIe root port 且无 NVLink；真实 victim 实验另用 Blackwell RTX PRO 5000/6000 系统。攻击 GPU 测自己的 pinned host buffer，另一 GPU 的 DMA 活动经共享主机内存/IOMMU 路径造成信号。作者通过 IOMMU 开关、跨 NUMA 和跨 DMA agent 控制，支持 page-walk/主机内存控制器竞争解释；通道约 20 bit/s 时近零错误，50 bit/s 仍可用，100 bit/s BER 约 9%，并展示 LLM 输出长度和拒绝状态推断。其强信号主要来自大 host-footprint 的 D2H，H2D 没有相同的强足迹响应；生产栈中的突发传输低于其检测门限。 | 这是最直接的近期工作，必须作为本提案的主要对照。它已经证明“隔离到不同 GPU 并不保证共享主机路径安全”。我们可检验 MI210 的 H2D 单次拷贝粒度信号是否不同于其 D2H/footprint 结果，并比较更底层的 HIP copy 计时与 GPU 侧 pinned-buffer 访问计时。当前尚不能宣称该信道机制新颖。 |
| [GhostAccess](https://www.shinan.info/wp-content/uploads/2026/10/micro2026-dan.pdf)，IEEE/ACM MICRO 2026 | NVIDIA CUDA Unified Memory 场景；通过 GPU 对 CPU system memory 的写入把访问影响带入 CPU LLC，攻击者借 CPU cache timing 识别另一租户 GPU 工作负载/模型。 | 同样表明 GPU 访问主机侧内存可跨越设备隔离边界，但其核心机制是 unified-memory 映射和 CPU LLC，而不是 MI210 pinned-buffer DMA 或 HIP copy latency。它是本研究的邻近威胁模型与重要区别。 |

### 2.2 IOMMU、IOTLB 与其他 DMA 设备

| 工作 | 主要发现 | 与本研究的关系 |
|---|---|---|
| [IOTLB-SC](https://doi.org/10.1145/3579856.3582838)，ACM Asia CCS 2023 | 使用 FPGA 对 IOMMU 的 IOTLB 活动进行高精度观测，展示 CPU—外设及外设—外设 covert channel，并从 GPU 加速数据库中提取活动信息。 | 说明 IOMMU 翻译状态是独立于 GPU 内部缓存的 DMA 攻击面。服务器有 SmartSSD FPGA，可作为后续独立 DMA agent；但是否可编程、是否可使用其 DMA 接口须先确认。 |
| [DevIOus](https://doi.org/10.1109/SP46215.2023.10179283)，IEEE S&P 2023 | 逆向 Intel 平台 IOTLB，使用 GPU 与 RNIC 构造 device-driven timing primitives，并展示虚拟机及 RDMA 场景攻击。 | 支持将 IOTLB 与 PCIe 争用分开考虑。其平台及 IOMMU 实现不是 AMD MI210 上的实证，不能直接套用。 |
| [PAGE404](https://arxiv.org/abs/2610.20962)，arXiv 2026（已接收 IEEE S&P 2027） | 在 NVIDIA Grace Hopper GH200 上研究硬件辅助页迁移；利用共享访问计数器和驱动迁移中断延迟，在不同 MIG 分区间构造通道，分别约 8.5 kbit/s 和 8.1 kbit/s。 | 属于 CPU-GPU 内存迁移/地址转换的隔离泄漏，不是常规 pinned-buffer H2D/D2H。它说明研究 GPU-host 数据移动时应把页迁移和驱动路径作为相邻机制，而不是把所有信号都归为 PCIe DMA。 |
| [MIGraine](https://openreview.net/pdf/74302c22e698574262df31db68f68ec6a790229c.pdf)，匿名稿，2026 | NVIDIA MIG 的 UVM page fault contention；在 A30 与 H100、容器和 vGPU 设置中研究跨 GPU Instance 影响，报告对稳态 LLM 工作负载分类准确率超过 96%。 | 不同于常规 pinned copy，是 UVM 缺页/驱动路径；稿件版本匿名，发表状态尚待核对，先作为新近邻近工作而非正式发表结论。 |

这些工作也提醒我们：若未来把 SmartSSD FPGA 纳入，研究问题将从“MI210 GPU 传输路径”扩展到“不同 DMA agent 共享的主机/IOMMU 资源”。这应作为独立的后续实验，不与当前核心结果混写。

### 2.3 多 GPU 互连与 GPU 内部信道

| 工作 | 共享资源 | 适用边界 |
|---|---|---|
| [Spy in the GPU-box](https://doi.org/10.1145/3579371.3589080)，ISCA 2023 | NVIDIA DGX-1 P100 和 DGX-2 V100；利用 NVLink 连接 GPU 的远端 L2/cache 行为构造 Prime+Probe。报告跨 GPU covert channel 最高约 3.95 MB/s、错误率约 1.3%，并做应用指纹和模型结构推断。 | 是跨 GPU 安全工作的基础，但机制是 NVLink 可达的远端缓存，而非 GPU—主机 H2D DMA。MI210 的 Infinity Fabric/P2P 与此不可直接等同。 |
| [NVBleed](https://arxiv.org/abs/2503.17847)，arXiv 2025 | NVIDIA 多 GPU NVLink；研究链路争用和可访问性能计数器，报告约 70.59 kbit/s、错误率约 4.78%，并有 Blender 工作负载侧信道。 | 强调互连类型和 counter 权限会改变信道能力；不代表 PCIe/主机 DMA 的速率基准。 |
| [SideLink](https://doi.org/10.1007/s41635-026-00175-3)，2024 工作论文/2026 期刊版 | NVIDIA V100、A100、H200 上的 NVLink 争用信道；期刊版报告约 6.33–9.90 kbit/s。 | 与 NVBleed 一样是 GPU—GPU 专用互连，不是本服务器当前测量的数据路径。 |
| [Veiled Pathways](https://doi.org/10.1109/MICRO61859.2024.00088)，MICRO 2024 | 研究 GPU uncore 的 DRAM 频率、NVENC/NVDEC/NVJPEG 和 PCIe 带宽资源；报告某些不依赖 GPU 核缓存的信道可跨越 MPS/MIG。PCIe 案例使用 NVIDIA 管理接口追踪流量，并与权重 offloading 工作负载相关。 | 与本研究共享“GPU 外围/传输路径也有泄漏”的动机，但机制和观测 API 不同；提醒我们把 PCIe link utilization、host API latency 和 DMA 完成延迟分开记录。 |
| [Constructing and Characterizing Covert Channels on GPGPUs](https://doi.org/10.1145/3123939.3124538)，MICRO 2017；[Rendered Insecure](https://doi.org/10.1145/3243734.3243831)，CCS 2018 | GPU 内部缓存、执行单元、调度和资源争用；用于构造 covert/side-channel、应用和用户活动推断。 | 为同 GPU 场景和攻击方法提供背景，但不是跨 GPU host DMA 的直接证据。GPU 内部通道的高峰值速率不能作为本研究的直接目标。 |

与同卡隔离边界有关的其他工作包括 [Leaky DNN](https://doi.org/10.1109/DSN48063.2020.00031)（GPU context-switching side channel）、[TunneLs for Bootlegging](https://doi.org/10.1145/3576915.3616672)（NVIDIA MIG TLB 共享与跨实例信道）和 [Behind Bars](https://www.usenix.org/conference/usenixsecurity26/presentation/gu-cheng)（Hopper MIG L2 分区间的 memory-barrier 干扰）。它们表明“同设备但有进程/实例隔离”本身已有安全研究；机制分别是上下文切换、TLB 和缓存屏障，不是 MI210 的 host DMA。AMD 对 Behind Bars 的公告仅针对 MI3XX，不直接覆盖 MI210。

近年的补充工作进一步扩大了这个对照范围：[Exploiting TLBs in Virtualized GPUs for Cross-VM Side-Channel Attacks](https://doi.org/10.14722/ndss.2026.231480)（NDSS 2026）利用 NVIDIA vGPU 的 TLB 状态跨 VM 推断游戏和桌面活动；[TIMESLICE-SANDWICH](https://www.usenix.org/conference/usenixsecurity26/presentation/kim-hodong)（USENIX Security 2026）从时间片时长推断并发 GPU 程序活动；[GhostAccess](https://www.shinan.info/wp-content/uploads/2026/10/micro2026-dan.pdf)（MICRO 2026）借 unified-memory 写入影响 CPU LLC，推断 GPU 工作负载；[MIGraine](https://openreview.net/pdf/74302c22e698574262df31db68f68ec6a790229c.pdf)（匿名稿）从 UVM 缺页延迟推断 LLM 工作负载。它们说明“单卡不同进程”是有先例但仍有平台差异的方向；本项目应把 transfer channel 与调度、TLB、缓存、缺页和多媒体引擎信道分开验证。

### 2.4 AMD GPU 安全研究：有先例，但不是本信道

AMD GPU 安全研究并非空白；已公开工作覆盖物理泄漏、缓存、功耗/频率、内存残留、并发安全及弱内存序。它们证明 AMD 平台值得做安全研究，但不能被误称为已有或未有 MI210 H2D DMA 信道的证据。

| 工作 | AMD 证据 | 与传输信道的区别 |
|---|---|---|
| [Graphics Peeping Unit](https://doi.org/10.1109/SP46214.2022.9833773)，IEEE S&P 2022 | 在 AMD RX 580、RX 5600 XT、RX 5700 XT 等卡上观察 GPU EM 信号，研究网页和按键推断。 | 依赖外部电磁测量设备和物理接近；不是纯软件 H2D 时序探测。 |
| [Hot Pixels](https://www.usenix.org/system/files/usenixsecurity23-taneja.pdf)，USENIX Security 2023 | 包含 RX 6600；研究频率、功耗、温度变化与指令/数据相关状态。 | 传感通道和测量接口不同；提示需记录频率与温度，避免把 DVFS 漂移误判为 DMA 信号。 |
| [GPU.zip](https://www.hertzbleed.com/gpu.zip/GPU-zip.pdf)，IEEE S&P 2024 | 利用硬件图形压缩造成的数据相关缓存/流量差异；包含 AMD 第五代 GCN 集成 GPU 实验。 | 是图形压缩与跨源像素泄漏，不是 MI210 计算卡或 PCIe DMA 信道。 |
| [Generic and Automated Drive-by GPU Cache Attacks from the Browser](https://www.rolandczerny.com/papers/asiaccs_24.pdf)，ASIA CCS 2024 | 在 AMD RX 6800 XT/6900 XT 测试计时和缓存原语；论文报告 AMD 上 set-finding 受限，完整 AES/covert demo 不能整体算作 AMD 成果。 | 表明 AMD 上攻击原语可迁移性并不保证完整攻击可迁移，支持在 MI210 上逐层验证，而非只移植代码。 |
| [LeftoverLocals](https://tyler-utah.github.io/files/leftoverlocals2024.pdf)，2024 | RX 7900 XT、RX 6700 XT 等设备存在 local memory/LDS 残留，包含 LLM 输出恢复案例。 | 是数据残留/直接读取，不是 timing channel；安全属性及防护完全不同。 |
| [SafeRace](https://tyler-utah.github.io/files/saferace.pdf)，OOPSLA 2025 | 对多种设备和 WebGPU 做竞态下的内存安全评估，包含 AMD GPU 的跨进程内存清理问题。 | 属于内存隔离/并发安全，不等价于传输侧信道。 |
| [Memory DisOrder](https://arxiv.org/abs/2601.08770)，arXiv 2026 | 测到 AMD RX 7900 XT 上可重复但稀疏的跨进程重排序信号；16 bit/s、95% 准确率 covert 演示主要在 Apple M3 GPU。 | 是无计时器的内存顺序信道，不是 DMA 传输信道；不能将 Apple M3 的结果写成 AMD 速率。 |

AMD 官方安全公告也报告了 GPU 内存清理、寄存器、跨进程内存披露、WebGPU 缓存侧信道和 Memory DisOrder 相关问题，例如 [AMD-SB-6010](https://www.amd.com/en/resources/product-security/bulletin/amd-sb-6010.html)、[AMD-SB-6011](https://www.amd.com/en/resources/product-security/bulletin/amd-sb-6011.html)、[AMD-SB-6013](https://www.amd.com/en/resources/product-security/bulletin/amd-sb-6013.html)、[AMD-SB-6019](https://www.amd.com/en/resources/product-security/bulletin/amd-sb-6019.html)、[AMD-SB-7038](https://www.amd.com/en/resources/product-security/bulletin/amd-sb-7038.html)。这些是不同类别的问题。AMD 对 NVIDIA MIG 的 [AMD-SB-6026](https://www.amd.com/en/resources/product-security/bulletin/amd-sb-6026.html) 只分析 MI3XX 的 XCD 分区行为，不能外推为 MI210 不存在或存在某类传输信道。

### 2.5 AMD 架构与老师提供的论文

老师提供的 [The MALL is Open](https://doi.org/10.1145/3731599.3767487) 是 SC Workshops 2025 的架构测量论文。它用 pointer-chasing microbenchmark 分析 MI300A、MI300X（CDNA 3）和 MI250X（CDNA 2）的标量 L1、L2、MALL 与 HBM 延迟，并研究 compute partition、NPS、并行负载和 TLB 影响。它**不是安全信道论文，也不测 PCIe DMA**。

该文对本项目的意义是方法与架构背景：AMD cache/NUMA/partition 的作用域需要实测，不能照搬 NVIDIA 结论；其微基准主要走 scalar load/pointer-chasing 路径，而不是 PCIe DMA；论文中的主要 CDNA 3 结果不适用于 MI210。MI210 为 CDNA 2，论文中的 MI250X 是同代参考，不代表 MI210 系统拓扑、卡内构造或 host DMA 路径相同。AMD 官方文档确认 MI210 是 PCIe Gen4 离散卡，且卡间流量是否走 Infinity Fabric 取决于是否装有相应 bridge；本提案聚焦各 GPU 各自访问 pinned host memory，不把它误称为 NVLink 或 GPU-to-GPU P2P 信道。[MI210 平台资料](https://instinct.docs.amd.com/projects/system-acceptance/en/latest/gpus/mi210.html)

另一个邻近研究是 [Dissecting CPU-GPU Unified Physical Memory on AMD MI300A](https://arxiv.org/abs/2508.12743)，它分析 CPU/GPU 统一物理内存、缓存、带宽和页管理。MI300A 是 CPU-GPU 集成平台，与本项目的离散 PCIe MI210 不同；它能帮助梳理 CPU—GPU 数据路径概念，但不能作为 MI210 的直接测量结果。AMD 的 [MI210 产品文档](https://instinct.docs.amd.com/projects/system-acceptance/en/latest/gpus/mi210.html) 和 [ROCm DMA 说明](https://rocm.docs.amd.com/projects/HIP/en/docs-10.2.0/understand/hardware_implementation.html) 是理解设备架构和拷贝引擎的基础资料。

### 2.6 研究空缺与可主张的新意

截至本提案日期，检索到的直接工作主要在 NVIDIA 上研究同卡 PCIe（LockedDown）、设备间 PCIe 争用（Invisible Probe）、GPU/RNIC IOTLB（IOTLB-SC、DevIOus）及跨 GPU 共享主机内存（2026 年预印本）。AMD 上已有多种其他 GPU 安全结果，但**目前没有找到已发表的 MI210 研究对同卡不同进程、同 PCIe 分组跨卡、异分组跨卡这三个传输场景作统一的 H2D/D2H 对比**。这是一项有范围的文献检索结论，不应表述为“首个 AMD GPU 侧信道”。

潜在贡献必须超越硬件迁移，至少完成以下两项：

不同论文的 bit/s 数值不能直接横向比较：有的编码时间片或页迁移，有的编码持续 DMA/host footprint；probe 带宽、符号设计、校准和攻击目标均不同。本文报告速率时会同时说明发送符号、每 bit 传输量、probe 成本与错误率。

1. 在统一平台和匹配流量下，给出隔离场景 × 传输方向 × 单次传输大小的可复现响应图，并量化独立运行上的误报和解码能力。
2. 通过额外测量原语和主机/拓扑对照，判断现有信号属于 HIP API/驱动排队、PCIe 路径、IOMMU/主机内存服务，还是组合效应；不能以相关性直接命名机制。
3. 若要主张安全影响，展示无传输模式配合的 victim 仍会因正常工作负载而泄露可推断的活动或状态，并在完整运行级 held-out 测试中复现。

## 3. 已完成实验与结果

下表汇总当前收集到的所有主实验批次。相同 archive 上的离线窗口/相位分析列在对应批次说明中，不额外计作新实验。完整 run 才作为独立样本；一个 run 中的多个 probe、symbol 或时间窗不能累加成独立实验数。

| 批次 | 完成量 | 主要结果 | 当前证据等级 |
|---|---:|---|---|
| 首轮 GPU access check 与 16 MiB H2D 单卡/双卡基线 | access check 1 次；基线每条件 3 轮 | GPU 可访问；并发变化小且未随机化，提供初始噪声/性能基线。 | 探索性校准 |
| `campaign_01` | 80/80 runs；关键条件每组 2 轮 | 同组 H2D 有约 0.3–0.5% 变化；同卡 D2H 双进程延迟明显增大。 | 小样本性能筛查 |
| `toggle_01` | 36 runs；每个条件 3 训练 + 3 测试 | 同组 H2D active/idle held-out BA=1.0；跨组与 sham 接近随机。离线亚秒窗口精度依赖已知 slot/guard，不能当独立试验。 | 受控活动信道初证 |
| `mechanism_01` | 72/72 runs；每组合 2 训练 + 2 测试 | H2D probe/H2D peer/同组/64 MiB 足迹最强；其他方向弱或不稳定。 | 方向/足迹筛查 |
| `footprint_replication_02`、`footprint_replication_03` | 各 32 runs；每条件 8 | 大单次/小 footprint 效应可复现；spread 条件出现很小反向漂移，接近对照量级。 | 独立复验与负结果 |
| `copy_granularity_01` | 48 runs；每条件 8 | 同组单次 64 MiB 延迟差约 +10–11 μs；拆成 16×4 MiB 后消失；跨组与 sham 接近零。 | 粒度效应复现 |
| `dma_size_sweep_01` | 64 runs；每条件 8 | H2D 同组差值随单次粒度由 4 MiB 到 32 MiB 增大并趋于平台；跨组/sham 无对应正向信号。 | 剂量响应 |
| `granularity_channel_01` | 48/48 runs | 固定阈值、0.5 s 符号的同组 held-out 为 256/256 bit 正确；跨组和 sham 为随机水平。 | 受控 covert channel |
| `granularity_rate_sweep_01` | 128/128 runs；每档 8 训练 + 8 测试 + 8 跨组 + 8 sham | 8 bit/s BER=0（8 个测试 run）；10 bit/s 固定阈值 BER≈18%，跨组/sham≈50%。 | 速率/稳健性曲线 |
| CPU-only 基线 | 9 次 CPU 运行（3 次普通基线 + CPU0/CPU96 各 3 次） | `ctypes.memmove` 约 12–22 GB/s 的有效载荷速率随 CPU affinity 明显变化；不代表 GPU DMA。 | 混杂因素对照 |

以上可识别批次合计 556 次 GPU/CPU 侧测量或 run（其中 CPU-only 9 次）；早期基线的轮次和后续 full run 粒度不同，因此该总数只表示已记录的批次执行量，不是统一统计样本量。

### 3.1 早期单次运行与多卡基线

早期 16 MiB H2D 测量中，GPU0 单卡基线三轮中位数为 596.506、595.365、594.734 μs；GPU0/1 同组并行时为 596.677、597.668、596.276 μs。单次配对差约 +0.17、+2.30、+1.54 μs。三轮方向虽为正，但各自单独运行、轮数少且没有随机 active/idle 控制，不能单独作为信道证据。它说明小 probe/短测量未稳定呈现后来观察到的强效应。

### 3.2 campaign_01：64 MiB H2D 和同卡 D2H 争用

`campaign_01` 完成 80/80 项、每条件仅两轮；全部角色正常退出。64 MiB pinned H2D 的 GPU0 probe 在 GPU1 同组活动期间，SDMA=1 两轮中位延迟约增加 0.511%；SDMA=0 分别增加 0.385% 和 0.407%。GPU0/GPU2 跨组轨迹接近单卡基线。这批结果支持“同组与跨组可能不同”，但两轮不足以给出稳定的统计推断，且当时尚未随机化开关状态。

同卡 D2H 两轮中，SDMA=1 的 probe 中位延迟从单进程约 2325–2327 μs 增至双进程约 4645 μs，约 2.0 倍；SDMA=0 从约 2360–2363 μs 增至约 5445–5453 μs，约 2.307 倍，并发合计墙钟载荷吞吐由约 28.3 降至 24.65 GB/s。它证明同卡拷贝竞争会明显改变完成时间，但不是 victim 数据泄漏，也未证明 `HSA_ENABLE_SDMA` 值等价于实际 DMA 引擎路径。

### 3.3 toggle_01：连续随机开关验证

`toggle_01` 共有 36 个 run，设计为每种 SDMA 设置下的同组、跨组、sham 各 6 轮；前三轮训练，后三轮测试。阈值只在同组训练轮次拟合，并固定“高延迟预测活动”。SDMA=1 同组 held-out 三轮的平衡准确率均为 1.000，活动相对空闲偏移约 +0.513%；SDMA=0 同组三轮同样为 1.000，偏移约 +0.308% 至 +0.408%。跨组和 sham 的测试接近随机（BA 约 0.5）。

同一归档的离线分析不是新实验。已知 slot 边界且切换后丢弃 0.5 秒时，100 ms 聚合窗口同组 BA 为 99.972%（SDMA=1）和 99.389%（SDMA=0），500 ms 为 100% 和 99.861%。另一固定 37 ms 相位、保留切换窗口的连续分析中，100 ms 网格同组 BA 范围为 98.75%–99.30%（SDMA=1）和 98.10%–99.45%（SDMA=0）；以连续两次正确判断计的中位稳定响应约 237 ms。跨组和 sham 没有对应的可靠活动检测。

这些窗口高度相关，每个条件独立 held-out run 只有 3 轮，真实 slot 长度为 5 秒，部分分析还使用已知边界/guard。它们不能证明能检测 100 ms 的真实 victim 脉冲，也不能把 3600 个窗口当作 3600 次独立实验。

### 3.4 mechanism_01：探测方向、peer 方向、足迹和拓扑筛查

`mechanism_01` 完成 72/72 个 run。每轮 probe 和 peer 总传输量均为 64 MiB；probe 固定 64 MiB host span，peer host span 为 4 或 64 MiB，用来比较重复使用小区域和铺开较大区域。每个 run 包含 20 个 3 秒 active/idle slot，切换 guard 为 0.25 秒。repeat 1–2 训练，repeat 3–4 测试；阈值按 probe 方向和 peer footprint 分开，只用 same-group 训练 run 拟合。下表只列测试 run 的 run-level 中位延迟相对变化及逐 run 平衡准确率。每一组合仅有两个独立测试 run，窗口数不能当作独立样本，因此定位为筛查性机制实验，而非精确效应估计。

| Probe 方向 | Peer 方向 | Peer footprint | Same-group 测试结果（repeat 3、4） | Cross-group 对照（repeat 3、4） |
|---|---|---:|---|---|
| H2D | H2D | 4 MiB | 延迟变化 +0.0045%、+0.0096%；BA 0.80、0.90 | +0.0262%、−0.0078%；BA 0.55、0.10 |
| H2D | H2D | 64 MiB | +0.4999%、+0.5031%；BA 1.00、1.00 | −0.0879%、−0.0073%；BA 0.50、0.50 |
| H2D | D2H | 4 MiB | +0.0431%、−0.0116%；BA 0.50、0.50 | +0.0010%、−0.0090%；BA 0.50、0.50 |
| H2D | D2H | 64 MiB | +0.0489%、+0.0421%；BA 0.70、0.65 | −0.0035%、−0.0062%；BA 0.50、0.50 |
| D2H | H2D | 4 MiB | −0.0073%、−0.0090%；BA 0.40、0.50 | 0.0000%、−0.0077%；BA 0.55、0.60 |
| D2H | H2D | 64 MiB | −0.0097%、−0.0323%；BA 0.55、0.50 | +0.0051%、−0.0026%；BA 0.55、0.55 |
| D2H | D2H | 4 MiB | −0.0611%、+0.0043%；BA 0.50、0.30 | −0.0052%、−0.0039%；BA 0.50、0.55 |
| D2H | D2H | 64 MiB | −0.0107%、−0.0065%；BA 0.50、0.50 | −0.0680%、−0.0034%；BA 0.50、0.50 |

Sham 条件无 victim 传输，随机标签按 idle 处理；两次测试的假阳性率为 0 和 1.0，反映阈值跨 run 漂移尚未解决，也说明样本量不足以稳定估计误报。最清晰的对照是 H2D probe + 同组 H2D peer：64 MiB footprint 的 held-out 变化约 +0.50%，4 MiB 只有约 +0.005–0.010%，跨组 64 MiB 不呈现同类正向变化。H2D probe + 同组 D2H peer 的 64 MiB 有较小的 +0.04–0.05% 延迟偏移，但 BA 仅 0.65–0.70 且每个方向只有两个测试 run；其余 D2H probe 组合接近零或分类不稳定。

这与后续 `dma_size_sweep_01` 和 `granularity_rate_sweep_01` 的 H2D 方向大块拷贝结果相互吻合，但本实验不能单独证明物理机制。阈值按方向和 footprint 分别训练，故不能把表中跨方向数值直接当作同一统一 decoder 的性能比较；两个 held-out run 也不足以建立普遍的方向不对称结论。

### 3.5 footprint_replication_02/03 与 copy_granularity_01：分离地址足迹和拷贝粒度

以下各条件通常为 8 个独立 run，指标是 probe 活动减空闲的 run 中位差；AUC 为窗口内描述性指标，不等价于 held-out 攻击性能。

| 批次/条件 | Peer 设计与速率 | Probe 延迟差，μs（95% run-bootstrap CI） | 方向/分类辅助量 |
|---|---|---:|---|
| footprint_02 same_fp4 | 同组，小足迹 | +0.215 [0.060, 0.373] | 正向 7/8 run，AUC 0.832，约 26.39 GB/s |
| footprint_02 same_fp64 | 同组，大单次拷贝；约 28.64 GB/s | +11.919 [10.305, 12.095] | 正向 8/8，AUC 1.000 |
| footprint_02 cross_fp64 | 跨组大拷贝；约 28.73 GB/s | +0.205 [−0.225, 0.521] | 正向 4/8，AUC 0.398 |
| footprint_02 sham | 随机伪标签 | −0.009 [−0.265, 0.014] | AUC 0.457 |
| footprint_03 same_fp4_reuse | 同组，每样本 16×4 MiB，重复用 4 MiB 区域 | +0.127 [−0.066, 0.957] | 正向 4/8，AUC 0.516 |
| footprint_03 same_fp64_spread | 同组，每样本 16×4 MiB，覆盖 64 MiB | −0.106 [−0.137, −0.075] | 高延迟 AUC 0.148；方向反转后 AUC 0.852，极小且趋势调整后减弱 |
| footprint_03 cross_fp64_spread | 跨组，每样本 16×4 MiB，覆盖 64 MiB | −0.162 [−0.185, −0.120] | 高延迟 AUC 0.008；方向反转后 AUC 0.992，但不具同组特异性 |
| footprint_03 sham | 随机伪标签 | +0.213 [−0.110, 0.874] | AUC 0.512 |

footprint_03 的 16×4 MiB 活动速率约 26.35 GB/s，各组已匹配；地址范围从 4 MiB 扩至 64 MiB没有复现预期的正向效应。出现的负向亚微秒变化也在跨组出现，sham 有相近量级漂移，线性 slot 趋势校正后效应进一步减弱。故不能据此主张 64 MiB host footprint 本身就是正向信号来源。

`copy_granularity_01` 在相同实验设计中比较单次 64 MiB 与 16 次 4 MiB：

| 条件 | 延迟差，μs（95% CI） | 正向 run | Peer GB/s | 高延迟 AUC |
|---|---:|---:|---:|---:|
| 同组 1×64 MiB，native | +11.450 [11.337, 11.622] | 8/8 | 28.659 | 1.000 |
| 同组 1×64 MiB，paced | +10.181 [10.090, 11.036] | 8/8 | 25.845 | 1.000 |
| 同组 16×4 MiB，重复用 4 MiB | −0.055 [−0.137, 0.362] | 3/8 | 26.372 | 0.289 |
| 同组 16×4 MiB，铺开 64 MiB | −0.042 [−0.356, 0.675] | 3/8 | 26.348 | 0.383 |
| 跨组 1×64 MiB，native | −0.083 [−0.125, 0.137] | 2/8 | 28.749 | 0.324 |
| Sham | +0.036 [−0.020, 0.096] | 5/8 | — | 0.492 |

同组单次 64 MiB paced 拷贝的平均速率约比 16×4 MiB 低 1.9%，仍产生约 +10.18 μs 的延迟差；跨组单次拷贝速率更高却无同等信号。这不支持“平均吞吐量单独解释全部结果”。但 paced 只降低批次平均速率，并未降低 DMA 正在进行时的瞬时速率；“单次拷贝大小”和“DMA 命令/描述符数量”也仍共同变化。

### 3.6 dma_size_sweep_01：同组单次拷贝大小的剂量响应

每个条件 8 个独立 run；每个 peer batch 总量和 host span 均为 64 MiB。4–64 MiB paced 条件平均速率约 26.4 GB/s。

| GPU1 Peer 条件 | Probe 差值，μs（95% CI） | 正向 run | 高延迟 AUC | 速率 GB/s |
|---|---:|---:|---:|---:|
| 同组 4 MiB 单次粒度 | −0.121 [−0.620, −0.035] | 1/8 | 0.191 | 26.358 |
| 同组 8 MiB | +4.836 [4.757, 5.188] | 8/8 | 1.000 | 26.399 |
| 同组 16 MiB | +8.047 [7.677, 8.387] | 8/8 | 1.000 | 26.399 |
| 同组 32 MiB | +9.669 [9.584, 11.517] | 8/8 | 1.000 | 26.399 |
| 同组 64 MiB paced | +10.287 [9.884, 10.843] | 8/8 | 1.000 | 26.399 |
| 同组 64 MiB native | +11.678 [11.382, 12.686] | 8/8 | 1.000 | 28.643 |
| 跨组 64 MiB native | −0.187 [−0.671, −0.075] | 0/8 | 0.172 | 28.738 |
| Sham | −0.001 [−0.059, 0.019] | 4/8 | 0.539 | — |

同组差值从 4 MiB 到 8 MiB 明显增大，至 32–64 MiB 接近平台。8 MiB 减 4 MiB 的配对中位差为 +4.907 μs；16 减 8 MiB 为 +3.290 μs；32 减 16 MiB 为 +2.062 μs；64 paced 减 32 MiB 为 +0.280 μs，区间跨零。此剂量响应与同组单次大拷贝效应相符，但不能单独判定是 copy 粒度、命令数还是某硬件队列引起。

### 3.7 granularity_channel_01 与 BER 速率曲线

`granularity_channel_01` 有 48/48 完成记录。每个 0.5 秒符号均传 64 MiB、覆盖相同 64 MiB 主机范围：bit 0 为 16×4 MiB，bit 1 为 4×16 MiB；两类实际 peer 速率分别为 26.378 和 26.399 GB/s，差约 0.08%。用同组 8 个奇数轮训练固定阈值（2338.867 μs），同组 8 个偶数轮盲测 8/8 run 的 32 bit 均正确，共 256/256 bit；统计独立单位仍是 8 个测试 run，不是 256 个独立实验。跨组 16 run 平均准确率 0.498（95% run-bootstrap CI [0.482, 0.512]），sham 16 run 为 0.504（[0.500, 0.512]）。

随后 `granularity_rate_sweep_01` 完成 128/128 runs：每个速率包含 8 个同组训练 run、8 个同组盲测 run、8 个跨组 run、8 个 sham run。结果：

| 逻辑符号率 | 每符号时长 | 同组盲测 BER，95% run-bootstrap CI | 跨组 BER | Sham BER |
|---:|---:|---:|---:|---:|
| 2 bit/s | 500 ms | 1.95% [0, 4.69%] | 50.00% | 50.00% |
| 4 bit/s | 250 ms | 0.78% [0, 2.34%] | 50.39% | 50.00% |
| 8 bit/s | 125 ms | 0.00% [0, 0%] | 50.39% | 50.00% |
| 10 bit/s | 100 ms | 17.97% [5.47, 35.94%] | 50.00% | 50.00% |

这与早期 0.5 秒符号实验 8/8 run 零误码并不矛盾：它们是不同 campaign、阈值/符号时长方案和 held-out 数据。速率扫描显示 10 bit/s 固定阈值的跨运行基线漂移导致 BER 上升；用测试标签作的事后 AUC 诊断不能替代在线盲测性能。8 bit/s 的零误码区间基于 8 个测试 run，不能据此宣称总体 BER 为零。此信道每个符号仍传 64 MiB，并以高强度 probe 测量；bit/s 是协议速率，不是 PCIe 或 MI210 的物理带宽极限。

### 3.8 CPU-only 基线的用途与排除

在没有 GPU 访问权限阶段，64 MiB 的 CPU `ctypes.memmove` 探测三轮中位数为 4188.733、3768.602、3795.151 μs（有效载荷速率 16.708、19.564、18.829 GB/s）。绑定 CPU0 的三轮中位数为 5217.519、4720.507、5197.878 μs；绑定 CPU96 的三轮为 3744.976、3789.253、3080.573 μs。它们测量的是 CPU 自己在复用缓冲区间的拷贝墙钟时间，不代表物理 DRAM 带宽、GPU DMA 或 GPU 侧信道。它们提醒 CPU 调度/缓存/亲和性会大幅改变主机计时，故不纳入 GPU 信道效应估计。

## 4. 当前结论：证据、解释与未知项

**已有较强证据：**在当前服务器和脚本中，同组 MI210 的大块 H2D peer copy 可使 GPU0 自身 64 MiB H2D probe 延迟增加数微秒至十余微秒。`mechanism_01` 的小规模盲测还显示这个信号主要集中在 H2D probe + 同组 H2D peer + 大 footprint 组合。配合跨组、sham 和独立 run held-out，传输粒度符号可以被解码。4–64 MiB 的扫点呈现阈值/饱和特征。

**机制线索而非机制结论：**`mechanism_01` 里 H2D probe 对同组 H2D 大 footprint 的响应强，而 D2H probe、跨组和小 footprint 大多不稳定；同组 H2D probe 对 D2H peer 有较小偏移，但尚无足够 run 证明。匹配主机地址足迹的 footprint_replication_03 未复现预期的正向差异；单次 64 MiB 与多个小拷贝的对比，以及 dma_size_sweep，支持大单次操作/传输粒度与同组路径参与现象。平均速率本身不足以解释全部数据。跨分组无同等正向信号支持拓扑依赖，但“PCIe 分组”不等于共享交换芯片、IOMMU 或 DRAM controller 的证明。

**尚未证明：**没有真实非合作 victim 的秘密推断；没有确定物理争用部件；尚未测同卡不同进程场景；没有在低探测占空比下验证；没有独立于 HIP host API 完成时间的 probe 原语对照；也没有完成管理员级 IOMMU on/off 或精确 NUMA 内存控制。

**重要现实边界：**每次 probe 搬 64 MiB、耗时约 2.3 ms，实测速率约 26–29 GB/s，属于高强度探测。当前结果表明“主动高带宽探测可见信号”，并不说明安静、低占空比或云端实际攻击者同样能可靠检测。

## 5. 研究假设与实验计划

### H1：隔离场景决定信号强度

在控制总字节数、footprint、方向和速率后，同卡不同进程、同 PCIe 分组跨卡、不同分组跨卡的探测延迟分布仍不同。若只有同卡场景有信号，它更可能是同卡队列/驱动/资源争用；若同组跨卡也有，而跨组弱，需进一步检查共同根端口和 host memory locality。

### H2：方向与单次传输粒度有交互

MI210 的 H2D 与 D2H 信号可能不同于近期 NVIDIA 跨 GPU 工作。对每个方向匹配总量、host span、peer 平均速率和调用节奏，再分别扫描 4、8、16、32、64 MiB 单次操作。不得把 `reused` 与 `spread` 的差异直接称作 IOMMU 足迹效应。

### H3：当前效应可能部分来自 API/驱动完成路径

在同一对设备上对比现有 `hipMemcpyAsync` 到 `hipStreamSynchronize` 的主机墙钟计时与一个可行的 GPU-side pinned-host-buffer 读探测。如果只有前者变化，应优先解释为 API/队列/完成等待路径；两者都变化才更支持共享设备或主机内存访问路径。该 probe 原语的可行性需先在 MI210/ROCm 版本上验证。

### H4：非合作 victim 的常规传输模式可被被动分类

victim 进程执行与输入条件相关但不刻意编码的 H2D/D2H 负载，攻击端只测自己的 buffer。只有当完整 victim run 留出测试、标签揭晓前锁定预测，并保留 topology/sham 负控制时，才将结果报告为侧信道证据。

### 分阶段实验

| 阶段 | 实验 | 判断标准/产出 |
|---|---|---|
| A. 同卡不同进程 | GPU0 同时运行 probe 和 peer，两个独立进程，复用随机开关、固定 64 MiB H2D、sham 和 run-level 留出。先与已发表 LockedDown 区分平台/计时器/协议。 | 若同卡不复现，暂停扩大矩阵，检查测试映射、进程/设备索引和 HIP runtime；若复现，再与跨卡场景做同一脚本、同一随机块对比。 |
| B. 场景 × 方向基线 | 比较同卡、GPU0/1、GPU0/2；probe 固定，peer 按 H2D/D2H；总量、buffer footprint、速率匹配。至少 12 个独立训练/测试 run；条件随机排序。 | 得到隔离场景/方向效应量、run-bootstrap CI、AUC 和误报；窗口不能代替独立 run。 |
| C. 粒度与路径机制 | 在 H1 成立场景中扫单次 DMA 4–64 MiB；匹配调用数或增设每命令不同的控制；记录 host API wall time、GPU-side probe（可行时）、实际路径、CPU 亲和性、内存 NUMA、频率和温度。 | 判断大单次操作、命令数、实际速率、API/驱动和拓扑中哪些因素能解释效应。设备分组只作线索。 |
| D. 非合作 victim | 先用输入条件决定但非主动编码的普通缓冲区加载行为，再选择具有真实 transfer pattern 的程序。接收端不见输入/状态标签。 | 在完整 run held-out 上识别活动或粗粒度状态；同时给 BER/准确率、FPR、净速率、校准开销和低占空比下结果。失败则限定结论为受控信道。 |
| E. 可选 SmartSSD/FPGA | 确认 SmartSSD 用户态 DMA 接口和权限后，以 FPGA 作为 peer DMA agent，保持其他变量一致。 | 测试效应是 GPU SDMA/驱动专有，还是更广泛的 IOMMU/主机 DMA 共享资源。不是主线前置条件。 |

### 统计与复现要求

1. 完整实验 run 是独立统计单位；相关窗口和同一 run 的 bit 不视为独立样本。
2. 条件顺序随机化；训练和测试按完整 run 分开；测试标签只在输出预测后解盲。
3. 报告 run 级延迟差、95% run-bootstrap CI、held-out AUC、BER、TPR、FPR、实际传输速率及探测开销。
4. 同时给出固定阈值跨 run 结果与只用过去样本校准的结果；不得用未来样本或测试标签校准。
5. 保存环境、设备 BDF/PCIe 路径、ROCm/HIP 版本、进程退出码、原始 CSV 和 Git commit。`HSA_ENABLE_SDMA` 仅是配置，不自动证明实际 DMA 引擎。

## 6. 预期贡献、风险与继续条件

### 预期贡献

- 给出 MI210 上不同进程/设备/PCIe 分组场景的 GPU—主机传输信道对比，而非孤立的性能数字。
- 量化 H2D/D2H 与单次 copy 粒度的交互，解释为何当前 H2D 信号和 NVIDIA 最新 D2H 主机内存信号不同或相同。
- 用 matched traffic、负控制和不同计时原语缩小机制空间，给出信道在哪些条件下出现、在哪些条件下消失。
- 若被动 victim 分类成功，证明其传输活动/粗粒度状态可跨进程或 GPU 隔离被推断；否则仍报告可复现的受控信道和真实负载的失效边界。

### 主要风险与止损标准

- **已有工作重叠。**同卡 PCIe H2D 和跨 GPU 共享内存信道已有 NVIDIA 结果。对策是把 MI210 场景矩阵、粒度效应和被动 victim 验证设为主贡献；单纯 AMD 迁移不够。
- **测量混杂。**主机墙钟延迟覆盖 API 提交和同步；CPU/NUMA/频率/驱动可变。对策是拓扑与状态记录、匹配运行、独立 probe 原语。
- **信号过于依赖高占空比。**64 MiB probe 本身流量很高。若缩短/降低探测后效应消失，应将工作限制为高强度合作式 timing channel，而非现实攻击。
- **重复实验出现相反方向小效应。**footprint_replication_03 的负向变化接近 sham 量级且趋势校正后减弱。对策是预先固定主要分析方向，独立复验，拒绝事后反转分类器包装为成功。
- **机制控制需要管理员权限。**IOMMU 开关或严格 NUMA 绑定可后置；若不可用，先完成用户态拓扑、内存类型、方向和粒度实验，不把机制结论写过头。

### 建议的近期决定

先把课题的主张定为**“MI210 不同隔离场景下的主机—GPU DMA 时序信道及其安全边界”**。近期首项实验是同一 MI210 上两个独立进程的随机 H2D active/idle 对照，因为它补上目前矩阵中唯一缺失的隔离层，同时可和 LockedDown 做明确对照。其后在同一 campaign 中与 GPU0/1、GPU0/2 的结果比较，再测 D2H。若同卡/跨卡效应可复现，才投入非合作 victim；否则及时缩窄问题。

## 参考文献与平台资料

### GPU—主机 PCIe、DMA、IOMMU 与跨 GPU

1. M. Tan, J. Wan, Z. Zhou, Z. Li. [Invisible Probe: Timing Attacks with PCIe Congestion Side-channel](https://doi.org/10.1109/SP40001.2021.00059). IEEE S&P, 2021.
2. M. Side, F. Yao, Z. Zhang. [LockedDown: Exploiting Contention on Host-GPU PCIe Bus for Fun and Profit](https://doi.org/10.1109/EuroSP53844.2022.00025). IEEE EuroS&P, 2022.
3. T. Tiemann, Z. Weissman, T. Eisenbarth, B. Sunar. [IOTLB-SC: An Accelerator-Independent Leakage Source in Modern Cloud Systems](https://doi.org/10.1145/3579856.3582838). ACM Asia CCS, 2023.
4. T. Kim et al. [DevIOus: Device-Driven Side-Channel Attacks on the IOMMU](https://doi.org/10.1109/SP46215.2023.10179283). IEEE S&P, 2023.
5. W. Song et al. [A Footprint-Sensitive Cross-GPU Timing Channel Through the Shared Host Memory Subsystem](https://arxiv.org/abs/2611.27115). arXiv:2611.27115, 2026.
6. S. B. Dutta et al. [Spy in the GPU-box: Covert and Side Channel Attacks on Multi-GPU Systems](https://doi.org/10.1145/3579371.3589080). ISCA, 2023.
7. Y. Zhang et al. [NVBleed: Covert and Side-Channel Attacks on NVIDIA Multi-GPU Interconnect](https://arxiv.org/abs/2503.17847). arXiv, 2025.
8. I. Baddour, D. S. Banerjee, S. K. Sanadhya. [SideLink: Exposing NVLink to Covert- and Side-Channel Attacks](https://doi.org/10.1007/s41635-026-00175-3). Journal of Hardware and Systems Security, 2026.
9. H. Naghibijouybari et al. [Constructing and Characterizing Covert Channels on GPGPUs](https://doi.org/10.1145/3123939.3124538). MICRO, 2017.
10. H. Naghibijouybari et al. [Rendered Insecure: GPU Side Channel Attacks are Practical](https://doi.org/10.1145/3243734.3243831). ACM CCS, 2018.
11. S. B. Dutta, H. Naghibijouybari, N. Abu-Ghazaleh, A. Marquez, K. Barker. [Leaky Buddies: Cross-Component Covert Channels on Integrated CPU-GPU Systems](https://arxiv.org/abs/2011.09642). arXiv, 2020.
12. [Exploiting Parallel Memory Write Requests for Covert Channel Attacks in Integrated CPU-GPU Systems](https://arxiv.org/abs/2307.16123). arXiv, 2023.

### AMD GPU 安全与架构

13. Z. Zhan et al. [Graphics Peeping Unit: Exploiting EM Side-Channel Information of GPUs to Eavesdrop on Your Neighbors](https://doi.org/10.1109/SP46214.2022.9833773). IEEE S&P, 2022.
14. A. Taneja et al. [Hot Pixels: Frequency, Power, and Temperature Attacks on GPUs and Arm SoCs](https://www.usenix.org/system/files/usenixsecurity23-taneja.pdf). USENIX Security, 2023.
15. [GPU.zip: On the Side-Channel Implications of Hardware-Based Graphical Data Compression](https://www.hertzbleed.com/gpu.zip/GPU-zip.pdf). IEEE S&P, 2024.
16. P. Giner et al. [Generic and Automated Drive-by GPU Cache Attacks from the Browser](https://www.rolandczerny.com/papers/asiaccs_24.pdf). ASIA CCS, 2024.
17. T. Sorensen, H. Khlaaf. [LeftoverLocals: Listening to LLM Responses Through Leaked GPU Local Memory](https://tyler-utah.github.io/files/leftoverlocals2024.pdf), 2024.
18. R. Levine et al. [SafeRace: Assessing and Addressing WebGPU Memory Safety in the Presence of Data Races](https://tyler-utah.github.io/files/saferace.pdf). OOPSLA/PACMPL, 2025.
19. S. Siddens et al. [Memory DisOrder: Memory Re-orderings as a Timerless Side-channel](https://arxiv.org/abs/2601.08770). arXiv:2601.08770, 2026.
20. A. Tee et al. [The MALL is Open: Exploring Shared Caches and Latency in AMD CDNA 3 GPUs](https://doi.org/10.1145/3731599.3767487). SC Workshops, 2025.
21. M. Wahlgren et al. [Dissecting CPU-GPU Unified Physical Memory on AMD MI300A APUs](https://arxiv.org/abs/2508.12743). arXiv, 2025.
22. AMD. [Instinct MI210 platform guide](https://instinct.docs.amd.com/projects/system-acceptance/en/latest/gpus/mi210.html) and [HIP hardware implementation: DMA engines](https://rocm.docs.amd.com/projects/HIP/en/docs-10.2.0/understand/hardware_implementation.html).
23. AMD. Security bulletins [SB-6010](https://www.amd.com/en/resources/product-security/bulletin/amd-sb-6010.html), [SB-6011](https://www.amd.com/en/resources/product-security/bulletin/amd-sb-6011.html), [SB-6013](https://www.amd.com/en/resources/product-security/bulletin/amd-sb-6013.html), [SB-6019](https://www.amd.com/en/resources/product-security/bulletin/amd-sb-6019.html), [SB-6026](https://www.amd.com/en/resources/product-security/bulletin/amd-sb-6026.html), [SB-7038](https://www.amd.com/en/resources/product-security/bulletin/amd-sb-7038.html).
24. Z. Zhang et al. [TunneLs for Bootlegging: Fully Reverse-Engineering GPU TLBs for Challenging Isolation Guarantees of NVIDIA MIG](https://doi.org/10.1145/3576915.3616672). ACM CCS, 2023.
25. C. Gu et al. [Behind Bars: A Side-Channel Attack on NVIDIA MIG Cache Partitioning Using Memory Barriers](https://www.usenix.org/conference/usenixsecurity26/presentation/gu-cheng). USENIX Security, 2026.
26. J. Wei et al. [Leaky DNN: Stealing Deep-learning Model Secret with GPU Context-switching Side-channel](https://doi.org/10.1109/DSN48063.2020.00031). IEEE/IFIP DSN, 2020.
27. J. Ahn et al. [Network-on-Chip Microarchitecture-based Covert Channel in GPUs](https://doi.org/10.1145/3466752.3480093). MICRO, 2021.
28. Y. Miao et al. [Veiled Pathways: Investigating Covert and Side Channels Within GPU Uncore](https://doi.org/10.1109/MICRO61859.2024.00088). MICRO, 2024.
29. H. Kim et al. [TIMESLICE-SANDWICH: A GPU Side-Channel Attack Exploiting Time-Sliced Scheduling](https://www.usenix.org/conference/usenixsecurity26/presentation/kim-hodong). USENIX Security, 2026.
30. H. Jin, Y. Guo, Z. Zhang. [Exploiting TLBs in Virtualized GPUs for Cross-VM Side-Channel Attacks](https://doi.org/10.14722/ndss.2026.231480). NDSS, 2026.
31. Z. Dan et al. [GhostAccess: Attacking the GPU on the Multi-tenant Cloud via CPU LLC under Unified Memory](https://www.shinan.info/wp-content/uploads/2026/10/micro2026-dan.pdf). MICRO, 2026.
32. R. Nazaraliyev, Y. Zhang, N. Abu-Ghazaleh. [PAGE404: Breaking GPU Isolation Through Hardware-assisted Page Migration](https://arxiv.org/abs/2610.20962). arXiv:2610.20962, 2026; accepted to IEEE S&P 2027.
33. Anonymous submission. [MIGraine: Practical Side-channel Attacks on NVIDIA Multi-Instance GPUs via Page Fault Contention](https://openreview.net/pdf/74302c22e698574262df31db68f68ec6a790229c.pdf). OpenReview manuscript, 2026; publication status to be checked.
