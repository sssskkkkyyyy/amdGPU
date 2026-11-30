# MI210 CPU–GPU 传输隔离测试

本地维护代码，通过 Git 同步到 Linux ROCm 服务器运行。当前提供 H2D/D2H 单卡基线与双进程共跑，支持不同 GPU 和同一 GPU。硬件访问和时间测量均在服务器进行。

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

需要 Linux、ROCm HIP 开发环境、Python 3.8+。Python 脚本仅用标准库。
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
