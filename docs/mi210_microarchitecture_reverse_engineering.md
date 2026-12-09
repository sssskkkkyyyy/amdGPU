# MI210 微架构事实、未知项与逆向路线

更新日期：2026-12-10

## 研究判断

应该先建立可验证的 MI210 微架构模型，再研究攻击。当前 `tcc_probe_01` 证明了同一张 MI210 上的合成 GPU 活动与探测延迟有关，但没有证明 TCC 通道映射、同通道争用或可用的隐蔽信道。下一阶段的目标应是找出“什么地址访问会到达哪些 TCC 实例，以及这种分布如何影响另一个进程”，而不是继续扩大偏移盲扫。

这里的“逆向”限定为通过公开资料、ROCm 计数器和可重复微基准推断可观测的结构与规则；暂不涉及芯片物理层、固件漏洞或未经授权的受害程序。

## 怎样把白皮书缺口变成研究问题

白皮书是架构概览，不承诺公开全部实现细节。因此“白皮书没写”只能提供问题线索，不能直接算作漏洞、贡献或文献空白。候选点还要能通过实验区分不同解释，并且要核对已有论文是否已经回答。

| 候选缺口 | 可检验问题 | 当前优先级 |
|---|---|---|
| TCC 地址 hash 未公开 | 给定 MI210 上一组 GPU 地址，能否预测访问分别落到哪些 TCC 实例？基址、步长、分配变化会怎样影响分布？ | **最高**。ROCm 文档明确说 MI2xx 有 32 个 TCC 通道、256B 地址交错和 hash 路由，但没给出完整映射；逐实例 TCC 计数器可作为实验观测量。 |
| 通道间服务与争用细节未展开 | 控制总请求量后，预计落在相同 TCC 的两个访问流，是否比落在不同 TCC 的流产生更大延迟或 busy 差异？ | **第二**。这是把架构行为和安全影响连接起来的必要实验，需先有可复现的映射。 |
| 复制引擎与主机路径依赖运行时和平台 | HIP H2D/D2H 复制实际使用哪些 SDMA 引擎/队列，CPU/PCIe/Infinity Fabric 拓扑如何改变争用？ | **备选**。如果 TCC 映射测量受阻或争用没有选择性，再转到数据传输路径。 |
| LDS bank 结构 | 不同 LDS 访问模式是否有 bank 冲突？ | 结构已在 ISA 文档中有较多说明，易做性能校准，但“发现 bank 冲突”本身新意较弱；当前不作为第一入口。 |

## 与已有安全研究的边界

- [Spy in the GPU-box](https://arxiv.org/abs/2203.15981) 已在 NVIDIA DGX-1 上逆向多 GPU L2 行为，并展示跨 GPU 的 L2 covert/side channel。它不是 MI210 工作，但意味着“在 AMD 上复现一个多 GPU L2 信道”本身很难构成充分贡献。
- [Probing Vulnerabilities in GPU Shader Execution](https://doi.org/10.1109/DICCT61038.2024.10532862) 的公开摘要报告了在 NVIDIA 和 AMD GPU 上用 CUDA/OpenCL 展示 timing、contention、access-pattern 类 shader 侧信道。因此也不能把“AMD GPU 存在侧信道”作为新发现。仅凭摘要尚不能确认其具体 AMD 型号、是否研究 MI200/MI210，或是否分析 TCC 逐实例映射；在定 novelty claim 前仍须取得全文并核对平台表与方法。

由此，最有希望的贡献形态不是“把 NVIDIA 攻击移植到 AMD”，而是：**逆向并实测 CDNA2 MI210 的 TCC 路由/服务行为，证明它如何跨进程形成可测干扰，再评估这种 AMD 特有结构知识能否支持不依赖 profiler 的攻击。** 这仍是待验证的研究假设；如果映射和干扰都没有稳定的通道选择性，应及时改换机制。

## 目前已知的相关结构

| 层级 | 已知信息 | 对本研究的意义 |
|---|---|---|
| GPU 封装 | MI210 是单 GCD 的 PCIe 加速卡；本服务器有 4 张 MI210。设备枚举记录为 gfx90a。 | 每张卡可作为独立实验对象；跨卡路径仍要根据服务器拓扑确认。 |
| 执行单元 | MI210 有 104 个启用的 CU，wavefront 宽度为 64。 | 同卡并发 kernel 可能发生 CU、wave 调度和执行资源争用，需设 compute-only 对照。 |
| LDS | 每 CU 有 64 KiB LDS，按 32 个 bank 组织。bank 冲突是一个可测的 CDNA2 结构，但属于 CU 内资源，不应与 TCC/L2 混为一谈。 | 可作为后续独立的 AMD 微架构侧信道候选；当前项目优先验证 TCC。 |
| L1 | ROCm 规格列出每 CU 的向量 L1、标量 L1，以及每两个 CU 共享的指令缓存。 | 访问是否命中 L1 会改变是否向 L2 发请求；实验必须控制工作集和缓存行为。 |
| L2 / TCC | 每 GCD 的 L2 容量为 8 MiB、16 路组相联；MI2xx 有 32 个 TCC/L2 通道，文档描述 256B 地址交错。地址到通道由 hash 决定，公开资料没有给出完整 hash 函数。L2 被设备上的多个 CU 共享。 | 这是当前最直接的逆向目标。256B 是交错粒度线索，不能据此直接把 `地址 / 256` 算成通道号。 |
| HBM | MI210 配有 64 GiB HBM2e，标称带宽 1.6 TB/s。L2 未命中的请求会向下游内存路径转发。 | 要区分 L2 命中争用、HBM 流量和更下游链路争用。 |
| 主机与拷贝引擎 | MI210 使用 PCIe；ROCm/HSA 提供 SDMA 引擎信息及显式选择复制引擎的接口。HIP 实际采用哪个引擎、引擎队列如何分配，取决于运行时和平台配置。 | 若 TCC 路线不成立，可再研究 SDMA/PCIe 数据传输路径；不能仅凭 `HSA_ENABLE_SDMA` 推断实际路径。 |
| 可观测计数器 | MI200 文档列出按实例编号的 `TCC_REQ[n]`、`TCC_BUSY[n]`、命中、未命中、读写等计数器，实例范围为 0–31。 | 计数器可作为逆向映射的实验仪器；须先确认服务器上的 ROCm profiler 能否读取、是否按实例输出。最终攻击评估不能依赖攻击者可读这些计数器。 |

官方资料没有公开 MI210 的完整 TCC 地址 hash、替换/分配细节、进程间 TCC 资源隔离策略或该服务器的实际 SDMA/PCIe 路径。上述项目应保持为待检验问题，不能从通用架构图直接推断。

## 已有实验提供了什么证据

`tcc_probe_01` 对 32 个候选 victim 偏移和 32 个 probe 偏移做了筛查。活动与空闲的探测延迟差普遍明显，sham 对照接近零；但对同一个 victim 偏移，几乎所有 probe 偏移都受到相似影响，没有形成清楚的偏移选择性图样。每个矩阵组合只有 4 个独立 run，而且上传归档损坏，原始数据不完整。

因此当前证据支持“同卡活动可影响探测时延”，不支持“这些偏移对应特定 TCC 通道”或“已找到 TCC 隐蔽信道”。广泛影响也可能来自 CU 调度、整体 L2 带宽、HBM 流量、时钟变化等。详细结果见 [tcc_probe_01 分析](tcc_probe_01_analysis.md)。

随后完成的 `tcc_map_calibration_02` 在 8 个独立 run 中采集 1,232 个 dispatch，并对 read/control 复用了同一个 kernel 对象。616 对中 612 对的 `TCC_READ` 总差精确匹配输入地址数，另外 4 对只差 −1 或 +2；校正后的输入差值分布有效实例数为 28.55–32/32。然而 base-offset 差值向量跨 run 余弦中位数为 0，且计数 JSON 不含每个值对应的硬件 TCC index。因此本轮改善了计数基线，但仍未发现稳定的地址选择性映射。详见 [calibration 02 分析](tcc_map_calibration_02_analysis.md)。

`tcc_single_line_01` 随后用所有 lane 重复访问单地址作为正对照，获得了首个地址选择性结果：32 个相隔 256 B 的候选偏移，在 8/8 个 run×allocation 中覆盖 32 个不同的 dominant profiler ordinal；同一地址两次重复的 ordinal 配对一致率为 93.4%。但同一相对偏移跨同 run 的两个 allocation 仅 50% ordinal 一致，跨 run 仅 41.7%。因此现阶段可说“单地址 profile 对偏移敏感且 allocation 内一一覆盖”，不能说已恢复可复用 hash 或知道物理 TCC ID。完整分析见 [tcc_single_line_01](tcc_single_line_01_analysis.md)。

高位扫描 [tcc_address_bits_01](tcc_address_bits_01_analysis.md) 把这条线推进了一步：在 4 个完整 run、两个 2 MiB 对齐 allocation 中，单独翻转 bit 16–20 都使 dominant ordinal 在所有或几乎所有嵌套配对中改变，bit 13–15 的变化则接近重复噪声。bit 20 的 128 个嵌套比较全部改变 dominant ordinal，其中 121 个符合 XOR4；总 `TCC_READ` 差值中位数为 0、范围 −2 到 +2。`TCC_REQ` 差值与 `TCC_READ` 完全相同，不能算独立佐证。数据支持“高地址位改变逐实例 counter profile”的经验观察，但 run 独立单位只有 4，且 profiler ordinal 与物理 TCC ID / GPU 物理页映射尚未关联。

独立确认 [tcc_address_bits_02](tcc_address_bits_02_analysis.md) 使用 8 个新 run 和全部 32 个 256 B residue 复现了 bit20：1,024/1,024 个嵌套配对改变 dominant ordinal，955/1,024 呈 XOR4，8 个 run 的 XOR4 比例为 87.5%–96.1%；翻位前后总 `TCC_READ` 差值仍仅在 −2 到 +2 之间。bit13 负对照只有 61/1,024 改变，profile 距离接近重复噪声。故当前已有可重复的 **bit20 相对 ordinal 变换**，但绝对 ordinal 跨 allocation/run 并非完全稳定，不能把它直接称为物理 TCC hash。

随后 [tcc_address_bits_03](tcc_address_bits_03_analysis.md) 补齐 bit16–19。全局 ordinal XOR 众数对这些位不稳定，但按基准 dominant ordinal 条件化后，bit16–20 各自形成 32 态 involution，五个映射两两交换并生成单一 32 态轨道。留一完整 run 预测 dominant ordinal 的中位准确率为 93.8%–95.3%。这与隐藏的五位二进制坐标相容，是目前最强的映射逆向线索。关键限制是它只预测 dominant ordinal：第二 ordinal 的转移准确率只有约 2%–5%，因此还不能解释完整 TCC profile 或宣称恢复了物理 hash。

## 未知结构与待回答问题

1. **TCC 地址映射：** 256B 交错之上实际 hash 哪些地址位？GPU 虚拟地址、分配基址或物理页映射是否会改变映射？不同分配、进程和运行之间是否稳定？
2. **TCC 请求行为：** 可控的访问模式能否让请求集中到少量 TCC 实例？工作集命中 L1、命中 L2、落到 HBM 时，各实例的请求和 busy 计数怎样变化？
3. **争用机制：** 两个进程同卡运行时，已映射到相同 TCC 的访问是否比映射到不同 TCC 的访问产生更强、更局部的干扰？延迟变化是否其实由 CU 调度或总带宽解释？
4. **边界与计量：** 服务器是否允许读取 per-instance TCC 计数器？计数器能否隔离到单个进程/进程窗口，采集是否会改变被测时序？
5. **数据移动路径：** 若研究转向主机传输，复制实际经过哪些 SDMA 引擎/队列、PCIe 根端口或 Infinity Fabric 链路？同组/跨组关系需以本服务器拓扑为准。

## 逐阶段逆向计划与进入下一阶段的条件

### 阶段 0：固定平台事实

记录 ROCm、内核与驱动版本、GPU BDF、PCIe/Infinity Fabric 拓扑、设备可见性、可用 profiler 版本和 TCC 计数器权限。核对 `TCC_*[0..31]` 是否能在单进程微基准中逐实例读取；记录计数器采集对运行时间的影响。

**通过条件：** 得到可复现的平台清单，并确认能否使用 per-instance TCC 计数器。若计数器不可用，仍可做性能微基准，但映射结论必须降级为间接证据。

### 阶段 1：校准缓存层级

用单进程、单 GPU 的 HIP 微基准逐步改变工作集大小、访问步长和访问模式；分别构造预计留在 L1、L2、超出 L2 的访问。记录延迟分布和可用的 L1/TCC/HBM 计数器。先确认基准自身访问确实产生预期层级的请求。

**通过条件：** 能稳定区分缓存驻留与下游内存流量，并且重复分配、重复运行结果相近。未过这一关前，不解释双进程争用结果。

### 阶段 2：用 TCC 计数器反推地址映射

在单进程中固定访问总量，只改变分配基址偏移、地址步长和工作集；逐个读取 32 个 TCC 实例的请求分布。先用少量、预先定义的地址模式验证趋势，再扩展扫描。对每种模式做多次独立分配和重复运行，以判断映射是地址位规律还是分配/页面相关。

**通过条件：** 有一组可重复的输入地址模式，能以逐实例计数器区分 TCC 分布；映射在独立运行或明确限定的分配条件下复现。只有时延高低而没有实例证据，不算确认了通道映射。

### 阶段 3：确认通道争用与进程边界

依据阶段 2 的映射，预先选择少量“预计重叠”和“预计分离”的地址模式，在两个独立进程间做交错测量。固定访问量、kernel 数量和占用，加入 compute-only、L2-resident、HBM-bound 与 sham 对照；同时记录探测时延及可用 TCC 计数器。

**通过条件：** 重叠组相对分离组出现可重复且与 TCC 实例负载对应的差异，且 compute-only、sham 和总流量对照解释不了该差异。统计重复单位是完整独立 run，不是 run 内窗口。

### 阶段 4：再评估安全攻击

只有阶段 3 成立后，才把映射到的资源争用转成受控 bit 编码实验。攻击者只用计时信号解码，不把 profiler 计数器当作攻击输入；预先固定解码方向和阈值，在独立留出运行上报告 BER/准确率、有效速率、误报率和跨分配稳定性。随后再判断这种能力对真实共享 GPU 场景是否有安全意义。

**攻击进入条件：** 已有可解释的 AMD/CDNA2 结构机制、独立重复的同通道/异通道差异、负对照接近随机，并在不依赖计数器的留出数据上成功解码。若阶段 3 没有通道选择性，应停止 TCC 隐蔽信道路线，转查广义同卡活动检测或 SDMA/主机传输路径。

## 当前最值得做的下一步

阶段 0 已通过：`tcc_counter_smoke_01` 在 `fpga05` 的 MI210 / `gfx90a` 上以 ROCm 6.3.4 成功采集 `TCC_REQ` 和 `TCC_BUSY`，每个 kernel 的输出包含 32 个实例值。详见 [smoke test 分析](tcc_counter_smoke_01_analysis.md)。这确认了普通用户可用的计数器采集路径；全顺序访问结果近乎均匀，不是地址映射发现。

可行性侦察 [tcc_feasibility_01](tcc_feasibility_01_analysis.md) 的多地址聚合结果近乎均匀；单地址和高位扫描后来显示了 allocation 内地址敏感 profile。当前应先运行 [tcc_address_bits_04](tcc_address_bits_04_protocol.md)：用 03 的冻结映射对全新 allocation 和 8 个新 run 做预注册的逐项预测，不允许在测试批次重新拟合。只有冻结预测复现，才进入小规模同卡竞争实验；而且需要先解释映射只覆盖 dominant ordinal、未覆盖 profile 第二分量的问题。ordinal 仍未和物理 TCC ID 对应；目前没有通道竞争或信道结果。

## 资料来源

- AMD，[CDNA 2 架构白皮书](https://www.amd.com/content/dam/amd/en/documents/instinct-business-docs/white-papers/amd-cdna2-white-paper.pdf)：MI210/GCD、CU 和 L2 组织。
- AMD ROCm，[GPU 架构硬件规格](https://rocm.docs.amd.com/en/latest/reference/gpu-specs.html)：MI210 的 CU、wavefront、LDS、L1/L2 与寄存器规格。
- AMD ROCm Omniperf，[L2 cache (TCC)](https://rocm.docs.amd.com/projects/omniperf/en/docs-6.2.1/conceptual/l2-cache.html)：MI2xx 32 个 TCC 通道、256B 地址交错、hash 路由及共享关系。
- AMD ROCm，[MI200 性能计数器](https://rocm.docs.amd.com/en/docs-6.0.0/conceptual/gpu-arch/mi200-performance-counters.html)：TCC 逐实例请求、busy、命中和未命中计数器。
- AMD ROCm，[rocprofv3 与 rocprofv3-avail 文档](https://rocm.docs.amd.com/projects/rocprofiler-sdk/en/latest/how-to/using-rocprofv3-avail.html)：检查可用硬件计数器、计数器组合及逐实例 JSON 输出。
- AMD ROCm，[rocprofv3 counter collection](https://rocm.docs.amd.com/projects/rocprofiler-sdk/en/docs-6.3.3/how-to/using-rocprofv3.html)：ROCm 6.3.x JSON 计数器集合格式。
- AMD，[MI200 CDNA2 ISA 参考](https://www.amd.com/content/dam/amd/en/documents/instinct-tech-docs/instruction-set-architectures/instinct-mi200-cdna2-instruction-set-architecture.pdf)：LDS bank 结构与 CDNA2 指令信息。
- AMD ROCm，[ROCr Agent 信息 API](https://rocm.docs.amd.com/projects/ROCR-Runtime/en/docs-6.3.2/api-reference/api.html)：查询 SDMA 引擎信息的接口。
