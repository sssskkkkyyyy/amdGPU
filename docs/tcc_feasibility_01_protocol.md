# TCC 路由可行性侦察实验（tcc_feasibility_01）

## 要回答的问题

Calibration 02 已把 `TCC_READ` 的 read/control 总量差校准到接近预期值，但当时每个地址模式只测一次，模式还分布在不同内存区域。因此跨 run 的实例向量不一致，无法判断是计数器序列顺序、内存分配还是地址模式造成的。

本实验是进入 TCC 争用实验前的 go/no-go 检查，回答三件事：

1. 同一 allocation、同一地址模式重复测量时，32 个序列 ordinal 的差值向量是否稳定？
2. 在请求数相同的条件下，不同步长/基址模式之间的差别是否大于重复测量噪声？
3. 相同相对模式放到第二个独立 allocation 后，实例分布是否保留？

这仍是单进程合成微基准，不启动第二个进程，不发送数据，也不代表已经有 TCC 信道。

## 设计

- 每个独立 run 创建两个 34 MiB GPU allocation；每个 allocation 内使用 4 种 stride（128、512、2,048、8,192 B）和 3 种基址偏移（0、4 KiB、64 KiB）。
- 每种模式固定访问 4,096 个地址；每个 allocation 内重复 3 次。read/control 使用同一个 HIP kernel、固定网格和输出路径，按配对随机排序。
- 每个 run 144 个目标 dispatch；默认 4 个完整独立 run，共 576 个 dispatch。计数器为 `TCC_READ`、`TCC_REQ`、`TCC_BUSY`，启动前自动确认每项返回 32 个实例值。
- 每个模式的 `read-control` 差值用于抵消固定的输出写入等活动。主要分析 `TCC_READ`；`TCC_REQ`、`TCC_BUSY` 作旁证。负差值截断后的归一化向量只作描述统计，不能当成物理 TCC 请求账本。
- AMD 将 `TCC_READ[n]` 定义为发往 L2 的读请求数，因此重复访问仍会产生 L2 read request 计数，即使数据已驻留在 L2。结果会逐组检查 read-control 总差是否约为 4,096；偏离时先判为计数/基线异常，不解释地址映射。[MI200 计数器定义](https://rocm.docs.amd.com/en/docs-6.0.0/conceptual/gpu-arch/mi200-performance-counters.html)
- 独立统计单位为完整 run。run 内 3 次重复只用于估算向量稳定性，不作为独立样本。

GPU allocation 总量约 68 MiB。最大虚拟地址跨度约 32.1 MiB，但每种模式只访问 4,096 条分散的 cache line，数据足迹远小于 MI210 的 8 MiB L2；每种模式发出同样的 4,096 次读取，避免上一轮 stride 改变时请求数量也随之改变。多分配区域用于检查地址模式的重复性，不代表物理页连续。

## 在服务器运行

在 `fpga05` 的仓库根目录执行：

```bash
git pull --ff-only
python3 scripts/run_tcc_feasibility.py \
  --plan-only --device 0 --runs 4 \
  --out results/tcc_feasibility_01
```

计划应显示每 run 144 个 paired read/control dispatch、总计 576 个。确认后启动：

```bash
mkdir -p results
nohup python3 -u scripts/run_tcc_feasibility.py \
  --device 0 --runs 4 \
  --out results/tcc_feasibility_01 \
  > results/tcc_feasibility_01.console.log 2>&1 < /dev/null &
echo $! > results/tcc_feasibility_01.pid
```

查看运行是否结束：

```bash
tail -n 30 results/tcc_feasibility_01.console.log
find results/tcc_feasibility_01/run_* -name complete.json -type f | wc -l
pgrep -af 'run_tcc_feasibility.py|rocprofv3|tcc_feasibility_probe'
test -f results/tcc_feasibility_01.tar.gz && echo ARCHIVE_READY
```

完成标志是控制台最后显示 `Complete:`、`complete.json` 数量为 4，并生成 `.tar.gz`。上传 `results/tcc_feasibility_01.tar.gz`；若失败，再附 `tail -n 80 results/tcc_feasibility_01.console.log` 和失败 attempt 的 `profile.log`。中断后确认旧进程退出，再用相同参数和 `--resume` 续跑。

## 预先判读规则

- **先看重复稳定性：** 同一 allocation、同一模式的重复向量如果不相似，则当前 per-instance ordinal 不足以支持映射推断；先检查数据质量，不做争用实验。
- **再看模式差异：** 不同步长/offset 的分布差异应明显超过同一模式重复之间的波动，并在多个 run 中重现。只有总量变化不算路由证据。
- **再看 allocation 变化：** 同一模式跨两个 allocation 若变化明显，说明经验映射可能依赖分配/页放置；后续结论必须限定到 allocation，并先检查跨 run 的排序稳定性。
- **区分 ordinal 重排：** 报告会同时给跨 run 的 ordinal 对齐相似度和排序后分布差异。若前者差、后者小，较符合实例值顺序重排；若两者都差，分配或映射分布不稳定。
- 只有重复向量稳定、模式差异超过噪声且跨独立 run 可重现，才进入下一阶段：用少量预先选定的模式做同卡双进程“预测重叠 vs 预测分离”争用测试。该阶段仍需控制 CU、总流量、HBM 和时钟因素。

未达到上述门槛不等于证明 TCC 没有 hash；它说明当前 ROCm 用户态观测方法不足以稳定恢复映射，应暂停完整 hash 逆向和 TCC 信道主张，转向已有的 DMA/主机传输研究支线。
