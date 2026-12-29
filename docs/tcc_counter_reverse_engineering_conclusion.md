# MI210 TCC 计数器跨进程可观测性：当前逆向结论

日期：2026-12-29。状态：**阶段性、有明确边界的结论**，用于论文前半部分
（TCC 计数器与缓存逆向）。不是“所有文档计数器均已完成同等强度确认”的最终结论。

## 结论摘要

在 MI210（gfx90a）的 ROCm device-counting 路径下，对 CLI inventory 列出的
49 个 TCC 硬件计数器名称逐项进行了跨进程 active/idle 筛选：

- 42 个可以完成采集；
- 7 个为 `collection_failed`（不是零值、不是不可见）；
- screen_02 的 42 个中，10 个出现统计分离；
- 对其中 10 个有分离的计数器加 8 个代表性零值计数器，做了 mixed/sham
  确认（每个 counter：4 mixed + 4 sham，共 144 runs；mixed 全部通过
  victim read/write/copy/atomic dispatch 验证）；
- confirm 状态：6 个 `confirmed_mixed_response`，3 个 `weak_or_mixed`，
  1 个 `not_confirmed`，8 个 `all_zero`。

因此，当前可以稳健支持的是：

1. `TCC_BUSY`：确认的强跨进程信号；
2. `TCC_EA_RDREQ_LEVEL`：确认的中等量级跨进程信号；
3. `TCC_CYCLE`：时钟型计数，总体可见但确认中有 1/4 mixed run 出现全零
   dropout，只适合作为 busy-fraction 的时钟归一化项，并且每次要检查
   `cycle > 0`；
4. `TCC_UC_REQ`、`TCC_MISS`、`TCC_EA_RDREQ`、`TCC_EA_RD_UNCACHED_32B`：
   虽经 4/4 mixed 确认有统计分离，但 active 增量仅 2–4 counts/20 ms，
   而且数值相同/疑似别名，不能作为独立有效指纹特征；
5. `TCC_REQ`、`TCC_READ`、`TCC_EA_RDREQ_DRAM`：弱、不一致或未确认；
6. 代表性 `TCC_WRITE`、`TCC_ATOMIC`、`TCC_HIT`、`TCC_STREAMING_REQ`、
   `TCC_WRITEBACK`、`TCC_TAG_STALL`、`TCC_EA_WRREQ`、`TCC_EA_ATOMIC`：
   在 dispatch 验证通过的情况下仍全部为零，当前 device-counting 路径下不可用。

## 可直接使用的论文表述

> 在 MI210 的 ROCm device-counting 路径下，对 CLI inventory 列出的 49 个
> TCC 硬件计数器名称逐项进行了跨进程 active/idle 筛选：42 个可完成采集，
> 7 个采集失败。对其中 10 个出现统计分离的计数器和 8 个代表性零值计数器
> 进一步做 mixed/sham 确认（各 4 个独立 run，并验证 mixed victim 的
> read/write/copy/atomic dispatch）：
>
> - `TCC_BUSY` 确认具有强且稳定的跨进程响应；
> - `TCC_EA_RDREQ_LEVEL` 确认有中等量级响应；
> - `TCC_CYCLE` 是时钟型计数，3/4 个 mixed run 有强响应，1 个 run 出现
>   全零异常，需要每 run 做 cycle>0 的检查；
> - `TCC_UC_REQ`、`TCC_MISS`、`TCC_EA_RDREQ`、`TCC_EA_RD_UNCACHED_32B`
>   有确认响应但仅 2–4 个计数/20 ms，不宜作为独立有效特征；
> - `TCC_REQ`、`TCC_READ`、`TCC_EA_RDREQ_DRAM` 响应弱或不一致；
> - 代表性 `TCC_WRITE`、`TCC_ATOMIC`、`TCC_HIT`、`TCC_STREAMING_REQ`、
>   `TCC_WRITEBACK`、`TCC_TAG_STALL`、`TCC_EA_WRREQ`、`TCC_EA_ATOMIC`
>   在 dispatch 验证通过的情况下仍全部为零。

这是较扎实的阶段结论，但不是“所有文档 counter 都已经完整定性”。

## 证据文件

- screen_02：`docs/tcc_counter_scope_screen_02_analysis.md`；
  原始结果 `results/tcc_counter_scope_screen_02/counter_scope_analysis/`。
- confirm_01：`docs/tcc_counter_scope_confirm_01_analysis.md`；
  原始结果 `results/tcc_counter_scope_confirm_01/counter_scope_confirm_analysis/`。
- 确认协议：`docs/tcc_counter_scope_confirm_protocol.md`。

## 边界与尚未补齐的部分

- 当前只覆盖 **TCC 类硬件计数器名称**，没有测试全部 GPU counter
  类别（SQ/TCP/TA/TD/GRBM 等）；
- “49 个”来自 CLI inventory 对名称的枚举，不是对所有派生 metric/别名
  的穷举；
- mixed/sham 确认只覆盖 18 个关键 counter；其余 24 个 screen all-zero
  counter 仍只有 screen 的 2 个 run，没有同等强度的 4+4 复验；
- 7 个 collection-failed 名称尚未逐个查清失败原因；
- `TCC_CYCLE` 的偶发全零 run 尚未完成独立复现；
- 结论限同 host、同 account、具有 GPU 设备访问权限的 device-counting
  观察；不代表跨租户访问或逐进程归属。

## 对指纹部分的含义

三-counter workload 指纹中，`TCC_BUSY` 是主特征；`TCC_CYCLE` 作为
busy-fraction 的时钟归一化（带零值保护）；`TCC_EA_RDREQ_LEVEL` 作为可选
读并发特征。其他候选即使有极微弱统计响应，也不加入主特征集。
v2 指纹的 further replication 与 v1/v2 采集基线对照另行记录。
