# MI210 等读取量局部性基线 01

本批在 MI210/gfx90a 上完成 8 个独立进程运行，每轮丢弃 T/S/C 三次预热，保留各条件 10 次，共 240 次测量。每次读取输出均经过程序校验。实验版本为 7fa375e3d8919778d3484603453a0205849c0423。以下统计先求每轮每条件的中位数，再汇总 8 轮，百分比采用轮内 S/T 的配对变化。

两种读取使用同一段 64 MiB 数据，每个元素读取四次，源码定义的逻辑读取量均为 256 MiB。T 是每线程立即重复读取同一位置四次，S 是每线程扫描自己在整段数据中的位置后再次扫描。GPU 上多个 block 会并发调度，因此不能将 T 描述为全设备严格逐块处理，也不能将它的瞬时全设备工作集认定为一个 1 MiB tile。C 为计算型参考，只有少量输入输出请求，运行时间和工作量没有与 T/S 匹配。

| 指标 | T | S | 每轮 S/T 变化的中位数 |
|---|---:|---:|---:|
| HIP event 时间 | 258.639 µs | 336.278 µs | +29.8615% |
| profiler dispatch 时间 | 174.040 µs | 250.879 µs | +44.3524% |
| TCC_READ 总和 | 2,103,840.75 | 2,102,336.00 | −0.0717% |
| TCC_REQ 总和 | 2,120,224.75 | 2,118,720.00 | −0.0711% |
| TCC_BUSY 总和 | 8,612,448.75 | 12,815,958.00 | +48.7186% |
| TCC_BUSY / dispatch µs | 49,504.34 | 51,195.83 | +3.3973% |

**已经支持的结论是，相同逻辑读取量、近似相同 TCC 请求数下，访问顺序会稳定影响执行时间和 TCC_BUSY。** 8/8 轮的执行时间、累计 BUSY 和按 dispatch 时间归一化的 BUSY 差异方向均一致。单位 dispatch 时间差异的轮间范围为 +3.0973% 至 +3.7465%。本批发生在同一机器的一次 campaign，跨天、不同 GPU 和不同频率状态的泛化尚未测量。

## 计时修正

旧脚本使用 HIP event 时间计算 busy_per_ms。原始 profiler JSON 已包含同一 kernel 的 start_timestamp 和 end_timestamp，单位是纳秒。修正版保留旧指标用于追溯，并新增 dispatch_us 与 busy_per_dispatch_us。[ROCm 6.3.2 API 字段定义](https://rocm.docs.amd.com/projects/rocprofiler-sdk/en/docs-6.3.2/_doxygen/html/dispatch__counting__service_8h_source.html)

HIP event 时间与 profiler dispatch 时间的差值在 T、S、C 中均约 85 µs。差值来源尚未单独测量，不能全部归因于 profiler 开销。旧分母会改变归一化效果，使用它得到的 +14.6877% 应与 dispatch 分母得到的 +3.3973% 分开报告。两者都不等于设备利用率，也没有修正 GPU 频率变化。

累计 BUSY 增长与 kernel 持续时间增长接近。可以说差异很大程度伴随持续时间变化，但当前数据不足以给出严格的因果分解。剩余约 3.4% 也不能直接当作固定时间窗口监听时的信号强度。

归档中 counter metadata 对 TCC_BUSY 的具体描述为“Number of cycles we have a request pending. Not windowable.”。本分析保留这个语义提示，没有假定计数器累计区间与 dispatch 时间区间完全重合。因此 BUSY/dispatch_us 用作派生诊断量，其值不能用于计算严格的 kernel 忙碌比例。

## 对研究提案的含义

TCC_BUSY 的官方含义是 L2 busy cycles，TCC_READ 是 L2 read requests。本批未采集 TCC_HIT/TCC_MISS，因此尚不能断言 S 的 L2 miss rate 更高。L1、访存并行度、调度、缓存局部性和频率都可能参与形成观测结果。busy_per_read 也只是聚合忙周期与请求数之比，不代表单个请求延迟。[MI200 计数器定义](https://rocm.docs.amd.com/en/docs-6.0.0/conceptual/gpu-arch/mi200-performance-counters.html)

计算参考 C 的 dispatch 时间中位数为 56.040 µs，TCC_BUSY 为 95,295.25，TCC_READ 为 560。这说明计算参考与读取 kernel 的计数表现不同。由于 C 没有匹配时长，它还不能排除一般负载强度的影响。

本批是单进程 dispatch-counting，提供了访问模式机制基线。之前跨进程 device-counting 的 active/idle 结果属于另一种测量方式。两者结合支持继续研究，但尚未证明跨进程能够区分本批的 T/S 访问模式，也没有建立逐物理 TCC 的空间分辨率或秘密恢复。

environment.json 记录启动 Python 的 uid/euid 均为 46190、CapEff 为零且具备 /dev/kfd 读写访问。8 个 profile.log 没有出现此前 device-counting 的 SYS_PERFMON 警告。该日志差异不能用于推翻先前 device-counting 的降级警告。本批也未单独记录 profiler 子进程的能力集。

## 下一步最小补充

保留这两个读取 kernel，优先检查 TCC_HIT/TCC_MISS 的实际可用性和可同时采集的组合，补充 L2 命中/未命中证据。分别记录每次 kernel 的 dispatch 时间，并在不启用 profiling 时测量 HIP event 时间，用于检查 profiling 对时长的影响。若计数器需分组采集，应明确报告不同组来自重复运行，不能作为同一次 dispatch 的联合值。

机制基线之后，再验证同一 GPU 上两个自有进程之间对这两种访问模式的观察结果，并保留相同工作量与相同观察时长两种口径。固定工作量会产生不同执行时间，强行固定时间又会改变完成的工作量，这两种比较需要分别解释。当前低位映射逆向继续暂停。

## 离线复现

无需重新运行 GPU 实验。新输出目录必须不存在，以保存之前分析。

```bash
python3 scripts/analyze_locality_baseline.py \
  results/locality_baseline_01.tar.gz \
  --out results/locality_baseline_01_reanalysis
```

输出包含 analysis.txt、dispatches.csv、run_medians.csv 和 provenance.json。分析器直接读取 tar 中的数据，不解压或执行其中的内容。原始归档保持不变。每轮修正后的中位数另存于 [run_medians.csv](locality_baseline_01_run_medians.csv)。
