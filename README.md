# AMD MI210 GPU 共享资源与传输安全实验

下一批跨进程访问模式测试见 [运行协议](docs/tcc_pattern_visibility_01_protocol.md)。现有 runner 支持 `read_t/read_s/sham` 和 1/16/64 MiB 工作集，默认每个条件 8 个完整进程运行，并自动生成统一归档。

最新批次为 [locality_matrix_01](docs/locality_matrix_01_protocol.md)，一次运行覆盖 4 种工作集、普通计时和两组计数器，默认 192 个任务、17,280 次有效测量。包含组合预检查、单计数器回退、断点续跑、自动分析和统一归档。启动、进度检查与回传方式见协议。

本地维护代码，通过 Git 同步到 Linux ROCm 服务器运行。仓库原有 H2D/D2H 传输隔离实验，并新增 MI210 CDNA2 TCC/L2 地址偏移争用筛查。硬件访问和时间测量均在服务器进行。

## 32 路 per-instance TCC_REQ / TCC_BUSY 可行性门

已证明的是聚合 `TCC_BUSY` 跨进程信号（1 bit/s blind pattern，以及 2 bit/s active/idle）。`TCC_REQ` 在 device-counting 下的历史结果与 `TCC_READ` 几乎相同且数值异常，不能直接当作请求级计数器。现在用同一个 8 KiB 对齐、32 地址 victim 分别测试两个 per-instance 计数器，判断能否从“聚合单路”推进到“32 路并行”。

`scripts/run_tcc_req_32lane.py` 现在支持：

    --counter TCC_REQ
    --counter TCC_BUSY

两种计数器都用同一个 `build/tcc_device_counter_probe` 接收端和 `--fast-instances`，读取 32 个 `VECTOR_SLOT`；目标地址窗口为 8 KiB 对齐，实际申请 24 KiB 后取对齐窗口。先做 sampler smoke：

```bash
python3 scripts/run_tcc_req_32lane.py --counter TCC_REQ --sampler-smoke-only \
  --device 0 --out results/tcc_req_smoke
python3 scripts/run_tcc_req_32lane.py --counter TCC_BUSY --sampler-smoke-only \
  --device 0 --out results/tcc_busy_smoke
```

再分别运行完整 campaign：

```bash
python3 scripts/run_tcc_req_32lane.py --counter TCC_REQ --device 0 \
  --runs-per-group 8 --payload-slots 128 --calibration-repeats 4 \
  --slot-ms 50 --period-us 1000 --loads-per-lane-dispatch 128 \
  --dispatches-per-slot 64 --seed 20261223 \
  --out results/tcc_req_32lane_02
python3 scripts/run_tcc_req_32lane.py --counter TCC_BUSY --device 0 \
  --runs-per-group 8 --payload-slots 128 --calibration-repeats 4 \
  --slot-ms 50 --period-us 1000 --loads-per-lane-dispatch 128 \
  --dispatches-per-slot 64 --seed 20261223 \
  --out results/tcc_busy_32lane_01
```

判读看 `analysis.txt` 和 `run_summary.csv`：每个独立 run 的地址→`VECTOR_SLOT` 校准是否 bijective、held-out payload BER、sham BER，以及对 `TCC_BUSY` 和 `TCC_REQ` 分别报告。只有 32 个 lane 都能稳定校准并按位解码，才支持 32 路并行；否则安全结论仍限于聚合单路。

## TCC_REQ 10 ms 单通道优先门

32 路 per-instance 是比聚合信道强得多的主张，先回到已经验证过的聚合 `TCC_BUSY` 10 ms 时间分辨率实验，只把被测 counter 换成 `TCC_REQ`，并保留单通道/聚合边界。参考实验是 `tcc_temporal_10ms_01`：64 MiB、10 ms slot、1 ms 采样、4 个 run/条件、80 slots/run；`TCC_BUSY` 的 read LORO 是 0/640 错误。

第一步，先跑与参考实验同构的 TCC_REQ 时间分辨率门：

```bash
python3 scripts/run_tcc_counter_visibility.py --device 0 \
  --runs 4 --slots 80 --slot-ms 10 --period-us 1000 \
  --working-sets 64 --counters TCC_REQ --fast-sample --seed 20261223 \
  --out results/tcc_req_temporal_10ms_01
```

分析脚本现在从 `plan.json` 的 `counters` 读取单个 counter，不再硬编码 `TCC_BUSY`。查看结果：

```bash
cat results/tcc_req_temporal_10ms_01/temporal_analysis.txt
cat results/tcc_req_temporal_10ms_01/analysis.txt
```

只有 active/idle 在 10 ms slot 上能清楚区分，才进入真正的 blind 单通道 payload 测试。`run_tcc_blind_pattern.py` 已允许 10 ms slot；运行：

```bash
python3 scripts/run_tcc_blind_pattern.py --device 0 \
  --runs-per-group 4 --slots 32 --slot-ms 10 --period-us 1000 \
  --dispatches-per-slot 30 --gpu-event-sample-stride 0 \
  --counters TCC_REQ --seed 20261223 \
  --out results/tcc_req_blind_10ms_01
```

这里 `--dispatches-per-slot 30` 是把原来 1 s/3000 次按 10 ms 比例缩放；`--runs-per-group 4` 每个 group 4 个完整 run。TCC_REQ 不是 TCC_BUSY，`TCC_BUSY` 专用的 `analyze_tcc_blind_pattern.py` 会被跳过，结果看：

```bash
cat results/tcc_req_blind_10ms_01/multicounter_analysis.txt
```

在时序、采样和聚合边界都一致之前，不把 TCC_REQ 结果与 TCC_BUSY 的 10 ms 成功直接并列；TCC_REQ 在 device-counting 下的历史异常仍需作为主要解释候选。若时间分辨率门失败，应停止该线并回到聚合 TCC_BUSY，而不是继续 32-lane。

## 10 ms 二路、四路 TCC_BUSY 已确认；32 路 one-hot 试点

二路 10 ms TCC_BUSY preamble 已完成两轮独立确认：seed 20261223 的 8 个 target run 和 seed 20261224 的 16 个 target run，两个 lane 的 payload BER=0、完整两比特符号准确率=1.0，24 个 sham run 接近随机，合计 3072 个 bit 决策零错误。逐 lane 位置由每个 run 的公开 preamble 重新校准，不能固定沿用旧的 26/17。完整记录见[二路确认](docs/tcc_busy_two_lane_10ms_analysis.md)。

四路 10 ms 首轮也成功：8 个 target run 的四个 lane payload BER 都为 0，完整四比特符号准确率 1.0；8 个 sham run 的中位 lane BER 约 0.48-0.53，完整符号准确率 0.0476（随机 0.0625）；16 个 run 全部 timing valid、无 partial vector、无 counter reset。每次 run 每个 lane 有 63 个有效 payload symbol，合计 2016 个 bit 决策全对；split preamble 的 discovery 前缀在 target_r01 的 lane2 未拟合，但完整 preamble 解码在该 run 仍正确选出四路。完整记录见[四路 4lane 记录](docs/tcc_busy_four_lane_10ms_analysis.md)。四路目前只有这一个 seed，还需要独立确认。

32 路不能再用 2^32 个符号的完整 preamble。新增的 32 路 one-hot 版本为每个 lane 重复 16 次“仅本 lane active”与 16 次全零校准，共 528 个 preamble slot，再解 64 个按 lane 分别平衡的随机 32-bit payload slot。为保持总 atomic 工作接近四路的 40-dispatch 设置，32 路默认每 slot 只做 5 次 dispatch、每 lane 每 dispatch 131072 次 atomic：总平均工作相近，但单 lane dose 是四路的 1/8，所以若结果阴性需区分 lane 数和 dose。命令先 build、再运行：

```bash
python3 scripts/run_tcc_busy_preamble_32lane.py --lanes 32 --build-only \
  --device 0 --out results/tcc_busy_preamble_32lane_10ms_buildcheck

python3 scripts/run_tcc_busy_preamble_32lane.py --lanes 32 --device 0 \
  --runs-per-group 8 --preamble-repeats 16 --payload-slots 64 \
  --slot-ms 10 --period-us 1000 --ops-per-lane-dispatch 131072 \
  --dispatches-per-slot 5 --max-slot-jitter-us 5000 \
  --seed 20261226 --out results/tcc_busy_preamble_32lane_10ms_01
```

四路和 32 路共用的通用分析器会报告 `lane0..lane31` 的 payload BER、`positions_bijective`（每个 run 选出的位置是否覆盖不同 lane）、32-bit 完整符号准确率（随机基线 2^-32）和 sham 对照；结果看 `preamble_payload_analysis.txt`、`preamble_split_analysis.txt` 和 `run_quality.csv`。32 路仍只是待验证试点，不能从二路/四路外推。

## 批量扫描：lane 数 × 2/5/10/20/50 ms 窗口

新增[批量实验与绘图脚本说明](docs/tcc_busy_preamble_batch_protocol.md)。扫描组合为 1/2/4/8/16/32 lanes × 2/5/10/20/50 ms，共 30 个组合；每个组合默认 4 target + 4 sham 个 screening run、16384 atomic/lane/dispatch。每 lane 的 atomic rate 固定在 65.536 M/s；窗口 2 ms 时采样间隔自动用 200 us、5 ms 用 500 us，10/20/50 ms 用 1 ms。

**低开销校准（新推荐）**：旧的 one-hot 32 路方案需要 528 个 preamble slot，占 64-slot payload 的绝大部分时间。新 `coded_hadamard32` 方案让所有 lane 同时发送 32 个公开的平衡二进制码：每 lane 有 16 个高、16 个低校准 slot，接收端按码字相关一次性解出位置映射和各 lane 阈值。随后发送长 payload（默认 1024 slot）。当前实验模型把一次性校准视为固定 setup cost；主带宽/吞吐只计 payload，校准 slot 数仍保留在 `preamble_slots` 和 `calibration_overhead_fraction` 中作诊断。旧 one-hot 代码仍通过 `--preamble-design one_hot_zero` 保留，用于历史复现。

```bash
python3 scripts/run_tcc_busy_preamble_batch.py --plan-only
python3 scripts/run_tcc_busy_preamble_batch.py --preamble-design coded_hadamard32 \
  --payload-slots 1024 --device 0 --runs-per-group 4 \
  --out results/tcc_busy_coded_batch_01
# 旧 one-hot 协议（历史复现）：不传 --preamble-design，默认 one_hot_zero
python3 scripts/run_tcc_busy_preamble_batch.py --device 0 --runs-per-group 4 \
  --out results/tcc_busy_preamble_batch_01
```

批量脚本会自动写进度、复用完成的组合、对 partial 组合执行一次 `--resume`、生成 `batch_summary.csv/json`，并尝试调用 `plot_tcc_busy_preamble_batch.py` 生成图。**服务器若没有 matplotlib/pandas，仍可先用纯标准库的 `summarize_tcc_busy_preamble_batch.py` 生成 CSV，再把 CSV 传到本地画图**：

```bash
python3 scripts/summarize_tcc_busy_preamble_batch.py results/tcc_busy_coded_batch_01
```

旧 one-hot/64-slot 4+4 的测量时间约 17.3 分钟；coded/1024-slot 4+4 的 scheduled measurement 约 73.5 分钟，加上构建和启动预计约 90 分钟。`--runs-per-group 8` 会进一步增加独立 run 数。

当前按“校准是固定 setup cost、忽略不计入带宽”的论文假设报告：payload bandwidth = `lanes / window`；payload goodput = payload bandwidth × (1 − strict bit BER)。strict BER 只聚合 `selected_positions_bijective=True` 的 target runs。`amortized_bps` 和 `target_goodput_bps` 仍保留有限跑数下的计校准诊断值。新 `--total-payload-bits B` 模式固定每个 run 的 payload 总比特数，`payload_slots = B / lanes`；先用 `B=16384`，见[固定总比特协议](docs/tcc_busy_fixed_total_bits_protocol.md)。

新 coded 方案和旧 one-hot 结果不可直接混合：先看 `plan.json` 的 `preamble_design`、`preamble_slots` 和 `payload_slots`。

**修复模式 `adaptive`**：coded 4 lane 的校准映射不可靠；1/2 lane coded 和 8 lane coded 已经有完整成功点。批量脚本新增 `--preamble-design adaptive`：只在 4 lane 使用短 one-hot（每 lane 16 重复），1/2/8/16/32 lane 保持 coded；`--high-lane-payload-slots 512` 让 16/32 lane 使用更短 payload 以降低超时概率。对应开销约为 3.03%/3.03%/7.25%/3.03%/5.88%/5.88%。20 ms 修复命令先用：

```bash
python3 scripts/run_tcc_busy_preamble_batch.py --preamble-design adaptive \
  --payload-slots 1024 --high-lane-payload-slots 512 \
  --lanes 1,2,4,8,16,32 --windows-ms 20 \
  --device 0 --runs-per-group 4 \
  --out results/tcc_busy_adaptive_20ms_01
```

确认 20 ms 的 4/16 lane 修复后再扩展到完整 lane × window 网格。

首个 coded GPU 验证（32 lane/10 ms，4+4）见[验证记录](docs/tcc_busy_coded_32lane_10ms_validation.md)：target mapping_confident 4/4、sham 0/4；target 每 lane BER 0–3.44%，完整 32-bit 准确率中位 0.8009。真实 coded goodput 还要从 strict 聚合 bit BER 计算。

## 侧信道第一步：TCC_BUSY workload 类型指纹

侧信道先不做设备指纹，而做“同机 co-resident GPU workload 类型指纹”：用独立 TCC_BUSY monitor 采集 32 个返回值的时间序列，区分 idle、vector_add、copy、transpose、reduction、gemm、conv、atomic_hist、random 等 workload 类。详见[指纹实验协议](docs/tcc_workload_fingerprint_protocol.md)。

```bash
# 小规模 smoke test：2 classes × 4 runs × 1 s
python3 scripts/run_tcc_workload_fingerprint.py \
  --workloads idle,vector_add --runs-per-class 4 --seconds 1.0 \
  --period-us 1000 --device 0 \
  --out results/tcc_workload_fingerprint_smoke_01

# 完整 9 classes × 12 runs
python3 scripts/run_tcc_workload_fingerprint.py \
  --runs-per-class 12 --seconds 1.0 --period-us 1000 --device 0 \
  --out results/tcc_workload_fingerprint_01
```

采集脚本会分别启动 monitor 和 HIP workload victim，输出每 run 的 `samples.csv` 和 `trace.csv`。本地有 numpy/pandas/scikit-learn，可用 `analyze_tcc_workload_fingerprint.py` 做 permutation-invariant 特征、RandomForest 和按整个 run 分组的交叉验证；不要按窗口随机切分。

**第一份真实数据的结果是负面的**：9 类 RandomForest 只有 26.3% 窗口准确率 / 0.255 macro-F1，不能当 workload 指纹成功；只有 `atomic_hist vs rest` 达到 94.2% 普通准确率（balanced accuracy 77.4%）。详见[dataset 01 分析](docs/tcc_workload_fingerprint_01_analysis.md)。下一步应加入 `TCC_READ_SECTORS`/`TCC_WRITE_SECTORS`/`TCC_IB_REQ` 等更丰富的 TCC 计数，而不是只调参。

## 指纹前置门：跨进程 TCC 计数器可见性筛选

在把更多计数器加入 workload 指纹前，先用混合 victim（read/write/copy/atomic）和随机 active/idle slot，对 MI200 TCC 候选计数器逐个做 **单 counter / 单 monitor session** 的 device-counting 跨进程可见性筛选；避免多 counter 同采产生复用/别名假象。详见[筛选协议](docs/tcc_counter_scope_screen_protocol.md)。

```bash
python3 scripts/run_tcc_counter_scope_screen.py \
  --runs-per-counter 2 --slots 16 --slot-ms 250 --period-us 20000 \
  --device 0 --out results/tcc_counter_scope_screen_01

python3 scripts/analyze_tcc_counter_scope_screen.py results/tcc_counter_scope_screen_01
```

状态 `separated_all_runs` 只表示能跨进程看见；还需看 `active_median_delta` 的量级，历史 TCC_READ/TCC_REQ 虽然有小 AUC，但计数极小且疑似相同，不能当独立可用特征。

screen_02 结果（修正 TCC_COUNTERS 环境变量后）：49 个已列名 counter 中，84 个 run 完成，32 个全零，7 个采集失败，10 个有分离。真正大规模响应只有 `TCC_BUSY` 和时钟型 `TCC_CYCLE`；`TCC_EA_RDREQ_LEVEL`（约574）是唯一略有量级的额外响应；其余 TCC_REQ/READ/MISS/UC_REQ/EA_RDREQ 等只有2-4个增量且相互相同，不能独立使用。详见[screen_02 分析](docs/tcc_counter_scope_screen_02_analysis.md)。

## Workload 指纹 v2：TCC_BUSY + TCC_CYCLE + TCC_EA_RDREQ_LEVEL

screen_02 之后决定只使用这三个有实际跨进程信息的 counter：`TCC_BUSY`、时钟归一化项 `TCC_CYCLE`、读并发项 `TCC_EA_RDREQ_LEVEL`。v2 以同一 session 采集三项，并比较 `busy_only` / `busy_cycle` / `all3` 三组特征；详见[v2 协议](docs/tcc_workload_fingerprint_v2_protocol.md)。

```bash
python3 scripts/run_tcc_workload_fingerprint_v2.py \
  --runs-per-class 12 --seconds 1.0 --period-us 1000 \
  --device 0 --out results/tcc_workload_fingerprint_02

python3 scripts/analyze_tcc_workload_fingerprint_v2.py \
  results/tcc_workload_fingerprint_02
```

每个 run 输出 `trace_busy.csv`、`trace_cycle.csv`、`trace_ea_level.csv`，本地分析会给出三组特征在 9 类、atomic vs rest、idle vs active 上的比较。

**clean-GPU 独立复现（03）**：108/108 run，新 seed 20261231。200 ms 窗口下 `busy_only` 91.94%、`busy_fraction` 94.93%、`busy_cycle` 96.08%、`all3` 97.00%（macro-F1 0.9697）；run-level all3 107/108。原 v2 的窗口 99.07% 没有精确复现，但三-counter 仍强、all3 最优、run-level 一致。100/500 ms 下 all3 分别为 96.53%/97.27%。见[clean-GPU 复现分析](docs/tcc_workload_fingerprint_03_clean_replication_analysis.md)。

**v2 真实结果**：108/108 run，538 个 200 ms 窗口，按整个 run 分组。九类 `busy_only` 96.28%、`busy_fraction` 99.07%、`all3` 99.07%（macro-F1 0.9908）；run-level all3 107/108。主要增益来自 `TCC_BUSY/TCC_CYCLE` busy fraction；EA level 单独 85.1% 但在 busy+fraction 之上无额外增益。注意 v1（fast-instances 单 counter）与 v2（多 counter 非 fast）的 idle TCC_BUSY 基线差异很大（约 59.2M vs 0.16M/sample），需要独立复现和采集模式对照后才能做论文强结论。详见[v2 分析](docs/tcc_workload_fingerprint_02_analysis.md)。

## 计数器可见性确认（mixed + sham + dispatch 验证）

screen_02 只有 2 run/counter、没有 sham，也没有自动确认 mixed victim 的 write/atomic dispatch 真的执行；因此不自动算最终逆向结论。新增确认实验：18 个有意义的 counter、`mixed` 与 `sham` 两种模式、各 4 run（144 runs），每次 mixed run 必须验证 read/write/copy/atomic dispatch >0，并用 sham 排除背景活动。详见[确认协议](docs/tcc_counter_scope_confirm_protocol.md)。

```bash
python3 scripts/run_tcc_counter_scope_confirm.py \
  --runs-per-mode 4 --slots 16 --slot-ms 250 --period-us 20000 \
  --device 0 --seed 20261230 --out results/tcc_counter_scope_confirm_01

python3 scripts/analyze_tcc_counter_scope_confirm.py \
  results/tcc_counter_scope_confirm_01
```

只有 mixed 全部 AUC>=0.875 且 sham AUC<0.875 才标 `confirmed_mixed_response`。

**确认结果（confirm_01）**：144/144 run，18 counter × mixed/sham × 4。6 个 `confirmed_mixed_response`：TCC_BUSY（8.0e8 vs 6.8e4，4/4）、TCC_EA_RDREQ_LEVEL（575.75 vs 0，4/4）以及 TCC_UC_REQ/TCC_MISS/TCC_EA_RDREQ/TCC_EA_RD_UNCACHED_32B（只有2–4计数，不能当主特征）。TCC_CYCLE 3/4 mixed AUC=1、一个 run 全零；TCC_REQ/EA_RDREQ_DRAM weak，TCC_READ 未确认。8 个代表 write/atomic/hit 等 all_zero 的 counter 在 dispatch 验证通过后仍全零。详见[confirm_01 分析](docs/tcc_counter_scope_confirm_01_analysis.md)。

## 当前 TCC 跨进程可观测性结论（已定稿记录）

当前阶段结论和可直接引用的表述见[MI210 TCC 计数器跨进程可观测性结论](docs/tcc_counter_reverse_engineering_conclusion.md)。摘要：49 个 inventory TCC 名称中 42 个成功采集、7 个采集失败；screen 10 个有分离；confirm 覆盖 18 个关键 counter（4 mixed + 4 sham），TCC_BUSY 与 TCC_EA_RDREQ_LEVEL 确认，TCC_CYCLE 为时钟型且有偶发全零，另有四个 2–4 计数的微弱响应，8 个代表性零值 counter 在 dispatch 验证后仍全零。其余 24 个零值名称和 7 个失败名称尚未完成同等强度确认。

## 下一步：LLM token 窗口识别（调研与首轮设计）

按老师确认的目标，做 **token-window/position recognition**，不是 token 文本恢复：用 TCC_BUSY/TCC_CYCLE/EA-level 时间序列识别 prefill 大窗口与每个 decode step 的访存窗口，进而检测 token 边界、数量和 token rate。调研（含 Gao et al. 2505.06738、Time Will Tell、Early Bird、DSN-S 2026 memory-bandwidth side channel）和具体第一轮实验方案见[token window 调研与设计](docs/token_window_side_channel_survey.md)。

第一步不是直接写分类器，而是：固定小模型 greedy manual decode，记录每 token forward 的 ground-truth 起止时间，同时用独立 monitor 采三 counter 时间序列；先验证 decode 窗口 vs gap 的 TCC 信号（AUC），再做窗口分割和 token 数量/边界误差。开始前运行文档里的环境 preflight。

## Token window Stage 0：Llama-3.2-3B + 1 ms TCC

3B smoke/Stage-0：5/5 run，每 run 64 个输出 token（1 prefill + 63 decode）；稳态 decode 约 5.6 ms/token，monitor 约 1.43 ms/sample（~3.8 samples/token）。稳态 token 窗口内 TCC_BUSY 是**短 spike**（通常每个窗口 1–2 个 >1e9 的高采样，其余接近 idle 1.1e8），窗口均值约 9.3–9.9e9。Busy fraction（TCC_BUSY/TCC_CYCLE）稳态窗口均值 0.171–0.185，idle 0.0020–0.0021（约 84–91×）。简单阈值聚类在排除 prefill+前两次 decode 后检测 57–60 个稳态簇（期望 61，匹配 58–60/61）。prefill 和前两次 decode 是 llama.cpp 初始 graph/runtime 开销，需 warmup 或单列。注意 1B victim.log 显示 llama.cpp 默认跨 ROCm0–3 分片，而 monitor 只看 device0；正式实验前要确认并考虑强制单卡。详见[3B Stage-0 分析](docs/token_window_05_3b_stage0_analysis.md)。

## Token window Stage 0：单卡 Llama-3.2-3B

`--victim-gpus 0` 已验证单卡（victim log 仅 ROCm0）。单卡 3B 稳态 decode ~5.14 ms/token，1 ms monitor 实际约 1.45 ms/sample（3–4 samples/token）。信号从四卡切分的短尖峰变为持续高 busy 平台（均约30–31e9 vs idle0.11e9，busy fraction约0.58 vs0.002），并在 token 边界出现周期性低谷（r01：autocorr lag4=0.745、FFT约182Hz、谷检测28/29匹配；r02较弱，2个窗口0采样）。当前瓶颈是采样密度，下一步用 `--period-us 500` 做5-run测试，并加 warmup。详见[单卡 Stage-0 分析](docs/token_window_06_single_gpu_stage0_analysis.md)。

## Token window 07：warmup 4 + 单卡 500 µs 测试

Warmup 生效：prefill 从 242–271ms 降到 13–15ms，decode2 从26ms降到7–13ms。但 500µs nominal 采样不稳定：r01/r04 的 monitor cadence 崩坏，18/29 与13/29 稳态窗口没有 sample；平均间隔仍0.95–1.0ms但出现多毫秒 stalls。因此正式实验不用500µs。稳定 run r02/r03 中信号仍强：busy ~29–30e9 vs idle0.16e9，busy fraction 0.546–0.548 vs0.003，谷匹配27/29、29/29。新增 `--threads`（默认4）限制 llama victim CPU 线程为 monitor 留调度余量。下一步：3B单卡、warmup4、period1000、threads4、n_predict128、5 runs。详见[07 分析](docs/token_window_07_warmup_500us_analysis.md)。

## Token window 08：threads=4、1 ms、128 tokens

Warmup 已生效；threads=4 仍没有把三-counter monitor 实际采样从1.42–1.47ms降到1ms，r01/r02 分别有9/8个（共125）稳态窗口0 sample。稳态 TCC_BUSY ~30–31e9 vs idle0.11e9、busy fraction ~0.58 vs0.002，信号仍强；但 token 谷/周期性在 r01/r02 很弱、r03/r04 中等、r05 强（lag4 autocorr0.74，谷匹配125/125）。因此下一步不再压三-counter 的采样周期，改为只采 TCC_BUSY + `--fast-sample` 单聚合行/sample，再试500µs。runner 已支持 `--counters` 和 `--fast-sample`。详见[08 分析](docs/token_window_08_threads_analysis.md)。

## Token window 09：单 counter `--fast-sample`，500 µs，成功解除采样瓶颈

5/5 run，3B单卡、warmup4、threads4、128 tokens、只采 TCC_BUSY（aggregate row 1/sample）。实际采样间隔0.595–0.620ms，稳态每窗口7.98–8.47个sample，0个0-sample窗口（5/5）。稳态 TCC_BUSY~31.7–33.2e9 vs idle0.16–0.17e9（~193–206×）。全部5个run都恢复约187–196Hz token频率：lag 8–9自相关峰值0.625–0.868；FFT峰对应。简单谷检测全窗口匹配但2–30个多检，属于分割算法待调参。Stage-0正式成功：采样密度问题由减少输出行数解决。下一步：正式10 runs + Stage-1分割评估。详见[09 分析](docs/token_window_09_fast500us_analysis.md)。

## Token window 11：单 counter fast aggregate，400 µs

5/5 run，实际采样中位0.499–0.516ms（约0.50ms），每稳态token窗口9.44–9.98个sample，0个0-sample窗口；稳态TCC_BUSY 32.6–33.9e9 vs idle0.19–0.20e9（~166–170×）。全部5个run自相关峰在lag10（约5ms），峰值0.465–0.807；FFT基频/谐波因run而异。谷检测仍多检（137–189 detect vs125 expected，全125匹配），需Stage-1调参。500µs(~0.60ms,8点)与400µs(~0.50ms,10点)均稳定，400µs可用于正式10-run。详见[11 分析](docs/token_window_11_fast400us_analysis.md)。

## Token window 12：正式 10-run 与首个盲检测器

10/10 完成，3B单卡、warmup4、threads4、128 tokens、TCC_BUSY fast aggregate、400µs。实际中位采样0.491–0.513ms，稳态每窗口9.63–10.14个sample，0个0-sample窗口。仅从 trace 的 TCC_BUSY 做自适应活动区、自相关基频（选最小强 lag，所有 run=10 samples≈5ms）、3点平滑谷检测；ground truth 只用于评估。127个decode窗口上：precision0.9977、recall0.9992、F1 0.9984，8/10 run计数精确（另两个各多1个谷），边界中位误差约0.70ms。独立 dataset11（5 run）不调参验证：F1 0.9984、边界0.69ms。prefill不计入decode目标。详见[12 分析](docs/token_window_12_formal_detection_analysis.md)，脚本 `scripts/analyze_llama_token_window.py`。仍需换prompt/model/输出长度做泛化；当前是强初步端到端结果。

Token-window 配图（`figures/token_window/`）：`fig01_trace_and_detection_example.png` 是 r01 全 trace + 35ms 放大（ground-truth 窗口 + 盲谷检测）；`fig02_sampling_density.png` 是采样密度/漏窗对比；`fig03_periodicity_and_detection.png` 是 10-run 自相关曲线与计数误差。绘图脚本 `scripts/plot_token_window_figures.py`，数据摘要 `figures/token_window/figure_data_summary.json`。

## 当前三个研究方向的进展














目前三项工作进度不同。低位地址扫描 03 已完成 8/8 个独立 run：bit8 和 bit12 的 profiler ordinal 变换跨 run、跨 allocation 重复；bit9–11 会改变 profile，但没有稳定的单一 XOR 规律。该结果不是物理 TCC 编号或完整 hash 的恢复。共享 allocation 的角色反转竞争已有 8/8 run 正面机制证据；用户态 device-counting 已观察到同 UID、具备 GPU 节点访问权时另一进程的活动信号。完整分析见[低位扫描 03](docs/tcc_low_address_bits_03_analysis.md)。

1. **低位映射：** bit6/7 是噪声级对照；bit8 在 8/8 run、16/16 run-allocation 组中以 XOR 11 为主，bit12 同样以 XOR 4 为主（484/512 个嵌套配对）。bit9–11 的 profile 改变明显，但 XOR 变换不稳定。该 ordinal 证据只覆盖部分状态，不是物理 TCC hash。下一步做 bit12 的密集 residue 确认，再用冻结地址对检查竞争是否能跨 allocation 泛化。见[结果分析](docs/tcc_low_address_bits_03_analysis.md)。
2. **私有显存竞争：** `tcc_private_counterblind_01` 在 probe/victim 使用独立 allocation、计时阶段不读 counters 的条件下验证组别竞争能否泛化。运行步骤见[协议](docs/tcc_private_counterblind_01_protocol.md)。
3. **用户态 TCC 监听权限：** 合并 `tcc_counter_visibility_02` 与 `tcc_counter_visibility_confirm_01` 后，11/11 个 read run 的 `TCC_BUSY` 正增量 AUC 均为 1.000，11 个 sham 的中位 AUC 为 0.500（范围 0.355–0.711）。仅用 pilot 02 训练的固定阈值，在 confirmation 01 的 8 个 read run 中对 256 个 500 ms slot 观察到 0 个符号错误（名义 2 bit/s）。这是同 UID 的受控活动信号，不代表已证明跨用户攻击。sampler 无 root/effective capabilities，但属于 `video` 组且有 GPU 节点读写权限；所有 run 仍有 `SYS_PERFMON` 警告。新增 metadata run 02 确认 32 条值记录的维度查询状态为成功但坐标全为 0，且每个 counter 的 32 行共用一个 record ID；因此设备级结果有效，逐 TCC 编号仍未建立。详见[活动信号分析](docs/tcc_counter_visibility_confirm_01_analysis.md)和[编号诊断分析](docs/tcc_counter_visibility_metadata_run_02_analysis.md)。

三项研究问题的现有证据、阶段门与主张边界见[提案 v3](docs/proposals/amd_mi210_tcc_security_proposal_v3.md)。device counting 是设备级时间窗口计数，不是进程归属计数；当前结果只支持有 GPU 设备访问权限的普通账户在该设置中读取 victim-correlated 信号。

### 当前优先推进计数器可观测性与访问模式基线

按当前研究安排暂停低位扫描。locality_baseline_01 已完成 8 轮、240 次有效 dispatch。两种相同逻辑读取量的顺序，其 TCC_READ 仅差约 −0.072%，累计 TCC_BUSY 差约 +48.72%，profiler dispatch 时间差约 +44.35%。用 dispatch 时间归一化后差异约 +3.40%，旧 HIP event 分母得到的 +14.69% 需要保留计时口径说明。当前证据支持访问顺序相关差异，尚未定位到 L2 miss rate，也未证明跨进程 T/S 分类。下一步优先补充 L2 hit/miss 与 profiling 时长对照。见[完整分析及离线重分析命令](docs/locality_baseline_01_analysis.md)。下面保留已有映射和竞争实验记录供查阅。

研究顺序调整为先逆向可观测的 MI210 微架构，再评估攻击。已知结构、未知问题、阶段门槛和当前 TCC 结果见 [MI210 微架构逆向路线](docs/mi210_microarchitecture_reverse_engineering.md)。

TCC 计数器 smoke test 已确认服务器可从普通用户进程用 ROCm 6.3.4 采集 32 个实例值。`tcc_address_bits_03` 的完整 32-residue、8-run 数据显示，bit16–20 对 dominant ordinal 的条件变换可跨整 run 留出预测，并形成 32 态、两两可交换的变换组；但该映射只解释最大计数 ordinal，不能解释第二计数分量，也未与物理 TCC 编号对应。详见 [tcc_address_bits_03 分析](docs/tcc_address_bits_03_analysis.md)。Pilot 02 后的角色反转实验在 8/8 个 run、正反两个方向都观察到同组比异组更强的 probe 延迟；同组减异组的中位差约 25.67 ms。该结果增强了 MI210 TCC 地址组竞争的机制证据，但仍是共享 HIP IPC allocation，不是私有内存侧信道或隐蔽信道。详见 [role-reversal 01 分析](docs/tcc_contention_role_reversal_01_analysis.md)。

## 已完成的共享 allocation 机制实验

早期 pilot 02 和 role-reversal 01 让 probe 与 victim 使用不同地址页，但通过 HIP IPC 访问同一 backing allocation；地址组由 TCC counter 校准。pilot 02 在 6/6 个 run 中同组减异组延迟为正，role-reversal 01 在两个 probe 方向都于 8/8 个 run 复现该差异。它们支持 TCC 地址组相关竞争的机制假设，但尚非私有显存侧信道或隐蔽信道。逐 run 数据见 [pilot 02 分析](docs/tcc_contention_pilot_02_analysis.md) 和 [role-reversal 01 分析](docs/tcc_contention_role_reversal_01_analysis.md)。

## TCC 竞争反向验证（tcc_contention_role_reversal_01）

这批实验已完成：8/8 个独立 run、64/64 个计时 trial。Forward 和 reverse 的 same-minus-different 都在 8/8 run 为正，中位差分别为 25,666.182 µs 和 25,665.854 µs；四个地址组每 run 都通过计数器校准。完整逐 run 分析见[结果报告](docs/tcc_contention_role_reversal_01_analysis.md)，复现实验的命令和结束检查保留在[protocol](docs/tcc_contention_role_reversal_01_protocol.md)。下一步是用独立 private allocations 测冻结地址规则的 counter-blind 泛化。

## 后续分支：独立显存的计数器盲测（tcc_private_counterblind_01）

目标是验证冻结的地址规则能否在 probe 与 victim 各用独立 HIP allocation 时预测同组/异组，并保留 timing 差异。计时前和计时期间不运行 TCC counter profile；八个 allocation pair 的 timing 都完成后，才做事后 counter 标注。所有 allocation 会保持存活到整批结束，并以 IPC handle SHA256 检查 allocation 身份，避免 allocator 重用让不同 run 实际测到同一地址。避免两个 profiler campaign 同时占用 GPU 0。

```bash
cd ~/zht/amdGPU/amdGPU
git pull --ff-only
python3 scripts/run_tcc_private_counterblind.py \
  --plan-only --device 0 --runs 8 \
  --out results/tcc_private_counterblind_01
```

计划应显示 8 对 allocation、512 秒计时，以及每对 16 个/总计 128 个事后 profile dispatch。启动：

```bash
mkdir -p results
nohup python3 -u scripts/run_tcc_private_counterblind.py \
  --device 0 --runs 8 --seed 20261211 \
  --out results/tcc_private_counterblind_01 \
  > results/tcc_private_counterblind_01.console.log 2>&1 < /dev/null &
echo $! > results/tcc_private_counterblind_01.pid
```

查看是否完成：

```bash
tail -n 30 results/tcc_private_counterblind_01.console.log
find results/tcc_private_counterblind_01/run_* -maxdepth 1 -name timing_complete.json -type f | wc -l
find results/tcc_private_counterblind_01/run_* -maxdepth 1 -name complete.json -type f | wc -l
pgrep -af 'run_tcc_private_counterblind.py|rocprofv3|tcc_contention_pilot'
test -f results/tcc_private_counterblind_01/complete.json && echo EXPERIMENT_COMPLETE
test -f results/tcc_private_counterblind_01.tar.gz && echo ARCHIVE_READY
```

`timing_complete.json` 数量用于看计时进度，达到 8 后脚本才开始事后计数器标注；最终 run-level `complete.json` 达到 8 才表示每个 run 的事后标注也完成。整批完成标志是日志打印 `Complete:`、run-level `complete.json` 数量为 8、顶层 `complete.json` 存在且显示 `ARCHIVE_READY`。脚本会自动生成 `results/tcc_private_counterblind_01.tar.gz`，请将它发回供分析。完整判据和结果限制见[实验协议](docs/tcc_private_counterblind_01_protocol.md)。

## MI210 TCC/L2 偏移争用筛查（tcc_probe_01）

本批实验先检验一个 AMD 架构机制：两个独立进程在同一张 MI210 上运行时，探测者对 GPU 自有地址集合的延迟是否会受到受害者 TCC/L2 访问影响。代码扫描 32 个候选偏移（每档 256B），受害者在 64MiB 分配中按选定偏移和 8192B 步长访问 2048 个地址，探测者轮询全部 32 个偏移。32 路、256B 交错以及地址 hash 来自 CDNA2/ROCm 文档，但实际地址到通道的映射尚未确认，因此偏移编号只是候选值，不能称为 TCC channel ID。

每轮包含随机交错的 active/idle 窗口。`victim_read` 条件在 active 窗口运行 GPU 读 kernel；`sham` 进程始终不运行 kernel，但仍使用随机伪标签。默认 32 个受害偏移各做 4 个独立 run，另做 8 个 sham run，共 136 runs，测量时间约 41 分钟，另加每轮初始化与汇总时间。探测者和受害者使用独立 GPU 分配，不共享数据。

这是**探索性机制筛查**，不是已成立的攻击结果，也不直接测 H2D/D2H。即使出现稳定延迟差，也不能单独证明来源就是 TCC；GPU 调度和其他共享资源仍是替代解释。代码按所有候选偏移排序，存在多重比较，因此最高分组合必须在后续预先选定并独立重复确认。ROCm TCC 计数器可用于后续机制验证，不应假设攻击者能访问这些计数器。

服务器运行：

```bash
git pull --ff-only
mkdir -p build results
/opt/rocm/bin/hipcc -O2 -std=c++17 src/tcc_probe.cpp -o build/tcc_probe
python3 scripts/run_tcc_probe.py --out results/tcc_probe_01 --device 0 --plan-only
```

先确认计划是 136 runs、32 个候选偏移和 8 个 sham runs，再启动：

```bash
nohup python3 -u scripts/run_tcc_probe.py \
  --out results/tcc_probe_01 --device 0 \
  > results/tcc_probe_01.console.log 2>&1 < /dev/null &
echo $! > results/tcc_probe_01.pid
```

查看是否运行及进度：

```bash
tail -n 20 results/tcc_probe_01.console.log
pgrep -af 'run_tcc_probe.py|build/tcc_probe'
```

运行成功的判据是控制台打印 `Complete:`，并且以下两个文件存在：

```bash
test -f results/tcc_probe_01/analysis.txt && echo ANALYSIS_READY
test -f results/tcc_probe_01.tar.gz && echo ARCHIVE_READY
```

如果 SSH 断开，`nohup` 任务会继续。中断或角色进程失败时保留原目录和日志；确认旧进程已退出后，使用相同代码和参数续跑：

```bash
nohup python3 -u scripts/run_tcc_probe.py \
  --out results/tcc_probe_01 --device 0 --resume \
  >> results/tcc_probe_01.console.log 2>&1 < /dev/null &
echo $! > results/tcc_probe_01.resume.pid
```

完成后请把 `results/tcc_probe_01.tar.gz` 发回。若失败或中断，再附上 `tail -n 80 results/tcc_probe_01.console.log` 的输出。归档含原始 probe/victim CSV、每轮计划和日志、环境信息、`mapping.csv` 与分析；无需单独压缩 CSV。

首批结果的当前判断见 [tcc_probe_01 初步分析](docs/tcc_probe_01_analysis.md)：存在同卡进程活动相关的普遍时延差，但暂未看到偏移特异的 TCC 碰撞图样。

## 机制区分实验（mechanism_01）

此批次检验 MI210 上的跨 GPU 信号是否依赖传输方向、被访问的主机缓冲区足迹，以及 PCIe 分组。每个样本总 DMA 量固定为 64 MiB。4 MiB 足迹条件把同一个 pinned host 区域重复搬运 16 次；64 MiB 足迹条件搬运整个区域一次。两者覆盖的主机页数不同，总载荷相同。GPU0 的 probe 一直搬运 64 MiB，只改变自身 H2D/D2H 方向；peer 在 GPU1 同组或 GPU2 跨组，按随机窗口开关，分别做 H2D/D2H。另有同 GPU1 的 sham（peer 已初始化和预热，但在测量窗口内不发拷贝）。双方 SDMA 固定为 1，CPU 各绑定到一个本地不同物理核，记录内存放置和可用遥测。4 MiB 条件由 16 次异步复制组成，会有更多 DMA 描述符和复制调用；因此需同时查看耗时、有效带宽与拓扑对照，不能只把延迟差归因于 IOMMU 足迹。

默认 72 组：16 个活跃因子组合加 2 个 sham 条件，每条件 4 个独立重复；前两轮训练，后两轮测试。每组 20 个随机排列的 3 秒窗口，持续 1 分钟。预计约 94 分钟，另加环境采集、日志和打包。测试阈值只由相应因子组合的同组前两轮确定，再应用到同组和跨组测试轮次；sham 全部作为空闲。每轮指标都列出，独立重复单位是 run，不是窗口。

从服务器仓库根目录运行：

```bash
git pull --ff-only
mkdir -p build results
/opt/rocm/bin/hipcc -O2 -std=c++17 src/transfer_bench.cpp -o build/transfer_bench
python3 scripts/run_mechanism_campaign.py --out results/mechanism_01 --plan-only
```

计划确认显示 72 runs 后再启动：

```bash
nohup python3 -u scripts/run_mechanism_campaign.py --out results/mechanism_01 \
  > results/mechanism_01.console.log 2>&1 < /dev/null &
```

查看进度：

```bash
tail -n 30 results/mechanism_01.console.log
```

若中断，保留原目录和日志，用相同代码及配置续跑：

```bash
nohup python3 -u scripts/run_mechanism_campaign.py --out results/mechanism_01 --resume \
  >> results/mechanism_01.console.log 2>&1 < /dev/null &
```

完成后将 `results/mechanism_01/analysis.txt` 与 `results/mechanism_01.tar.gz` 发回。失败时把控制台日志末尾和失败 attempt 的日志发回。此实验依然只使用合成传输，且没有强制绑定 NUMA 内存；其结果用于机制筛选，不等同于真实应用侧信道攻击。

## 匹配复制次数的足迹确认（footprint_replication_03）

用于确认 mechanism_01/02 中 GPU0 H2D probe / peer H2D 信号是否随受害主机地址足迹变化。固定 GPU0 的 64 MiB H2D 探测，peer 按随机开关做 H2D。**Peer** 在所有活动条件的每个样本均发出 16 次、每次 4 MiB 的 `hipMemcpyAsync`，并在样本末尾同步：

- 同组小足迹：16 次均重用同一 4 MiB 区域，总 DMA 64 MiB，足迹 4 MiB。
- 同组大足迹：16 次分别复制 16 个不重叠的 4 MiB 区域，总 DMA 64 MiB，足迹 64 MiB。
- 跨组大足迹：与同组大足迹相同，但 peer 使用 GPU2。
- sham：peer 在 GPU1 初始化、预热后，测量窗口内空闲。

这样控制每样本 DMA 调用数、每次调用大小与同步次数。两种地址模式的实际吞吐仍需以结果中的 peer 带宽核对。每条件默认 8 个独立 run，每 run 16 个 3 秒窗口，预计约 35 分钟。

主要指标是**每个 run 内** active 与 idle 窗口 probe 中位数之差。报告 8 个独立 run 的配对差、中位数、按 run 重采样的 95% bootstrap 区间、正差比例及两个方向的窗口 AUC（高延迟或低延迟预测活动）。sham 使用随机伪标签得到负对照差。窗口只构成 run 内测量，不作为独立统计重复。这个主分析不拟合跨 run 的绝对延迟阈值。

```bash
git pull --ff-only
mkdir -p build results
/opt/rocm/bin/hipcc -O2 -std=c++17 src/transfer_bench.cpp -o build/transfer_bench
python3 scripts/run_footprint_replication.py --out results/footprint_replication_03 --plan-only
```

确认计划是 32 runs 后启动：

```bash
nohup python3 -u scripts/run_footprint_replication.py \
  --out results/footprint_replication_03 \
  > results/footprint_replication_03.console.log 2>&1 < /dev/null &
```

查看进度：

```bash
tail -n 30 results/footprint_replication_03.console.log
```

中断后保留目录，用原代码和配置续跑：

```bash
nohup python3 -u scripts/run_footprint_replication.py \
  --out results/footprint_replication_03 --resume \
  >> results/footprint_replication_03.console.log 2>&1 < /dev/null &
```

结束后返回 `results/footprint_replication_03/analysis.txt` 和 `results/footprint_replication_03.tar.gz`。结果仍是合成流量下的机制复现，NUMA 内存页位置会被记录但不强制绑定。

## 拷贝粒度与带宽区分实验（copy_granularity_01）

footprint_replication_03 把 peer 总 DMA 量、拷贝次数和单次大小匹配后，4 MiB 与 64 MiB 足迹均未出现先前观察到的正向延迟信号。此前强信号来自一次 64 MiB 拷贝，和 16 次 4 MiB 拷贝相比还同时改变了单次 DMA 粒度及有效传输率。本实验在同一随机分块 campaign 中区分这些因素：

- 同组 16×4 MiB，4 MiB 区域复用；
- 同组 16×4 MiB，分布到 64 MiB 区域；
- 同组 1×64 MiB，原生速率；
- 同组 1×64 MiB，按每次样本周期限速到 26.4 GB/s，以匹配前两种条件的实测平均速率；
- 跨组 1×64 MiB，原生速率；
- 同组 sham。

每个条件默认 8 个独立 run；每个 run 有 16 个随机排列的 3 秒窗口，总计 48 runs，约 53 分钟。`elapsed_us` / `gb_s` 保留单次拷贝的实际耗时与速率；`period_us` / `paced_gb_s` 包含限速等待，用来核对限速条件的实际平均速率。限速条件并不会降低拷贝正在进行时的瞬时 DMA 速率，因此分析时仍要把“单次拷贝粒度”和“总体平均流量”分开解释。

```bash
git pull --ff-only
mkdir -p build results
/opt/rocm/bin/hipcc -O2 -std=c++17 src/transfer_bench.cpp -o build/transfer_bench
python3 scripts/run_copy_granularity.py --out results/copy_granularity_01 --plan-only
```

核对计划显示 48 runs 后再启动：

```bash
nohup python3 -u scripts/run_copy_granularity.py \
  --out results/copy_granularity_01 \
  > results/copy_granularity_01.console.log 2>&1 < /dev/null &
```

查看进度：

```bash
tail -n 30 results/copy_granularity_01.console.log
```

中断后用相同代码和参数续跑：

```bash
nohup python3 -u scripts/run_copy_granularity.py \
  --out results/copy_granularity_01 --resume \
  >> results/copy_granularity_01.console.log 2>&1 < /dev/null &
```

完成后返回 `results/copy_granularity_01/analysis.txt` 与 `results/copy_granularity_01.tar.gz`。输出目录必须是新目录；本实验只运行合成 DMA 流量。

## DMA 单次拷贝粒度扫描（dma_size_sweep_01）

copy_granularity_01 显示同组 GPU1 的单次 64 MiB H2D 在约 25.85 GB/s paced average 下仍产生约 +10.18 us probe 延迟，而 16×4 MiB 条件在约 26.35 GB/s 下接近零；跨组 64 MiB 单次拷贝也接近零。下一步固定每个 peer batch 的总量和主机足迹都为 64 MiB，只改变每个异步 DMA 操作大小为 4、8、16、32、64 MiB，观察信号从哪个粒度出现。

默认 64 runs：同组五种粒度都按目标平均 26.4 GB/s pacing；另有同组 64 MiB 原速、跨组 64 MiB 原速和 sham 控制。每个条件 8 个独立 run，每 run 16 个随机排列的 3 秒窗口，预计约 70 分钟。实际速率写入 `paced_gb_s`；pacing 会在目标周期前睡眠，并在最后约 100 us 短暂忙等，以减少上轮看到的 sleep overshoot。每次实际测得的 peer 速率仍是解释结果的依据。

```bash
git pull --ff-only
mkdir -p build results
/opt/rocm/bin/hipcc -O2 -std=c++17 src/transfer_bench.cpp -o build/transfer_bench
python3 scripts/run_dma_size_sweep.py --out results/dma_size_sweep_01 --plan-only
```

确认计划显示 64 runs 后启动：

```bash
nohup python3 -u scripts/run_dma_size_sweep.py \
  --out results/dma_size_sweep_01 \
  > results/dma_size_sweep_01.console.log 2>&1 < /dev/null &
```

查看进度：

```bash
tail -n 30 results/dma_size_sweep_01.console.log
```

中断后用相同代码和参数加 `--resume` 续跑。完成后返回 `results/dma_size_sweep_01.tar.gz` 与控制台日志末尾。

## 拷贝粒度盲测解码（granularity_channel_01）

dma_size_sweep_01 在同组 GPU 上观察到：单次操作从 8 MiB 起产生可重复的 probe 延迟增加，16 MiB 及以上的独立运行阈值可跨轮泛化。下一阶段直接测消息解码：每个 0.5 秒符号都传输 64 MiB 并覆盖同一 64 MiB 主机范围；bit 0 编码为 16×4 MiB，bit 1 编码为 4×16 MiB，两者都以 26.4 GB/s 为 pacing 目标。这样符号不改变总字节或主机足迹。

同组 GPU1 的奇数轮用于训练单一延迟阈值，偶数轮作为同组盲测；GPU2 跨组和 GPU1 sham 使用同样的随机伪消息作为控制。分类器只读取 probe CSV 和公开的符号时序，不读测试标签、peer CSV 或调度文件。程序先保存所有测试预测，再读取真值计算 bit accuracy / BER。当前已知符号边界和 0.5 秒节奏；这是盲标签解码，尚不是盲边界检测。默认 16 轮、3 个条件，共 48 runs，每轮32个符号，预计约 27 分钟。

```bash
git pull --ff-only
mkdir -p build results
/opt/rocm/bin/hipcc -O2 -std=c++17 src/transfer_bench.cpp -o build/transfer_bench
python3 scripts/run_granularity_channel.py --out results/granularity_channel_01 --plan-only
```

核对计划显示 48 runs 后启动：

```bash
nohup python3 -u scripts/run_granularity_channel.py \
  --out results/granularity_channel_01 \
  > results/granularity_channel_01.console.log 2>&1 < /dev/null &
```

查看进度用 `tail -n 30 results/granularity_channel_01.console.log`；中断后加 `--resume` 续跑。完成后返回 `results/granularity_channel_01.tar.gz` 和控制台日志末尾。`ground_truth/` 中的文件用于离线评分，预测阶段不会读取测试标签。

## BER 速率曲线（granularity_rate_sweep_01）

在已有 2 bit/s 同组盲测成功的基础上，测量符号率提高到 2、4、8、10 bit/s 时的 BER。每个符号仍传输 64 MiB、覆盖 64 MiB 主机范围：bit 0 为 16×4 MiB，bit 1 为 4×16 MiB，peer pacing 目标保持 26.4 GB/s。每档 32 个符号（每个 bit 各 16 个），对应符号时长 0.5、0.25、0.125、0.1 秒。

每个速率单独用 8 个奇数轮同组运行训练延迟阈值，并在 8 个偶数轮同组运行上盲测；每档另有 8 个跨组和 8 个 sham 控制运行。报告 BER 的 95% bootstrap 区间以完整运行作为重采样单位，避免把同一运行内的符号误当成独立实验。若训练效应随速率消失或反向，仍会保留固定“高延迟预测 bit 1”的解码方向并报告结果，不会中止曲线分析。该实验测量已知符号边界下的受控信道，不代表从非合作 victim 的秘密中恢复信息。

默认共 128 runs，预计约 55 分钟，另加环境采集、分析和打包。先更新代码并检查计划：

```bash
git pull --ff-only
mkdir -p build results
/opt/rocm/bin/hipcc -O2 -std=c++17 src/transfer_bench.cpp -o build/transfer_bench
python3 scripts/run_granularity_rate_sweep.py \
  --out results/granularity_rate_sweep_01 --plan-only
```

确认计划显示 128 runs 后启动：

```bash
nohup python3 -u scripts/run_granularity_rate_sweep.py \
  --out results/granularity_rate_sweep_01 \
  > results/granularity_rate_sweep_01.console.log 2>&1 < /dev/null &
```

查看进度：

```bash
tail -n 30 results/granularity_rate_sweep_01.console.log
find results/granularity_rate_sweep_01 -name complete.json -type f | wc -l
```

完成时日志应包含 `Complete:`，完成标记数应为 128，并生成 `results/granularity_rate_sweep_01.tar.gz`。也可检查：

```bash
grep 'Complete:' results/granularity_rate_sweep_01.console.log
ls -lh results/granularity_rate_sweep_01.tar.gz
```

若中断，确认旧进程已退出后续跑：

```bash
nohup python3 -u scripts/run_granularity_rate_sweep.py \
  --out results/granularity_rate_sweep_01 --resume \
  > results/granularity_rate_sweep_01.resume.log 2>&1 < /dev/null &
```

完成后把压缩包和控制台日志末尾发回；主结果为 `ber_curve.csv`、`analysis.txt` 和 `analysis.json`。

## 当前实验：随机开关验证（toggle_01）

目标是验证 campaign_01 中同组跨 GPU 的约 0.5% H2D 延迟偏移能否在同一次运行内随传输/空闲切换，并在独立轮次中被检测。默认 36 组，约 131 分钟，另加环境采集、分析和压缩。服务器只需要 Python 标准库与 HIP，无需 sudo 或额外 Python 包。

```bash
git pull --ff-only
mkdir -p build results
/opt/rocm/bin/hipcc -O2 -std=c++17 src/transfer_bench.cpp -o build/transfer_bench
# 仅在上面的编译成功后启动；输出目录必须是新目录。
nohup python3 -u scripts/run_toggle_campaign.py --out results/toggle_01 \
  > results/toggle_01.console.log 2>&1 < /dev/null &
```

查看进度：

```bash
tail -n 30 results/toggle_01.console.log
```

默认配置：GPU0 连续做 64 MiB pinned H2D；peer 分别为 GPU1（同组）、GPU2（跨组），以及 GPU1 上不做定时传输的 sham 进程。所有 peer 都先分配和预热，sham 只在测量期空闲，不应解释为完全没有 GPU1 上下文。

每组 40 个 5 秒窗口，随机排列 20 个标签 1 和 20 个标签 0。真实干扰组按标签传输或休眠，sham 保留伪标签但始终休眠。窗口按 peer 的 monotonic 时钟调度，记录实际墙钟起止和复制次数。probe 连续计时，每个窗口首尾各丢弃 0.5 秒，并剔除跨越分析窗口边界的复制。

两种 `HSA_ENABLE_SDMA` 设置，每种三个条件、六轮重复；每轮的条件顺序随机打乱。第 1–3 轮训练，第 4–6 轮测试。每种 SDMA 的阈值只从同组训练轮次选择，预先指定“延迟更高预测传输”，原样用于同组、跨组和 sham 的测试轮次。报告逐轮效应、检测率、误报率和平衡准确率，不随机拆连续样本。

这是已知窗口边界的机制验证，不是未知起始时间的完整攻击，也不代表已经确认共享 PCIe 链路为原因。连续窗口不能代替独立轮次作为统计重复。

启动时通过 HIP BDF 和 sysfs 检查同/跨 PCI 根分组，从 GPU0 本地且当前允许的 CPU 中自动选择两个不同物理核。CPU 绑定发生在 HIP 初始化和缓冲区分配前；可用 `--probe-cpu N --peer-cpu M` 显式指定。**绑定 CPU 不等于强制绑定内存**，程序记录缓冲区地址及前后 `/proc/self/maps`、`numa_maps`、`status` 供核对。VMA 页分布不一定只属于该缓冲区。

每 2 秒记录可读取的 GPU sysfs 频率状态、温度和功耗；缺失字段留空或记录读取错误，不因此要求管理员权限。频率状态是粗粒度线索，不能据此证明复制使用了哪种引擎；本批不运行 profiler。

若角色退出失败、有效采样不足或窗口时序偏差超过 250 ms，批次停止并保留日志。修复原因后，保持相同代码、二进制、设备可见性和配置恢复：

```bash
nohup python3 -u scripts/run_toggle_campaign.py --out results/toggle_01 --resume \
  >> results/toggle_01.console.log 2>&1 < /dev/null &
```

不要同时启动两份同目录任务，也不要在任务还运行时启动 resume。独占文件锁会阻止同目录并行。成功组跳过，失败或中断组使用新 attempt 目录保留旧数据。可先用 `--plan-only` 查看计划；缩短本地调度检查可用 `--repeats 4 --slots 4 --slot-seconds 2 --guard-seconds .25`，该短配置不能代替正式实验。

每组成功后更新 `analysis.json`/`analysis.txt`，训练组齐备后才给出阈值。最终自动生成 `results/toggle_01.tar.gz`，包含计划、环境、原始 CSV、实际 timeline、放置信息、监测数据和汇总。把该压缩包和 `analysis.txt` 发回本地；控制台日志在目录外，不包含在自动压缩包中，失败时请另外返回它。

无需重跑数据即可重新分析：

```bash
python3 scripts/analyze_toggle.py results/toggle_01
```

CPU 模拟测试：`python3 -m unittest discover -s tests -v`。可选 C++ HIP stub 测试只验证控制流，不验证 ROCm 或设备行为。

## 当前无 GPU 访问权限时运行

当前路线使用 Python 标准库，在用户自己的主机内存缓冲区上测量复制耗时。
无需编译 HIP，无需打开 /dev/kfd。先采集静态环境并运行三轮基线：

```bash
python3 scripts/collect_env.py --cpu-only --out results/cpu_environment.json
python3 scripts/cpu_probe.py --out results/cpu_baseline_1
python3 scripts/cpu_probe.py --out results/cpu_baseline_2
python3 scripts/cpu_probe.py --out results/cpu_baseline_3
python3 scripts/summarize.py results/cpu_baseline_1/probe.csv
python3 scripts/summarize.py results/cpu_baseline_2/probe.csv
python3 scripts/summarize.py results/cpu_baseline_3/probe.csv
```

默认两个 64MiB 缓冲区，采样开始间隔至少 20ms，每轮 20 秒。
--cpu N 可在 Linux 上将进程绑定到允许的 CPU，绑定发生在内存分配前。
NUMA 内存归属仍由系统策略决定。先根据 cpu_environment.json 中的 lscpu、numactl 和
pci_devices 选 CPU。--bytes 改变每个缓冲区大小，--period-ms 改变采样强度。

重复使用缓冲区可能命中 CPU LLC。复制量除以耗时是有效载荷带宽，实际 DRAM 流量
还受读写、缓存和 libc 实现影响。process_cpu_us 与墙钟耗时的差距可帮助识别抢占，
也包含 Python 调用计时的开销。结果需要跨轮对照。

第一阶段评估重复性和 CPU/NUMA 位置。若之后有协作者运行自控 GPU 传输，使用
--label 标记约定的实验条件，保持 CPU 绑定、缓冲区和采样间隔一致，交错运行对照组。
单独的 CPU 基线没有 GPU 活动真值，不能据此判断 GPU 传输或信息泄漏。
把 cpu_environment.json、各轮 run.json、CSV 和汇总输出返回本地分析。

cpu_probe 的 run.json 记录绑定 CPU 的缓存归属，以及测量前后与缓冲区重叠的
Linux VMA 的 numa_maps。N0= / N1= 表示该 VMA 在相应节点的页数。
一个 VMA 可能同时包含两个缓冲区及其他分配，不能直接当作单个缓冲区的精确页数。
汇总中的 cpu_wall_ratio 是复制区间内进程 CPU 时间与墙钟时间之比，用作调度等待线索。
该比值也受计时开销影响，不能单独定位干扰来源。旧 CPU CSV 也可直接计算此统计量。

## GPU 可访问时的依赖与编译

需要 Linux、ROCm HIP 开发环境、Python 3.8+。服务器运行与 toggle 分析脚本仅用标准库；本地旧归档分析脚本 analyze_archive.py 需要 NumPy，绘图额外需要 matplotlib。
在仓库根目录运行：

```bash
mkdir -p build
/opt/rocm/bin/hipcc -O2 -std=c++17 src/transfer_bench.cpp -o build/transfer_bench
python3 scripts/collect_env.py
```

也可使用 CMake 3.21+：

```bash
cmake -S . -B build
cmake --build build
```

## 首轮运行

## 批量长实验

在根目录运行 scripts/run_campaign.py，可执行 80 项顺序实验，默认约 95 分钟，
另加环境采集、冷却和压缩时间。覆盖 2 轮重复、SDMA=1/0、H2D/D2H、4/64MiB，
以及基线、同卡、同组跨卡、跨组跨卡、同组反向传输。
组内顺序使用固定种子打乱，基线按相同方向、大小、SDMA 和轮次进行匹配。
当前默认映射依据服务器 fpga05 的 HIP --list，0/1 同组，0/2 跨组。
更换机器或设备可见性后需重新核对，使用 --device / --same-group / --cross-group 指定。

```bash
mkdir -p build results
/opt/rocm/bin/hipcc -O2 -std=c++17 src/transfer_bench.cpp -o build/transfer_bench
python3 scripts/run_campaign.py --out results/campaign_01 --plan-only
nohup python3 -u scripts/run_campaign.py --out results/campaign_01 > results/campaign_01.log 2>&1 &
echo $!
tail -f results/campaign_01.log
```

tail 的 Ctrl+C 只退出查看日志。运行结束会打印 Complete，并输出 summary.json、summary.txt
和包含原始 CSV 的 results/campaign_01.tar.gz。汇总去除共同时间区间首尾各一秒，
双进程必须有至少半段实验时长的重叠区间。peer 的统计量也保留在汇总中。
原始 CSV 数量较多，预留数 GB 磁盘空间。压缩包位于实验目录旁，避免把自己打包。

中断后用相同参数和 --resume 续跑，成功项跳过，失败项保留并重试到新 attempt 目录：

```bash
nohup python3 -u scripts/run_campaign.py --out results/campaign_01 --resume > results/campaign_01_resume.log 2>&1 &
```

同一个实验目录只能由一个 campaign 进程使用。确认旧进程退出后再续跑。
续跑校验二进制和执行脚本的哈希及参数；更新这些文件需新建实验目录。
失败时 campaign 停止，检查该项 attempt 日志。默认继承 CPU/内存策略，本批尚不独立操控 NUMA。
环境变量设置不证明实际 SDMA/blit 路径，此处用于刻画传输模式差异。

## 单项运行

只在已获分配的 GPU 上运行，先确认设备索引。可见设备环境变量会重映射 HIP 索引。
以下例子使用 HIP 索引 0 和 1：

```bash
python3 scripts/run.py --device 0 --out results/baseline_0
python3 scripts/run.py --device 0 --peer 1 --out results/pair_0_1
python3 scripts/run.py --device 0 --peer 0 --out results/same_gpu
python3 scripts/run.py --device 0 --peer 1 --peer-direction d2h --out results/opposite
python3 scripts/run.py --device 0 --peer 1 --sdma 0 --out results/pair_blit
python3 scripts/summarize.py results/baseline_0/probe.csv
python3 scripts/summarize.py results/pair_0_1/probe.csv
```

输出目录必须为新目录，防止覆盖。默认每进程 16 MiB 缓冲区、20 秒测量。
用 --bytes、--seconds、--memory pinned|pageable、--direction h2d|d2h 调整。
--sdma default 会移除子进程 HSA_ENABLE_SDMA，0/1 显式设置该变量。
实际复制路径须结合服务器 ROCm 版本及 profiler 确认。

## 计时与解释

每个样本计时 hipMemcpyAsync 提交至 hipStreamSynchronize 完成的主机端持续时间，包含提交、排队、复制与等待。CSV 的 unix_start 为样本开始时间。GB/s 使用十进制字节。
每次仅有一笔在途复制，重复利用相同缓冲区，初始化和十次预热在计时外，结束后检查数据。
CSV 输出位于测量区间之间，可能改变请求节奏，当前结果用于低队列深度隔离基线。
pageable 内存可能同步或使用中间缓冲，不能把两类内存的差异直接归因于 PCIe。
系统没有执行 NUMA 绑定，首次接触主机内存的 CPU 位置可能影响结果。可在启动命令外加 numactl，记录绑定配置。

双进程约定同一未来时间开始，初始化过慢可能错过时刻。检查两份 CSV 的时间覆盖范围，
再用 summarize.py --start UNIX_SECONDS --end UNIX_SECONDS 选取共同稳定区间。
至少独立重复三次，交错基线与共跑顺序。记录频率、后台任务和拓扑。干扰本身尚不能证明信息泄漏。
环境采集会记录主机及设备标识，分享前查看内容。

results/ 和 build/ 默认不提交。保存结果时同时保留 environment.json、run.json、
原始 CSV 和对应 Git 提交号。未提交代码由 git status 记录。

## TCC 三类计数器的行为响应矩阵

`scripts/run_tcc_counter_semantics.py` 在单个 MI210 上逐项测量连续读、热点重复读、连续写、
无地址冲突的原子加法，以及寄存器计算对照。读/写/原子覆盖 1、16、64 MiB；每个目标 dispatch
之前先扫描独立的 64 MiB 缓冲区，减少前一项留下的 L2 状态。每个独立运行随机打乱条件，默认
8 个完整进程重复、每种条件每进程 4 次。

同一序列分两组运行：`TCC_READ/TCC_REQ/TCC_BUSY` 和 `TCC_READ/TCC_HIT/TCC_MISS`。这让目标
三计数器在同一 dispatch 上可直接比较，命中/未命中数据则来自配对重跑。该实验用于测量计数器
对受控行为的响应，不是跨进程监听或攻击演示。计数器值按 32 个暴露实例求和；`TCC_BUSY`
保留原始计数，不换算成 GPU 利用率。热点读每次执行相同数量的 load，但地址限制在 512 KiB。

在服务器上拉取后运行：

```bash
git pull --ff-only
nohup python3 -u scripts/run_tcc_counter_semantics.py \
  --device 0 --repeats 8 --rounds 4 --seed 20261214 \
  --out results/tcc_counter_semantics_01 \
  > results/tcc_counter_semantics_01.console.log 2>&1 < /dev/null &
echo $! > results/tcc_counter_semantics_01.pid
```

检查状态：

```bash
tail -n 30 results/tcc_counter_semantics_01.console.log
find results/tcc_counter_semantics_01 -name complete.json -type f | wc -l
pgrep -af 'run_tcc_counter_semantics.py|rocprofv3|tcc_counter_semantics_probe'
test -f results/tcc_counter_semantics_01/complete.json && echo EXPERIMENT_COMPLETE
test -f results/tcc_counter_semantics_01.tar.gz && echo ARCHIVE_READY
```

完成后把 `results/tcc_counter_semantics_01.tar.gz` 发回。若有任务失败，也先发这个部分归档和
`tail -n 80 results/tcc_counter_semantics_01.console.log`，其中保留失败 attempt 的 profiler 日志。
这批数据的解释记录在 [tcc_counter_semantics_01_analysis.md](docs/tcc_counter_semantics_01_analysis.md)。

## TCC 请求步长与原子竞争（tcc_request_granularity_02）

上一批中连续读 kernel 每个 block 都写一个校验值，这些输出也进入了 `TCC_REQ/BUSY`。
本批把读校验输出缩减到单个全局 store，并固定每项为 262144 次 32-bit 操作，改变相邻
lane 的地址步长（4/32/64/128/256 B）。读、写、独立地址原子分别测量；`Q` 是相同数量的
原子操作竞争同一个地址。这样可以分开观察地址跨度、读写类型与同地址原子竞争的影响。

运行方式：

```bash
git pull --ff-only
python3 scripts/run_tcc_request_granularity.py \
  --device 0 --repeats 8 --rounds 4 --seed 20261215 \
  --out results/tcc_request_granularity_02 --plan-only
nohup python3 -u scripts/run_tcc_request_granularity.py \
  --device 0 --repeats 8 --rounds 4 --seed 20261215 \
  --out results/tcc_request_granularity_02 \
  > results/tcc_request_granularity_02.console.log 2>&1 < /dev/null &
echo $! > results/tcc_request_granularity_02.pid
```

检查运行和归档：

```bash
tail -n 30 results/tcc_request_granularity_02.console.log
find results/tcc_request_granularity_02 -name complete.json -type f | wc -l
pgrep -af 'run_tcc_request_granularity.py|rocprofv3|tcc_request_granularity_probe'
test -f results/tcc_request_granularity_02/complete.json && echo EXPERIMENT_COMPLETE
test -f results/tcc_request_granularity_02.tar.gz && echo ARCHIVE_READY
```

完成后发送 `results/tcc_request_granularity_02.tar.gz`；若未完成，发送部分归档和
`tail -n 80 results/tcc_request_granularity_02.console.log`。

02 结果分析见 [tcc_request_granularity_02_analysis.md](docs/tcc_request_granularity_02_analysis.md)。主要观察是地址步长改变 TCC 请求数和 busy-cycle 总量；同地址原子计数也明显低于独立地址原子。数据与“请求合并/地址分布值得继续追查”一致，但还没有确认映射函数或合并发生的硬件层级。

## TCC 计数器操作数斜率校准（tcc_counter_semantics_02）

前两批已比较读、热点读、写、不同地址原子、同地址原子与地址步长。本批固定相邻地址相隔 128B，重点改变每个 dispatch 的逻辑操作数（1/32/256/4,096/65,536/262,144），并让读、写、不同地址原子、同址原子和寄存器控制共用同一个 kernel code object。每个条件在同一个 profiler 执行内随机顺序重复四次，目标 dispatch 前运行独立 64 MiB scrub kernel。这样可观察 `TCC_READ/TCC_REQ/TCC_BUSY` 是否随操作数增长，并用 `TCC_WRITE/TCC_ATOMIC/TCC_HIT/TCC_MISS` 交叉核对。

共 8 次独立重复、3 组 profiler counter、30 个操作/操作数条件、每条件 4 轮，即 2,880 个测量 dispatch，另有同数目的 scrub dispatch。归档分析会输出同操作数 `C` 控制的配对差值；差值是校准对照，不假设硬件计数严格可加。

服务器运行：

```bash
git -c http.version=HTTP/1.1 pull --ff-only
git log -1 --oneline
python3 scripts/run_tcc_counter_semantics_02.py \
  --device 0 --repeats 8 --rounds 4 --seed 20261221 --timeout 1200 \
  --out results/tcc_counter_semantics_02 --plan-only
nohup python3 -u scripts/run_tcc_counter_semantics_02.py \
  --device 0 --repeats 8 --rounds 4 --seed 20261221 --timeout 1200 \
  --out results/tcc_counter_semantics_02 \
  > results/tcc_counter_semantics_02.console.log 2>&1 < /dev/null &
echo $! > results/tcc_counter_semantics_02.pid
```

运行状态与结束检查：

```bash
tail -n 30 results/tcc_counter_semantics_02.console.log
find results/tcc_counter_semantics_02 -name complete.json -type f | wc -l
pgrep -af 'run_tcc_counter_semantics_02.py|rocprofv3|tcc_counter_semantics_probe'
test -f results/tcc_counter_semantics_02/complete.json && echo EXPERIMENT_COMPLETE
test -f results/tcc_counter_semantics_02.tar.gz && echo ARCHIVE_READY
```

成功应有 28 个 `complete.json`，顶层记录 2,880 个测量 dispatch。完成后发送 `results/tcc_counter_semantics_02.tar.gz`；若失败或中断，也发送部分归档和 `tail -n 100 results/tcc_counter_semantics_02.console.log`。协议和解释边界见 [tcc_counter_semantics_02_protocol.md](docs/tcc_counter_semantics_02_protocol.md)。

## 同进程与跨进程的 TCC 计数器对照（tcc_counter_scope_01）

### MI210 计数器清单

先记录当前 ROCm 安装实际列出的 TCC 事件。脚本只查询 profiler 的可用事件列表，若安装版本支持 `pmc-check`，还保存几组事件的静态兼容性检查输出。静态检查结果不能代替 device-counting 的实测采集。

```bash
git -c http.version=HTTP/1.1 pull --ff-only
python3 scripts/inventory_tcc_counters.py --device 0 --out results/tcc_inventory_01
```

成功时发送 `results/tcc_inventory_01.tar.gz`。若清单查询失败，发送 `results/tcc_inventory_01/inventory_attempts.json`。

之前的跨进程实验由一个进程调用 ROCprofiler device-counting API，另一个进程发起 GPU 访存。`rocprofv3` 单进程 dispatch profiling 不能作为严格对照，因为它使用不同的计数器采集路径和时间窗口。本实验在两种拓扑中使用同一 device-counting sampler、同一组 `TCC_READ/TCC_REQ/TCC_BUSY`、同一读 kernel 和相同的随机 active/idle 时隙：

- `local_read_t`：计数器采样进程同时在工作线程中执行读 kernel；`local_sham` 保留同进程结构和时隙，但不发 kernel。
- `cross_read_t`：sampler 不发 kernel，另一个 HIP 进程执行相同读 kernel；`cross_sham` 启动独立 sham 进程但不发 kernel。

每个重复编号在四种条件中共享同一随机时隙序列，运行顺序整体随机化；默认 8 个匹配重复、每次 32 个 500 ms 时隙，总计 32 runs、约 8.5 分钟。主要比较完整 run 的 active-minus-idle 计数变化：先比较每种拓扑的 read_t 与 sham，再比较两种拓扑的差中之差。分析同时报告原始采样值和相邻样本正增量，避免预设 SDK 返回累计值或区间值。样本和时隙都不作为独立重复。所有计数按 SDK 返回的实例求设备总和；该实验不验证 ordinal 与物理 TCC 编号的对应关系。

服务器运行：

```bash
git -c http.version=HTTP/1.1 pull --ff-only
git log -1 --oneline
python3 scripts/run_tcc_counter_scope_control.py \
  --device 0 --runs 8 --slots 32 --slot-ms 500 --period-ms 100 \
  --working-set-mib 64 --seed 20261217 \
  --out results/tcc_counter_scope_01 --plan-only
nohup python3 -u scripts/run_tcc_counter_scope_control.py \
  --device 0 --runs 8 --slots 32 --slot-ms 500 --period-ms 100 \
  --working-set-mib 64 --seed 20261217 \
  --out results/tcc_counter_scope_01 \
  > results/tcc_counter_scope_01.console.log 2>&1 < /dev/null &
echo $! > results/tcc_counter_scope_01.pid
```

查看进度和是否完成：

```bash
tail -n 30 results/tcc_counter_scope_01.console.log
find results/tcc_counter_scope_01 -mindepth 2 -maxdepth 2 -name complete.json -type f | wc -l
pgrep -af 'run_tcc_counter_scope_control.py|tcc_device_counter_probe|tcc_counter_victim'
test -f results/tcc_counter_scope_01/complete.json && echo EXPERIMENT_COMPLETE
test -f results/tcc_counter_scope_01.tar.gz && echo ARCHIVE_READY
```

完整时应有 32 个 run-level `complete.json`。结束后发送 `results/tcc_counter_scope_01.tar.gz`，若失败则发送部分归档和 `tail -n 100 results/tcc_counter_scope_01.console.log`。

## TCC 实例响应与 128B 对齐偏移（tcc_instance_offset_01）

本轮固定每个 dispatch 为 262,144 次同地址 atomicAdd，并在每次测量前运行 64 MiB scrub。`I0..I31` 扫描同一 128B 区域内的 word offset；`L0..L31` 扫描每隔 128B 的地址。每个被测地址都写入实际 device address，并保留 32 项 TCC counter 向量。这样可以判断偏移是否改变 ordinal 响应分布，同时避免把没有物理标签的 ordinal 误称为 TCC 编号。

服务器运行：

```bash
git pull --ff-only
git log -1 --oneline
python3 scripts/run_tcc_instance_offset_probe.py \
  --device 0 --repeats 8 --rounds 4 --seed 20261216 \
  --out results/tcc_instance_offset_01 --plan-only
nohup python3 -u scripts/run_tcc_instance_offset_probe.py \
  --device 0 --repeats 8 --rounds 4 --seed 20261216 \
  --out results/tcc_instance_offset_01 \
  > results/tcc_instance_offset_01.console.log 2>&1 < /dev/null &
echo $! > results/tcc_instance_offset_01.pid
```

运行状态与结束检查：

```bash
tail -n 30 results/tcc_instance_offset_01.console.log
find results/tcc_instance_offset_01 -name complete.json -type f | wc -l
pgrep -af 'run_tcc_instance_offset_probe.py|rocprofv3|tcc_instance_offset_probe'
test -f results/tcc_instance_offset_01/complete.json && echo EXPERIMENT_COMPLETE
test -f results/tcc_instance_offset_01.tar.gz && echo ARCHIVE_READY
```

完整运行应有 16 个 profile task 完成，`complete.json` 文件计数为 19（含 2 个 preflight 和顶层完成文件），顶层记录 4096 个测量 dispatch。完成后发送 `results/tcc_instance_offset_01.tar.gz`；若未完成，也发送当前部分归档和 `tail -n 80 results/tcc_instance_offset_01.console.log`。

### 从现有 tcc_instance_offset_02 结果重建汇总

`tcc_instance_offset_02` 的 16 个 profiling task 已全部完成，但旧汇总逻辑在 cache profile 查找不存在的 `TCC_REQ` 字段时报错。修复后可只重建汇总，不会重新编译或运行 GPU：

```bash
git pull --ff-only
git log -1 --oneline
python3 scripts/run_tcc_instance_offset_probe.py \
  --out results/tcc_instance_offset_02 --analyze-only
```

检查顶层 `complete.json` 和 `analysis.txt` 是否生成：

```bash
test -f results/tcc_instance_offset_02/complete.json && echo ANALYSIS_COMPLETE
cat results/tcc_instance_offset_02/analysis.txt
test -f results/tcc_instance_offset_02.tar.gz && echo ARCHIVE_READY
```

完成后发送重建后的 `results/tcc_instance_offset_02.tar.gz`。初步结果记录在 [tcc_instance_offset_02_analysis.md](docs/tcc_instance_offset_02_analysis.md)。

## TCC 16KiB 地址窗口与 64B 起点相位扫描（tcc_offset_phase_01）

上一轮发现：同一 128B 区域内 word 偏移的主导 ordinal 一致；128B 步进时相邻两项共用 ordinal。下一轮扩大到 16KiB 窗口，并在每个 256B 块内比较 0/64/128/192B 四种起点相位。每个目标 dispatch 仍是同地址 atomicAdd，固定 262,144 次；只改变目标地址。脚本记录 32 项计数器向量、device address 和每个 phase/chunk 的 ordinal 映射。

8 次独立重复、4 轮随机顺序、256 个 phase/chunk 组合、traffic/cache 两组，共计 16,384 个测量 dispatch（另有同数目的 scrub dispatch）。

服务器运行：

```bash
git pull --ff-only
git log -1 --oneline
python3 scripts/run_tcc_offset_phase_probe.py \
  --device 0 --repeats 8 --rounds 4 --seed 20261218 --timeout 1200 \
  --out results/tcc_offset_phase_01 --plan-only
nohup python3 -u scripts/run_tcc_offset_phase_probe.py \
  --device 0 --repeats 8 --rounds 4 --seed 20261218 --timeout 1200 \
  --out results/tcc_offset_phase_01 \
  > results/tcc_offset_phase_01.console.log 2>&1 < /dev/null &
echo $! > results/tcc_offset_phase_01.pid
```

检查运行状态：

```bash
tail -n 30 results/tcc_offset_phase_01.console.log
find results/tcc_offset_phase_01 -name complete.json -type f | wc -l
pgrep -af 'run_tcc_offset_phase_probe.py|rocprofv3|tcc_offset_phase_probe'
test -f results/tcc_offset_phase_01/complete.json && echo EXPERIMENT_COMPLETE
test -f results/tcc_offset_phase_01.tar.gz && echo ARCHIVE_READY
```

完整运行应有 19 个 `complete.json`，顶层完成文件记录 16,384 个测量 dispatch。结果归档会包含 `phase_mapping.csv`、`instance_vectors.csv`、`run_summary.csv` 和 `analysis.txt`。完成后发送 `results/tcc_offset_phase_01.tar.gz`；若未完成，也发送部分归档和 `tail -n 100 results/tcc_offset_phase_01.console.log`。

## TCC 高位地址 bit 翻转扫描（tcc_offset_highbit_01）

`tcc_offset_phase_01` 中 256B 步进的 32 个地址在 8KiB 后重复；同一 256B 块内改变 64B phase 没有改变主导 ordinal。下一步固定地址低 13 bit 和块内 chunk，只翻转绝对 device address 的 bit 13–19：H0 是基线，H1–H7 分别 XOR 单个位。程序在 64 MiB 分配区内选 1 MiB 对齐的内部锚点，使上、下方向的 XOR 地址都落在分配区；每个目标 dispatch 对单一地址执行 262,144 次 atomicAdd，前面运行独立 64 MiB scrub kernel。

8 次独立 profiler 执行重复、每种条件 4 轮随机顺序、256 个 bit/chunk 条件、traffic/cache 两组，共计 16,384 个测量 dispatch，另加同数目的 scrub dispatch。每个 profiler 执行约 2,048 次 kernel launch，整轮通常需要较长时间。

服务器上更新代码并查看计划：

```bash
git -c http.version=HTTP/1.1 pull --ff-only
git log -1 --oneline
python3 scripts/run_tcc_offset_highbit_probe.py \
  --device 0 --repeats 8 --rounds 4 --seed 20261220 --timeout 1200 \
  --out results/tcc_offset_highbit_01 --plan-only
```

正式运行：

```bash
nohup python3 -u scripts/run_tcc_offset_highbit_probe.py \
  --device 0 --repeats 8 --rounds 4 --seed 20261220 --timeout 1200 \
  --out results/tcc_offset_highbit_01 \
  > results/tcc_offset_highbit_01.console.log 2>&1 < /dev/null &
echo $! > results/tcc_offset_highbit_01.pid
```

查看是否仍在运行以及是否完整结束：

```bash
tail -n 30 results/tcc_offset_highbit_01.console.log
find results/tcc_offset_highbit_01 -name complete.json -type f | wc -l
pgrep -af 'run_tcc_offset_highbit_probe.py|rocprofv3|tcc_offset_highbit_probe'
test -f results/tcc_offset_highbit_01/complete.json && echo EXPERIMENT_COMPLETE
test -f results/tcc_offset_highbit_01.tar.gz && echo ARCHIVE_READY
```

完整结果应有 19 个 `complete.json`，顶层记录 16,384 个测量 dispatch。归档包含 `highbit_mapping.csv`、`instance_vectors.csv`、`run_summary.csv` 和 `analysis.txt`。完成后发送 `results/tcc_offset_highbit_01.tar.gz`；若失败或中断，也发送当前 `.tar.gz` 和 `tail -n 100 results/tcc_offset_highbit_01.console.log`。阶段结果解释见 [tcc_offset_phase_01_analysis.md](docs/tcc_offset_phase_01_analysis.md)。

## Git 与远程仓库

先在 GitHub/GitLab/Gitee 上建立空仓库（不要自动添加 README），复制 SSH 或 HTTPS 地址。
本地在本目录执行：

```powershell
git add .
git commit -m "Add MI210 transfer isolation baseline"
git branch -M main
git remote add origin <仓库地址>
git push -u origin main
```

若 commit 要求身份，在本仓库设置自己的信息：

```powershell
git config user.name "你的名字"
git config user.email "你的邮箱"
```

如果 origin 已存在，先 git remote -v 检查，需要修改时执行 git remote set-url origin <仓库地址>。
SSH 需各机器配置公钥，HTTPS 使用平台支持的凭据，不把令牌写入代码或远程 URL。

服务器：

```bash
git clone <仓库地址> mi210-transfer-lab
cd mi210-transfer-lab
git log -1 --oneline
# 编译并运行上面的命令
```

后续本地修改后 add / commit / push。服务器在没有本地修改时执行 git pull --ff-only，
然后重新编译。把运行命令、run.json、日志和汇总发回本地用于分析。
