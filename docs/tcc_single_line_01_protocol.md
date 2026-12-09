# 单地址 TCC 路由正对照（tcc_single_line_01）

## 目的

可行性侦察 01 表明计数器基线和 ordinal 稳定，但 4,096 个唯一地址聚合后的向量近乎均匀。下一步不扩大地址集合，而是给计数器一个强的正对照：同一个 kernel dispatch 中，所有线程读取同一个 GPU 地址。一个地址的请求应被路由到同一个 TCC；硬件可把同一 wavefront 的重复 lane 请求合并，因此不预设总请求数，只检查 `TCC_READ(read)-TCC_READ(control)` 是否集中在稳定实例上。

这仍是单进程仪器校准，不测争用或信道。只有若单地址正对照能被稳定观察，之后才值得选择预计同 TCC/不同 TCC 的地址对做双进程测试。

## 设计

- 候选地址为同一分配起点后 `0, 256, ..., 7,936 B` 的 32 个位置，覆盖 AMD 文档所述 256 B interleave 的一组低位偏移。
- 每个 dispatch 的 65,536 个 GPU 线程都访问同一个地址（stride=0）；read/control 仍复用同一 kernel、网格、归约和 256 个输出写入。
- 每个 run 有两个独立分配；每个候选地址在每个分配内重复两次，read/control 的先后顺序随机。默认 4 个独立 run，每轮 256 个目标 dispatch，总计 1,024 个。
- 初始化会自动确认三个 TCC counter 各有 32 个值。`TCC_READ` 总数可能受 wavefront 合并及 L1 行为影响，不设预期总量；主要看 read-control 的分布是否集中、同一地址的重复向量是否相似、不同偏移是否转向不同 ordinal。
- 32 个序列 ordinal 仍是 profiler JSON 中的记录次序；即使结果集中，也不直接把 ordinal 命名为硬件 TCC 编号。

## 服务器运行

在 `fpga05` 仓库根目录执行：

```bash
git pull --ff-only
python3 scripts/run_tcc_single_line.py \
  --plan-only --device 0 --runs 4 \
  --out results/tcc_single_line_01
```

计划应显示每轮 256 个目标 dispatch、总计 1,024 个。确认后启动：

```bash
mkdir -p results
nohup python3 -u scripts/run_tcc_single_line.py \
  --device 0 --runs 4 \
  --out results/tcc_single_line_01 \
  > results/tcc_single_line_01.console.log 2>&1 < /dev/null &
echo $! > results/tcc_single_line_01.pid
```

检查进度和结束状态：

```bash
tail -n 30 results/tcc_single_line_01.console.log
find results/tcc_single_line_01/run_* -name complete.json -type f | wc -l
pgrep -af 'run_tcc_single_line.py|rocprofv3|tcc_feasibility_probe'
test -f results/tcc_single_line_01.tar.gz && echo ARCHIVE_READY
```

完成时日志显示 `Complete:`、完成标记为 4，并生成归档。把 `results/tcc_single_line_01.tar.gz` 发回；失败时附控制台日志末尾和失败 attempt 的 `profile.log`。中断后先确认原进程结束，再使用相同参数加 `--resume`。

## 判读

- 每个 read-control 差值应为正，且归一化差值向量集中在一个或少数几个 ordinal；如果不同 offset 稳定地落在不同 ordinal，这是计数器可观察地址路由的正面证据。
- 同一地址在两次重复、两个分配和不同 run 中应保持相同或可解释的分布。只有一个 run 内的集中度不够。
- 如果总差接近零或分散在多个 ordinal，先查看 `tcc_feasibility_deltas.csv` 和 profile 日志，判断是否为 L1/计数器可见性问题；不能直接判成 TCC 没有地址映射。
- 若同一地址稳定集中而不同地址的 ordinal 也稳定区分，下一轮才选取同 ordinal 与不同 ordinal 的地址对，进行固定访问量的跨进程同卡争用测试。
