# MI210 TCC 单地址高位翻转扫描（tcc_address_bits_01）

## 目的

`tcc_single_line_01` 显示单地址 profile 会随 256 B 偏移变化，但同一相对偏移的 dominant profiler ordinal 跨 allocation/run 不稳定。此实验保持单地址访问方式和 read/control kernel 不变，只改变 GPU allocation 内地址的 bit 13–20，检查哪些高位会改变逐实例 `TCC_READ` profile。

这是微架构测量，不是争用或信道实验。结论只涉及当前 MI210、运行时分配和 profiler ordinal 下的**相对 profile 变化**，不预先把 ordinal 当作物理 TCC ID，也不把结果称为完整 hash。

## 设计

- 每个 34 MiB GPU allocation 选 8 个基准 residue：`0, 1024, ..., 7168` B。
- 对每个 residue，测基准地址和单独翻转 bit 13、14、...、20 后的地址；每个 allocation 共 8×9 = **72 个唯一地址**。
- 每个地址在每个 allocation 内做 2 次随机顺序的 read/control 配对；一个 run 使用 2 个 allocation。
- bit 13–20 的隔离要求 allocation base 的低 21 位为 0。runner 会检查每轮实际打印的两个 GPU 指针是否 2 MiB 对齐；不满足时会将该轮标为失败，避免把“加一个 offset”误称为单独翻转一个虚拟地址位。
- 每个 run 共 288 对、576 个目标 dispatch；默认 4 个完整 run，总计 2,304 个 dispatch。每次 read dispatch 仍让 65,536 个 lane 访问同一地址。
- 分析以每个完整 run 为独立统计单位。allocation、residue、重复测量均是 run 内嵌套观测；不把 128 个成对地址观察冒充为 128 个独立样本。
- 对每个 bit，在同一 run、同一 allocation、同一 residue 和同一 repeat 下成对比较 baseline 与 flipped 的正差值归一化 profile，报告 dominant ordinal 是否变化、profile L1 和 cosine。输出每 run 结果，跨 run 只做描述性汇总。

## 服务器运行

在 `fpga05` 仓库根目录执行：

```bash
git pull --ff-only
python3 scripts/run_tcc_address_bits.py \
  --plan-only --device 0 --runs 4 \
  --out results/tcc_address_bits_01
```

计划应显示每轮 72 个候选地址、288 组 read/control 配对、576 个 dispatch；4 轮共 2,304 个 dispatch。启动：

```bash
mkdir -p results
nohup python3 -u scripts/run_tcc_address_bits.py \
  --device 0 --runs 4 \
  --out results/tcc_address_bits_01 \
  > results/tcc_address_bits_01.console.log 2>&1 < /dev/null &
echo $! > results/tcc_address_bits_01.pid
```

查看进度和是否完成：

```bash
tail -n 30 results/tcc_address_bits_01.console.log
find results/tcc_address_bits_01/run_* -name complete.json -type f | wc -l
pgrep -af 'run_tcc_address_bits.py|rocprofv3|tcc_feasibility_probe'
test -f results/tcc_address_bits_01.tar.gz && echo ARCHIVE_READY
```

完成时控制台末尾会出现 `Complete:` 和归档路径，`complete.json` 数量应为 4。把 `results/tcc_address_bits_01.tar.gz` 发回；失败时另附控制台日志末尾及失败 attempt 下的 `profile.log` 和 `failed.json`。若中断，先确认原进程已经退出，再在同一目录、同参数后加 `--resume`。

## 判读

- 如果某个 bit 在 4 个独立 run、两个 allocation 中都使 paired profile 稳定变化，这是该地址位影响当前逐实例观测 profile 的正面证据，值得做预注册的独立复现。
- 若 dominant ordinal 变化，但 profile 其他特征、分配间规律不一致，只能称为局部 ordinal 变化，不能由此恢复 XOR/hash 公式。
- 若没有稳定效果，不能据此否定存在地址 hash；GPU 物理页放置、计数器实例序列和重复访问的缓存行为仍可能遮蔽规律。应先评估是否把研究范围限定在 allocation 内映射，再决定是否停止 TCC 路线。
- 只有高位关系在独立复现中稳定后，才从已测映射中预先选择预计 ordinal 重叠/分离的地址对，进入双进程争用验证。
