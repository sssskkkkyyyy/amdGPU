# MI210 局部性与计数器机制批量实验

本批验证两件事。访问顺序带来的差异是否伴随 L2 命中/未命中变化，以及关闭 profiler 后执行时间差是否仍存在。

默认 16 轮，每轮以随机顺序运行 4 个工作集大小和 3 种采集模式，共 192 个独立进程任务。每任务预热 T/S/C 各一次，再进行 30 组随机顺序的 T/S/C，共 17,280 次有效 dispatch。实际运行时间取决于服务器的 profiler 启动成本，日志持续记录已完成进度和累计时间。

| 维度 | 设置 |
|---|---|
| 工作集 | 1、4、16、64 MiB |
| unprofiled | 不运行 rocprofv3，记录 HIP event 时间 |
| traffic | TCC_READ、TCC_REQ、TCC_BUSY 和 profiler dispatch 时间 |
| cache | TCC_READ、TCC_HIT、TCC_MISS 和 profiler dispatch 时间 |
| T / S | 立即复用 / 每线程扫描后复用 |
| C | 计算参考，不匹配读取任务的时长 |

每个 T/S kernel 执行 256 MiB 的逻辑读取，所触及数据集随工作集参数变化。每线程固定 256 次读取，T/S 每个地址的读取次数相同。1 MiB 下 T/S 的地址序列完全相同，为负对照。它们仍有参数与调度差异，不能预设测得差异必定为零。GPU 并发调度会影响实际缓存占用，不能把源码中的 tile 直接当作瞬时 L2 工作集。

计数器先执行小规模真实采集检查，要求每个 counter 返回 32 条有限非负数值，并核对 kernel 数量、类型和时间戳。组合失败时逐个采集计数器，并在 modes.json 记录实际方案。单独采集也失败时保存日志与部分归档，避免把计数器缺失当成零。预检查不进入正式分析。

不同采集模式来自独立执行。仅同时取得 HIT/MISS 时计算 MISS/(HIT+MISS)，该比值覆盖这些计数器定义的请求类型，不能直接称为只针对读请求的 miss rate。不会将分组采集值拼接成同一次 dispatch 的比例。BUSY/dispatch_us 仍作为派生诊断量，未校正频率或计数器区间差异。

普通运行的 HIP event 时间与 profiling 下的 HIP event 和 dispatch 时间分别报告。数据验证和拷回发生在 event 计时之外，但仍可能影响下一次 kernel 的缓存状态。本批延续该方法，关注轮内对照。工作集大小改为运行参数可能改变编译代码，结论优先使用新批次内 T/S 的比较。

本批采集自身进程的 dispatch 数据。它为后续跨进程观察提供机制依据，不能单独作为跨进程模式识别成功的证据。

## 启动

在服务器的原仓库目录执行，GPU 0 上本批任务按顺序运行。避免同时启动此前的 profiler campaign。

```bash
git pull --ff-only
mkdir -p results

python3 scripts/run_locality_matrix.py \
  --device 0 --out results/locality_matrix_01 --plan-only

nohup python3 -u scripts/run_locality_matrix.py \
  --device 0 --out results/locality_matrix_01 \
  > results/locality_matrix_01.console.log 2>&1 < /dev/null &
echo $! > results/locality_matrix_01.pid
```

plan-only 不创建输出目录。正式运行自动编译，无须先 build-only。默认使用 /opt/rocm，可用 ROCM_ROOT 指定安装路径。

## 进度和完成检查

```bash
tail -n 30 results/locality_matrix_01.console.log
pgrep -af 'run_locality_matrix.py|locality_matrix_probe|rocprofv3'
test -f results/locality_matrix_01/complete.json && echo EXPERIMENT_COMPLETE
test -f results/locality_matrix_01.tar.gz && echo ARCHIVE_READY
```

日志末尾出现 Complete，且 EXPERIMENT_COMPLETE、ARCHIVE_READY 均存在，表示所有任务及打包完成。Partial 表示还有失败任务。压缩包也会包含失败日志，所以仅出现 ARCHIVE_READY 不代表测量全部成功。正常组合下应完成 192 个任务；若触发单计数器回退，任务总数增加，以 plan.json 和日志分母为准。

## 断点续跑

确认上一个 runner 已退出后，使用同一仓库版本执行。脚本验证源码、参数和二进制哈希，跳过成功任务，将失败任务放到新的 attempt 目录重试。参数或源码变化时应改用新结果目录。

```bash
nohup python3 -u scripts/run_locality_matrix.py \
  --device 0 --out results/locality_matrix_01 --resume \
  >> results/locality_matrix_01.console.log 2>&1 < /dev/null &
echo $! > results/locality_matrix_01.pid
```

不要同时运行两个指向相同输出目录的 runner。

## 回传

发送 results/locality_matrix_01.tar.gz。归档包含环境、编译记录、预检查、逐任务命令和日志、原始 profiler JSON、时长、验证后的逐 dispatch 记录、整进程中位数及总分析。失败时发送同一归档即可。未打包二进制以减少传输量。

分析以完整进程为重复单位。首先查看 1 MiB 负对照，再看 4/16/64 MiB 下未启用 profiler 的 T/S 时差，以及 HIT/MISS 是否随访问顺序改变。优先根据这些结果决定下一步，低位地址映射继续暂停。
