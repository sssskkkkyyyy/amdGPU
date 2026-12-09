# MI210 TCC bit-20 映射确认（tcc_address_bits_02）

## 目的

`tcc_address_bits_01` 在 4 个 run 中观察到：翻 bit 20 时 128/128 个嵌套配对的 dominant profiler ordinal 改变，其中 121/128 为 XOR 4；翻 bit 13 时只有 8/128 改变。下一轮预先固定 bit 20 为目标、bit 13 为负对照，并把低位 residue 从 8 个扩展到完整 32 个 256 B 偏移，使用 8 个新的独立 run 检验这一关系是否复现。

本实验仍是计数器微架构测量，不是双进程争用或信道实验。ordinal 的 XOR4 是待检验的 profiler 序列规律，不预先称作物理 TCC 编号 hash。

## 设计

- 基准 residue：`0, 256, ..., 7936` B，共 32 个，覆盖 8 KiB 范围内所有 256 B 偏移。
- 每个 residue 采集 baseline、翻 bit 13、翻 bit 20 三个地址；每个 allocation 共 96 个唯一地址。
- 每个地址重复两次 read/control 配对；每个完整 run 使用两个 allocation。
- 每 run 384 组配对、768 个目标 dispatch；8 个 run 共 6,144 个目标 dispatch。独立统计单位为 8 个完整 run；地址、allocation 和重复仍为 run 内嵌套观测。
- runner 检查两个 allocation base 是否 2 MiB 对齐；不满足则停止该 run，避免位翻转解释失效。
- 主要确认项：bit 20 是否在各 run/allocation 中造成 profile 分离；dominant ordinal 的 XOR4 比例是否在完整 32 个 residue 上复现。bit 13 作为负对照，检查随机波动是否仍接近本轮观察的重复噪声。

## 服务器运行

在 `fpga05` 仓库根目录执行：

```bash
git pull --ff-only
python3 scripts/run_tcc_address_bits.py \
  --plan-only --device 0 --runs 8 --seed 20261213 \
  --residue-step 256 --residue-count 32 --bits 13,20 \
  --out results/tcc_address_bits_02
```

计划应显示每 allocation 96 个候选地址、每 run 384 组配对、768 个 dispatch、总计 6,144 个 dispatch。确认后启动：

```bash
mkdir -p results
nohup python3 -u scripts/run_tcc_address_bits.py \
  --device 0 --runs 8 --seed 20261213 \
  --residue-step 256 --residue-count 32 --bits 13,20 \
  --out results/tcc_address_bits_02 \
  > results/tcc_address_bits_02.console.log 2>&1 < /dev/null &
echo $! > results/tcc_address_bits_02.pid
```

查看进度和是否完成：

```bash
tail -n 30 results/tcc_address_bits_02.console.log
find results/tcc_address_bits_02/run_* -name complete.json -type f | wc -l
pgrep -af 'run_tcc_address_bits.py|rocprofv3|tcc_feasibility_probe'
test -f results/tcc_address_bits_02.tar.gz && echo ARCHIVE_READY
```

完成时日志应显示 `Complete:`，run 完成标记数量应为 8。把 `results/tcc_address_bits_02.tar.gz` 发回。若基址对齐门槛或 profiler 检查失败，附控制台末尾及失败 attempt 的 `failed.json` 和 `profile.log`。中断后先确认原进程退出，再用完全相同参数加 `--resume`。

## 判读

- 若 bit 20 的 profile 分离和 XOR4 关系跨 8 个独立 run、两个 allocation 及完整 32 个 residue 稳定复现，而 bit 13 接近噪声，可把“bit20 影响 ordinal 映射”提升为可复现的经验规律。
- 若 bit 20 只改变 ordinal、XOR4 关系不复现，结论限于高位影响 profile，不保留 XOR4 映射主张。
- 若 bit 13 也出现相近强度的 profile 分离，说明本轮噪声/ordinal 提取可能导致误判，先检查测量稳定性，不进入争用阶段。
- 即便通过，也还要确认 ordinal 到硬件 TCC 实例的对应关系及 allocation/page 影响，再选择地址对做双进程因果验证。
