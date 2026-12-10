# MI210 TCC 用户态跨进程计数器可见性 01

## 问题与威胁模型

已有 `tcc_counter_smoke_01` 证明普通用户可用 `rocprofv3` 采集自己被 profile 的 kernel 的 TCC dispatch counters；它没有证明 spy 能看到另一个进程的访问。本实验单独验证后者：**一个不发 GPU kernel 的普通用户 spy 进程，能否通过 ROCprofiler-SDK device counting service 读到同卡独立 victim 进程的 TCC 活动。**

Spy 和 victim 是两个独立进程，各自只有自己的 allocation。Spy 直接调用 ROCprofiler-SDK device counting service；不使用 `sudo`、不通过 `rocprofv3 --pmc` dispatch 归因，也不启动自己的测量 kernel。程序创建 SDK 要求的计数缓冲区，同时从同步采样 API 取回记录；缓冲回调丢弃重复副本。程序同时记录有效 UID 和 `CapEff`，避免把“没有 sudo”误当成“没有额外 capability”。

这是设备级计数器权限/可见性实验，不是隐蔽信道。设备级 counter 可能聚合整张 GPU 的工作，若成功也只证明 observer 能读出 victim-correlated device activity，不代表计数器能识别任意进程或恢复其地址。

## 实验设计

- 3 个独立 `read` run：每轮 32 个随机交错的 0.5 秒 active/idle slot。victim 只在 active slot 循环读取自己的 64 MiB allocation。
- 3 个 `sham` run：victim 进程和随机 pseudo-label schedule 保持一致，但在测量 slot 中不发 GPU kernel。
- Spy 以 100 ms 周期采集设备级 `TCC_READ/TCC_REQ/TCC_BUSY`。计数器 SDK profile 在 sampler 初始化后运行；samples CSV 记录每个时间点和各 instance 的原始值。父脚本和 sampler 都记录 UID/组与 `CapEff`，sampler 在 profiler 初始化前写出自身凭据，因此权限拒绝时也保留证据；父脚本还记录 `/dev/kfd` 与 render 节点的读写访问状态。
- 统计单位为完整 run。slot 和计数器 sample 是 run 内嵌套观测。分析同时检查原始值和相邻样本正差，以兼容累计值或区间值输出。
- read/sham 的 run 顺序与每轮 slot 标签都由 seed 可复现地随机化；不与其他 profiling campaign 并行运行，以免 profiler context 竞争或 GPU 负载污染。

## 判读

- **支持普通用户跨进程可见：** read runs 的同一方向计数器特征稳定区分 active 与 idle，且 AUC 明显高于 sham；同时 sampler 以非 root UID 运行，`CapEff` 与设备权限记录没有显示它借助额外能力。报告时保留十六进制 `CapEff` 原值并解码，不把任何非零 capability mask 自动说成“无特权”。需要把效应称为 device-wide counter 对 victim 活动的可见性，不称作进程专属计数器。
- **只有 dispatch 权限：** device counting 初始化/采样被权限或 profiler lock 拒绝，但 `tcc_counter_smoke_01` 的 dispatch profile 仍成功。此时普通用户能测自己的 kernel，不足以支持直接用 counters 监听另一个进程；主攻击分支应继续 timing-only。
- **接口可用但无区分：** counters 能采样但 read AUC 与 sham 相近，说明本设置下可读计数器未形成可用监听器；不要把“API 调用成功”写成跨进程攻击成功。
- **Capability 非空：** 即使 active 可分，也只能得出“当前服务器为该进程授予的权限下可见”；不能归为默认无特权用户能力。

本批 3+3 个完整 run 是明日前的可行性 pilot。若 counters 出现稳定区分，应补充更多独立 run 并在干净登录环境下复核 CapEff/设备权限，再形成正式安全结论。

ROCprofiler-SDK 6.3.x 文档将 dispatch counting（逐 kernel、需串行化）和 device counting（设备时间窗口）分开；MI210 服务器上的 ROCm 版本为 6.3.4。该 API 需在 fpga05 上编译与实际采样确认，不能仅凭文档假定有效。[官方服务模式说明](https://rocm.docs.amd.com/projects/rocprofiler-sdk/en/docs-6.3.2/api-reference/counter_collection_services.html)

## 运行

先查看计划，再只编译新工具，尽早发现服务器 SDK/API 差异：

```bash
cd ~/zht/amdGPU/amdGPU
git pull --ff-only
python3 scripts/run_tcc_counter_visibility.py \
  --plan-only --device 0 --runs 3 --slots 32 --slot-ms 500 --period-ms 100 \
  --out results/tcc_counter_visibility_plan
python3 scripts/run_tcc_counter_visibility.py \
  --build-only --device 0 \
  --out results/tcc_counter_visibility_buildcheck
```

若 build check 成功，运行完整短 campaign：

```bash
nohup python3 -u scripts/run_tcc_counter_visibility.py \
  --device 0 --runs 3 --slots 32 --slot-ms 500 --period-ms 100 \
  --seed 20261211 --out results/tcc_counter_visibility_01 \
  > results/tcc_counter_visibility_01.console.log 2>&1 < /dev/null &
echo $! > results/tcc_counter_visibility_01.pid
```

检查运行状态和是否完成：

```bash
tail -n 30 results/tcc_counter_visibility_01.console.log
find results/tcc_counter_visibility_01 -mindepth 2 -maxdepth 2 -name complete.json -type f | wc -l
pgrep -af 'run_tcc_counter_visibility.py|tcc_device_counter_probe|tcc_counter_victim'
test -f results/tcc_counter_visibility_01/complete.json && echo EXPERIMENT_COMPLETE
test -f results/tcc_counter_visibility_01.tar.gz && echo ARCHIVE_READY
```

完整条件是控制台打印 `Complete:`、`complete.json` 存在且包含 6 个 run、归档存在。运行后分析：

```bash
python3 scripts/analyze_tcc_counter_visibility.py results/tcc_counter_visibility_01
cat results/tcc_counter_visibility_01/analysis.txt
```

请把 `results/tcc_counter_visibility_01.tar.gz` 发回。如果编译失败，先发 `build.log`；如果采集失败，发控制台日志末尾和对应 run 的 `monitor.log`、`samples.csv.meta.txt`。完整归档包含 samples、victim slot/kernel dispatch 记录、CapEff、环境和命令。

## 后续结果

该 protocol 后来用于 `tcc_counter_visibility_02` 和 `tcc_counter_visibility_confirm_01`。合计 11 个 read + 11 个 sham run；11/11 read run 的 `TCC_BUSY` 正增量 AUC=1.000，且只用 pilot 02 训练的阈值在 confirmation 01 的 8 个 read run 上将 256 个 500 ms active/idle slot 全部分类正确（0/256 个观察错误，名义 2 bit/s）。所有 monitor log 都报告缺少 `SYS_PERFMON` 时计数器可能不准确。当前结论和限制见 [confirmation 分析](tcc_counter_visibility_confirm_01_analysis.md)。后续检查发现归档中 `DIMENSION_INSTANCE` 坐标都为 0；旧采集程序未保存 raw record ID，也未检查查询状态。device-wide 汇总结论不受影响，逐实例映射需先用修订版采集器验证。下一步可先用不同 UID 验证边界（若有获准的第二个 GPU 用户），再测试等工作量的两种 TCC 访问模式能否被盲分类，而非继续重复 read/idle 任务。
