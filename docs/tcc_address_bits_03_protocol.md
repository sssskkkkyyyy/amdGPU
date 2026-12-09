# MI210 TCC bit 16–20 映射矩阵（tcc_address_bits_03）

## 目的

`tcc_address_bits_02` 已在 8 个新独立 run、16 个 allocation 和完整 32 个 256 B residue 中复现 bit20 的 counter-ordinal 变化：1,024/1,024 个嵌套配对改变 dominant ordinal，955/1,024 呈 XOR4；bit13 负对照接近重复噪声。下一步用相同的全 residue 设计补齐 bit16–19 的变化关系，并在同一实验中保留 bit20 正对照、bit13 负对照。

这是单进程计数器映射测量，不是跨进程争用或信道实验。目标是判断多个高位对 ordinal profile 的影响能否被表示成可重复的经验关系；不预设完整 XOR hash，也不把 ordinal 名称直接当成物理 TCC ID。

## 设计

- 基准 residue：`0, 256, ..., 7936` B，共 32 个。
- 每个 residue 测 baseline 以及单独翻转 bit 13、16、17、18、19、20 后的地址；每个 allocation 共 **224 个唯一地址**。
- 每个地址在每个 allocation 做 2 次随机顺序 read/control 配对；每个 run 使用 2 个 allocation。
- 每个 run 896 组配对、1,792 个目标 dispatch；8 个完整 run 共 14,336 个目标 dispatch。
- bit20 是已复现的正对照，bit13 是负对照；2 MiB 指针对齐检查仍是运行门槛。
- 独立统计单位是完整 run。residue、allocation 和重复都是 run 内嵌套观测。
- 除 ordinal 是否改变与 profile L1 外，分析器会报告每个位在每个 run 的 dominant-ordinal XOR 众数及其占比，供识别是否存在跨 residue、allocation、run 稳定的关系。

## 服务器运行

```bash
git pull --ff-only
python3 scripts/run_tcc_address_bits.py \
  --plan-only --device 0 --runs 8 --seed 20261214 \
  --residue-step 256 --residue-count 32 --bits 13,16,17,18,19,20 \
  --out results/tcc_address_bits_03
```

计划应显示每 allocation 224 个候选地址、每 run 896 组配对、1,792 个 dispatch，总计 14,336 个 dispatch。启动：

```bash
mkdir -p results
nohup python3 -u scripts/run_tcc_address_bits.py \
  --device 0 --runs 8 --seed 20261214 \
  --residue-step 256 --residue-count 32 --bits 13,16,17,18,19,20 \
  --out results/tcc_address_bits_03 \
  > results/tcc_address_bits_03.console.log 2>&1 < /dev/null &
echo $! > results/tcc_address_bits_03.pid
```

查看进度和是否完成：

```bash
tail -n 30 results/tcc_address_bits_03.console.log
find results/tcc_address_bits_03/run_* -name complete.json -type f | wc -l
pgrep -af 'run_tcc_address_bits.py|rocprofv3|tcc_feasibility_probe'
test -f results/tcc_address_bits_03.tar.gz && echo ARCHIVE_READY
```

完成标志是日志出现 `Complete:`、run 完成标记为 8、并生成归档。把 `results/tcc_address_bits_03.tar.gz` 发回。失败时附控制台日志末尾以及失败 attempt 的 `failed.json` 和 `profile.log`。

## 判读

- 如果 bit16–19 各自的 ordinal 转换在 8 个 run 和两 allocation 中呈稳定众数，且 bit13 仍接近噪声，可据此建立一个经验映射模型，再做留出地址预测。
- 若 profile 改变率高但 ordinal XOR 众数不稳定，说明高位影响 profile，却还不能预测目标实例；不可据此构造“同通道/异通道”实验组。
- bit20 若未再次达到强效应，需先排查平台/计数器漂移，暂停映射拟合。
- 映射关系复现后，再做小规模、预选地址对的跨进程争用验证；timing-only 信道仍是更后的阶段。
