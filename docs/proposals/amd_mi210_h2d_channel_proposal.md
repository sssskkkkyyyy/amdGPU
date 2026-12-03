# AMD MI210 多GPU系统中跨GPU H2D DMA 时序信道研究

**阶段性研究 Proposal（讨论稿）｜2026年12月3日**

**建议汇报的核心问题：**在多 MI210 服务器中，一块 GPU 能否仅通过测量自己对 pinned host buffer 的 H2D 传输时间，识别另一块 GPU 的 H2D DMA 访问模式？如果可以，信号由传输粒度、PCIe 拓扑、主机内存/IOMMU，还是驱动与运行状态造成？它能否从合作式 covert channel 推进为对非合作 victim 的侧信道？

**提案主张：**现有结果已经显示一个有控制组支持的 MI210 同组跨 GPU 传输粒度时序效应。当前最有价值的工作不是单纯提高 bit/s 或移植 NVIDIA 实验，而是确定该效应的物理来源，并验证真实、非合作工作负载是否会泄露可推断的信息。

## 一、研究问题与目标

**总体目标：**系统刻画 AMD MI210 多GPU服务器中 pinned-memory H2D DMA 的跨GPU时序耦合，找出信号依赖的传输参数、设备拓扑和系统条件，并评估其安全影响。

**主要研究问题：**

1. 在总字节数、主机内存覆盖范围和平均 peer 传输速率相同的情况下，单次 DMA 粒度或拷贝次数是否会改变另一块 GPU 的 H2D probe 延迟？
2. 信号是否受 GPU 对、PCIe 分组、传输方向、pinned/pageable 内存和 CPU/NUMA 放置影响？哪些观测能区分 PCIe、IOMMU/主机内存与驱动/调度等候选来源？
3. 通过逐轮校准后，接收方能否在独立运行上稳定解码？更重要的是，非合作 victim 的真实传输模式是否能被动泄露活动、传输规模或数据相关状态？

本研究不预设信号一定来自 IOMMU page-walk，也不把 MI210 上复现一个已有 NVIDIA 工作视为最终贡献。机制与安全影响需要由后续对照实验支持。

## 二、相关工作与研究空缺

| 代表工作 | 已报告的信道与平台 | 对本提案的启示 |
|---|---|---|
| [Song 等，跨GPU共享主机内存时序信道](https://arxiv.org/abs/2611.27115) [1] | 机制研究使用两张 RTX 6000 Ada（无 NVLink），并在多GPU Blackwell 服务器上评估 victim；covert channel 以 D2H 大足迹突发/空闲编码，20 bit/s 近零错误，50 bit/s 仍可用，100 bit/s BER 约 9%。作者报告 Blackwell 上 H2D 方向不稳定。 | 这是最直接的参照。论文没有 MI210 评估，且 H2D 方向与其强信号的 D2H 方向不同。MI210 上的 H2D 拷贝粒度效应值得做机制与跨厂商验证。 |
| [Side 等，LockedDown](https://doi.org/10.1109/EuroSP53844.2022.00025) [2] | NVIDIA 虚拟化环境中的 host-GPU PCIe 争用，报告最高约 90 kbit/s；接收方的 pinned H2D probe 约 32 KiB，发送端用传输/空闲调制。 | 说明 PCIe 路径可以很快，但其同一物理 GPU 的虚拟化条件、小 probe 和 on/off 编码与本项目的跨物理GPU、64 MiB 等流量粒度编码不同。 |
| [Naghibijouybari 等，MICRO 2017 GPGPU covert channels](https://doi.org/10.1145/3123939.3124538) [3] | NVIDIA 同GPU上的缓存、功能单元和内存争用信道，通过并行子通道与 GPU 调度控制报告超过 4 Mbit/s。 | 速率来自 GPU 内部并行共享资源，不能直接作为跨GPU主机传输信道的目标值。 |
| [Zhang 等，NVBleed](https://arxiv.org/abs/2503.17847) [4] | NVIDIA 多GPU NVLink 争用信道报告约 70.59 kbit/s，错误率约 4.78%。 | NVLink 是专用高速 GPU-GPU 链路；本服务器的实验问题是 MI210 的 H2D 和主机路径。 |

AMD GPU 安全研究并非空白。例如，[Graphics Peeping Unit](https://doi.org/10.1109/SP46214.2022.9833773) 在 AMD 与 NVIDIA GPU 上研究物理 EM 侧信道；[Memory DisOrder](https://arxiv.org/abs/2601.08770) 报告 AMD/NVIDIA/Apple GPU 上可观察跨进程内存重排序信号，但其 16 bit/s covert-channel 演示是在 Apple M3 上，而非 AMD GPU [5,6]。因此，本提案的潜在空缺应限定为：**MI210 多GPU环境中，固定总流量与主机覆盖范围时的跨GPU H2D 传输粒度信号及其安全影响**。在投稿前仍需完成更系统的 AMD/ROCm 与 DMA 侧信道文献检索，避免过度声称“首次”。

## 三、已完成实验与阶段性证据

服务器有 **4× AMD Instinct MI210 GPU 和 4× AMD SmartSSD FPGA**。当前实验使用 MI210：GPU0 作 probe，GPU1 作同组 peer，GPU2 作跨组控制；GPU3 可在拓扑核实后用于额外复验。实验用 HIP `hipMemcpyAsync`、pinned host memory 和用户态程序；当前没有依赖修改内核或访问 victim 数据。

### 3.1 传输粒度的剂量响应

在同组 GPU1 上保持每个 peer batch 的总量为 64 MiB、主机覆盖范围为 64 MiB，并将 paced 速率控制在约 26.4 GB/s 时，probe 的中位延迟变化如下。每个条件 8 个独立运行，统计单位为完整运行。

| Peer 单次拷贝粒度 | Probe 中位延迟变化 | 95% run-bootstrap 区间 | 解释 |
|---:|---:|---:|---|
| 4 MiB | −0.121 μs | [−0.620, −0.035] μs | 没有可用的正向高延迟信号 |
| 8 MiB | +4.836 μs | [+4.757, +5.188] μs | 首次出现稳定正向效应 |
| 16 MiB | +8.047 μs | [+7.677, +8.387] μs | 效应继续增大 |
| 32 MiB | +9.669 μs | [+9.584, +11.517] μs | 接近饱和 |
| 64 MiB，paced | +10.287 μs | [+9.884, +10.843] μs | 与 32 MiB 差异很小 |
| 64 MiB，native | +11.678 μs | [+11.382, +12.686] μs | 较高实际速率带来较小额外变化 |

相同实验中，GPU2 跨组 64 MiB native 控制的中位变化为 −0.187 μs，sham 为 −0.001 μs。此前的 `copy_granularity_01` 也显示：同组单次 64 MiB 拷贝造成约 +10.18 μs 延迟，而 16 次 4 MiB 拷贝接近零。匹配总字节数和主机范围后，结果支持**单次传输粒度与同组拓扑共同参与信号形成**；但还不能确定它对应何种硬件资源。

### 3.2 受控信道与 BER 速率曲线

先前的 2 bit/s 解码实验使用相同的 64 MiB 总流量和主机范围：bit 0 为 16×4 MiB，bit 1 为 4×16 MiB。独立同组测试 8/8 轮全部正确；跨组和 sham 接近随机。peer 两种 bit 的实测速率约 26.378 与 26.399 GB/s，差异约 0.08%。

上述结果来自内部 campaign `copy_granularity_01`、`dma_size_sweep_01`、`granularity_channel_01` 和 `granularity_rate_sweep_01`，原始输出与分析脚本均已归档。10 bit/s 表示每 100 ms 编码一个逻辑 bit，每个符号仍传输 64 MiB；probe 本身每次 64 MiB H2D 测量约 2.3 ms。扣除两端 guard 后，每个 100 ms 符号约有三十多个 probe 样本。因此当前速率是为稳健解码选择的协议点，不代表 MI210 的物理传输极限，也不能和不同机制的小粒度、并行化通道直接比峰值。

最近的速率扫描共有 128/128 次成功运行。每档用 8 个奇数同组轮次训练阈值，在 8 个偶数同组轮次盲测；每档另有 8 个跨组和 8 个 sham 运行。结果为：

| 符号率 | 符号时长 | 同组盲测 BER（95% run-bootstrap 区间） | 跨组 BER | Sham BER |
|---:|---:|---:|---:|---:|
| 2 bit/s | 500 ms | 1.95% [0, 4.69%] | 50.00% | 50.00% |
| 4 bit/s | 250 ms | 0.78% [0, 2.34%] | 50.39% | 50.00% |
| 8 bit/s | 125 ms | 0.00% [0, 0%] | 50.39% | 50.00% |
| 10 bit/s | 100 ms | 17.97% [5.47, 35.94%] | 50.00% | 50.00% |

10 bit/s 的 BER 上升伴随跨运行的 probe 绝对基线漂移：有几轮的 bit 0 和 bit 1 延迟整体移到训练阈值之上。我对盲测特征作的事后、阈值无关诊断显示，同组每档 8 个测试轮的逐轮 AUC 均为 1.0，bit 间中位差仍约 8.2–8.6 μs。这支持“固定阈值跨运行失配”这一解释，但 AUC 是利用标签做的事后分析，不能当成在线解码性能。

**当前结论边界：**已演示的是发送方主动改变 H2D 拷贝粒度的受控 timing/covert channel，符号边界已知。它尚未证明非合作 victim 的秘密会改变传输模式，也未定位信号的确切来源。8 bit/s 的零错误结果只有 8 个独立测试运行，bootstrap 区间退化为零；不能据此宣称真实 BER 为零。

## 四、可检验假设与研究方案

### 4.1 研究假设

- **H1，粒度效应：**在总字节数、主机范围和实际 peer 速率匹配后，MI210 同组 H2D probe 延迟仍随单次 DMA 粒度变化；跨组与 sham 不出现相同效应。
- **H2，路径依赖：**信号幅度受 GPU 对、传输方向以及 pinned/pageable 路径影响；它可能不同于已发表 NVIDIA 平台上偏强的 D2H 信号。
- **H3，可解码性与漂移：**短 preamble 或只使用过去 probe 的基线校正可降低运行间阈值漂移，并提高 20 bit/s 以上的 held-out 解码性能。
- **H4，安全影响：**若真实 victim 的数据相关 H2D 访问模式触发同一机制，被动接收方可从自身 probe 中推断 victim 的活动或粗粒度传输状态。

这些假设可被实验否定。若只有合作编码可解码，研究结论应保留在受控信道，不应上升为 victim-secret leakage。

### 4.2 分阶段实验

| 阶段 | 实验设计 | 主要产出与继续条件 |
|---|---|---|
| A. 稳定校准与速率 | 增加已知的短 preamble；并行报告跨轮固定阈值和逐轮校准阈值。先测 20 bit/s，再视 BER 与样本数扩展至 50 bit/s；之后再考虑更高符号率。 | 在同组独立运行上报告 BER、run-bootstrap 区间、净 payload rate；跨组与 sham 保持随机水平。每档至少 12–20 个独立测试运行用于最终结论。 |
| B. 机制区分 | 方向 H2D/D2H；粒度 4–64 MiB；总字节数与 footprint 分别匹配/变化；pinned 与 pageable；GPU0/1 同组、GPU0/2 跨组，并在核实拓扑后用 GPU3 复验。随机化条件顺序并记录实际速率、CPU 亲和性、NUMA、温度/频率和 ROCm 版本。 | 得到信号对粒度、footprint、吞吐、方向和拓扑的响应图；确定哪些候选机制仍需进一步控制。 |
| C. 非合作 victim 侧信道 | 让独立 victim 进程执行正常但访问模式可控的 H2D 工作负载；例如让稀疏/稠密或两种输入条件对应不同的传输结构。攻击端只测自己的 probe。训练/测试按完整 victim 运行隔离，预测锁定后再揭示标签。 | 先证明活动或粗粒度访问模式可在 held-out runs 推断，再决定是否做更实际的 workload 与秘密相关属性；保留 topology 和 sham 控制。 |
| D. 可选 FPGA 泛化 | 若 SmartSSD FPGA 的 DMA 接口和实验权限允许，用它作为独立 DMA agent，测试信号是否依赖 GPU 的 SDMA 路径。 | 区分 GPU 专有路径与共享主机 DMA/内存路径；不作为前面阶段的前置条件。 |

### 4.3 测量与统计规范

完整运行是独立统计单位；同一运行内的多个符号/窗口作为相关样本处理，不按独立 bit 扩大样本量。条件顺序随机化，训练与测试按完整运行划分，sham 使用随机伪标签。主要指标包括 paired probe latency shift、held-out AUC、BER 及 run-bootstrap 区间；同时报告真实 H2D 速率和校准开销。对于有 preamble 的信道，必须同时给出原始符号率和扣除校准开销后的净 payload rate。阈值与任何基线估计都不能使用测试标签或未来 probe 样本。

候选机制可能包括 PCIe/根端口共享、IOMMU page-walk、主机内存控制器争用、驱动/SDMA 序列化和频率变化。首轮依靠用户态拓扑、方向、内存类型、CPU/NUMA、matched-throughput 等对照逐步排除。IOMMU on/off 等需要管理员或重启的控制可作为后续协作项，不作为首阶段的运行前提。

## 五、预期贡献、风险与研究边界

**可能形成的贡献：**

1. 对 MI210 多GPU系统的 H2D DMA 传输粒度效应进行可复现的 matched-traffic 定量刻画，而不只报告一次跨厂商复现。
2. 通过方向、拓扑、footprint、速率和内存类型的控制，确定该效应能否与已报道的共享主机内存 footprint 通道区分，并收紧可能机制。
3. 若阶段 C 成功，展示非合作 victim 的传输活动或数据相关访问模式会泄露给另一 GPU 上的无特权 probe；若不成功，也能界定这种信道的适用负载与失效边界。
4. 用 4× MI210 验证设备拓扑对隔离的影响；在接口可用时，利用 4× SmartSSD FPGA 做跨 DMA agent 的泛化实验。

**主要风险与应对：**现有信号可能来自服务器拓扑或驱动行为，而非 MI210 固有结构。应先做设备顺序核实、同组/跨组和 GPU3 复验，再讨论硬件归因。固定绝对阈值受运行漂移影响，采用独立 preamble/因果滚动基线并同时保留原始阈值结果。真实 victim 的传输可能过于短暂或稀疏，先用合成但非合作的 victim 映射泄漏工作区间，再考虑更复杂的服务 workload。所有机制结论都要用多轮独立运行和负控制支撑。

**明确不主张：**目前不声称已恢复 victim 秘密；不把 MI210 的 10 bit/s 结果说成硬件上限；不以与同GPU cache/SM channel 的峰值速率作直接性能排名；在完成系统文献检索前不声称“首个 AMD GPU 侧信道”。

## 六、建议的汇报结论与需要老师指导的事项

建议将课题主线定为：**AMD MI210 多GPU H2D DMA 传输粒度时序信道的机制与安全影响**。目前的强证据是同组设备、匹配总量/footprint/平均速率下的粒度剂量响应，以及受控盲标签解码；最重要的未解问题是机制和真实 victim 泄漏。

建议请老师指导两点：

1. 是否同意以“机制验证 + 非合作 victim 侧信道”作为主贡献，把 covert-channel bit rate 当成评估指标而非唯一目标？
2. 是否可以协调管理员提供一次 IOMMU/NUMA 等系统级机制控制？若暂时不能，项目仍可先完成用户态拓扑、方向、footprint、pinned/pageable 与 calibrated-decoder 实验。

## 参考文献

1. Wei Song, Yuxin Cao, Christy Jie Liang, Xi Zheng, Leo Yu Zhang, Xiao Cheng. “A Footprint-Sensitive Cross-GPU Timing Channel Through the Shared Host Memory Subsystem.” arXiv:2611.27115, 2026. [论文全文](https://arxiv.org/abs/2611.27115)。
2. Mert Side, Fan Yao, Zhenkai Zhang. “LockedDown: Exploiting Contention on Host-GPU PCIe Bus for Fun and Profit.” IEEE EuroS&P, 2022, pp. 270–285. [DOI](https://doi.org/10.1109/EuroSP53844.2022.00025)。
3. Hoda Naghibijouybari, Khaled N. Khasawneh, Nael Abu-Ghazaleh. “Constructing and Characterizing Covert Channels on GPGPUs.” MICRO-50, 2017, pp. 354–366. [DOI](https://doi.org/10.1145/3123939.3124538)。
4. Yicheng Zhang et al. “NVBleed: Covert and Side-Channel Attacks on NVIDIA Multi-GPU Interconnect.” arXiv:2503.17847, 2025. [论文全文](https://arxiv.org/abs/2503.17847)。
5. Zihao Zhan et al. “Graphics Peeping Unit: Exploiting EM Side-Channel Information of GPUs to Eavesdrop on Your Neighbors.” IEEE S&P, 2022, pp. 1440–1457. [DOI](https://doi.org/10.1109/SP46214.2022.9833773)。
6. Sean Siddens et al. “Memory DisOrder: Memory Re-orderings as a Timerless Side-channel.” arXiv:2601.08770, 2026. [论文全文](https://arxiv.org/abs/2601.08770)。
