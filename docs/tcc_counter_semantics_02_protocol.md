# TCC 计数器语义校准 02

## 目标

在已有读、热点读、写、原子和 stride 实验基础上，测每个逻辑操作数增加时 `TCC_READ`、`TCC_REQ`、`TCC_BUSY` 的响应斜率，并用 `TCC_WRITE`、`TCC_ATOMIC`、`TCC_HIT`、`TCC_MISS` 交叉核对事件类别。

AMD 对 MI200 的公开定义是：`TCC_REQ` 统计 tag block 处的各类请求；`TCC_READ` 统计 L2 读请求；`TCC_BUSY` 统计 L2 忙周期。此实验进一步测这些计数对可控 HIP 操作的响应，不把 counter 值预先等同于源码层操作数。

## 同一 kernel 内的对照

全部目标行为由同一个 HIP kernel code object 根据运行时参数选择，避免不同 kernel 函数的代码对象差异。每种行为有同操作数的 `C` 寄存器计算控制；五种行为都以相同 sink 地址写一次结果。每个目标 dispatch 前运行独立 64 MiB scrub kernel。

| 标签 | 行为 |
|---|---|
| `C` | 寄存器计算控制，不访问目标数据 |
| `R` | volatile global load |
| `W` | global store |
| `AU` | 每个 active lane 对不同地址执行 atomicAdd |
| `AS` | 所有 active lane 对同一地址执行 atomicAdd |

每个条件的操作数为 1、32、256、4,096、65,536、262,144。`R/W/AU` 的相邻 active lane 地址相隔 128B；`AS` 固定竞争同一 word。不同操作数与每种操作的计数组合随机排序，每个进程重复四轮。

计数器分三组独立 profiler 采集：`TCC_READ/TCC_REQ/TCC_BUSY`、`TCC_READ/TCC_WRITE/TCC_ATOMIC`、`TCC_HIT/TCC_MISS/TCC_BUSY`。共 8 次独立重复 × 3 组，每组 120 个目标 dispatch，共 2,880 个测量 dispatch，另有同数目的 scrub dispatch。

## 分析方式

- `run_summary.csv` 保留每个独立 profiler 执行中四次重复观测的中位数和范围。
- `paired_effects.csv` 在同一重复内按操作数匹配 `C`，记录各操作减去控制后的差值及每逻辑操作差值。由于硬件计数器未必严格可加，差值用于对照，不直接称为每条指令的精确成本。
- `summary.csv` 汇总跨进程重复；`instance_vectors.csv` 保留 32 项计数向量。本轮按工作假设把这些位置解释为 TCC[0..31]，最后再用 ROCprofiler dimension metadata 补证编号关系。
- `TCC_BUSY` 保留 32 个实例的 raw cycle 总数，不换算成 GPU 利用率。`TCC_HIT/(TCC_HIT+TCC_MISS)` 也不直接当作传统缓存命中率。

## 解释边界

此实验可说明计数器对这些受控 workload 的响应以及响应是否随操作数增长；它不能单独定位请求合并发生在 CU、L1、互连或 TCC，也不测跨进程读取权限或攻击成功率。128B 地址间距用于隔离每个操作的 cache-line 地址，不代表一个源码操作严格等于一个 TCC 请求。
