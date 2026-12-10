# MI210 TCC 低位地址位扫描 01（tcc_low_address_bits_01）

## 研究问题

`tcc_address_bits_03` 已观察到 bit16–20 会稳定改变 dominant profiler ordinal，但它们不是“低位地址映射”的完整答案。本批向下扫描 bit6–12：bit6 是 128B cache line 内的负对照；bit7–12 改变 cache-line address，检查它们是否改变 dominant `TCC_READ` ordinal。

本实验只测计数器 profile 的地址依赖，不测竞争或攻击。MI200 的 128B line 假设下，bit0–6 不改变 line number；HIP 的 32-bit load 也不适合把任意低于 bit2 的地址当作独立合法探针。因此，本批把 bit6 作为同一 cache line 控制，并从 bit7 开始检查可影响 line address 的低位。

## 设计

- 8 个独立 run，每个 run 新建两块 HIP allocation。
- 探针在每块稍大的 HIP allocation 内构造 2 MiB 对齐的有效指针区间，因此候选基线地址的 bit6–12 确定为 0；归还时仍释放原始 `hipMalloc` 指针。脚本按每个实际基线地址检查所选位，而不是要求低位实验也必须满足高位扫描的对齐解释。
- 每块 allocation 选 16 个基准偏移：`0, 8192, ..., 122880` B。它们在 bit6–12 上全为 0，并跨越更高地址位以采到多种基准 ordinal。
- 对每个基准地址分别测原地址与翻转 bit6、7、8、9、10、11、12 后的地址；相邻 read/control profile 随机交错。
- 每个地址在每个 allocation 做两个 read/control 重复。每个 run 为 128 个唯一地址、512 个 read/control 配对、1,024 个 profile dispatch；8 run 合计 8,192 dispatch。
- 统计单位是完整 run。地址、allocation 和重复是 run 内嵌套测量，不作为独立 run。

## 判读

- **bit6 负对照：**基准与翻转后 dominant ordinal 应基本相同，完整 profile 也应高度相似。若不成立，说明同 line/不同 word 的访问或计数器噪声需先解释。
- **bit7–12 候选位：**报告每个位的 ordinal 改变率、dominant ordinal 转移表和 profile 相似度；要求转移结构在独立 run 和两块 allocation 中重复，不能只看合并后的样本。
- 即使某个位显著改变 dominant ordinal，也只能说它改变了 profiler 观察到的主导实例；不能直接把 ordinal 称为物理 TCC 编号，亦不能据此声称还原了完整地址 hash。

## 在 fpga05 运行

```bash
cd ~/zht/amdGPU/amdGPU
git pull --ff-only
python3 scripts/run_tcc_address_bits.py \
  --plan-only --device 0 --runs 8 --seed 20261211 \
  --residue-step 8192 --residue-count 16 \
  --bits 6,7,8,9,10,11,12 \
  --out results/tcc_low_address_bits_01
```

确认计划显示 8 run、每 allocation 128 个唯一地址、每 run 1,024 个 dispatch、总计 8,192 个 dispatch 后启动：

```bash
mkdir -p results
nohup python3 -u scripts/run_tcc_address_bits.py \
  --device 0 --runs 8 --seed 20261211 \
  --residue-step 8192 --residue-count 16 \
  --bits 6,7,8,9,10,11,12 \
  --out results/tcc_low_address_bits_01 \
  > results/tcc_low_address_bits_01.console.log 2>&1 < /dev/null &
echo $! > results/tcc_low_address_bits_01.pid
```

查看是否完成：

```bash
tail -n 30 results/tcc_low_address_bits_01.console.log
find results/tcc_low_address_bits_01/run_* -name complete.json -type f | wc -l
pgrep -af 'run_tcc_address_bits.py|rocprofv3|tcc_feasibility_probe'
test -f results/tcc_low_address_bits_01.tar.gz && echo ARCHIVE_READY
```

完成标准是日志打印 `Complete:`、run-level `complete.json` 数量为 8、归档存在。把 `results/tcc_low_address_bits_01.tar.gz` 发回；若失败，再附日志末尾和失败 attempt 的 `profile.log`。

## Run 02 failure and correction

`tcc_low_address_bits_02` used the aligned-pointer implementation, but failed before the first HIP dispatch. Its first bit-6 address had base offset 64, which the probe incorrectly rejected because it required every load offset to be 128-byte aligned. A 64-byte offset is valid for the probe's 32-bit load, which requires only 4-byte alignment. The runner also mislabeled the early parser exit as an address-isolation failure because no pointers had been printed. Both issues are fixed: the probe now checks `alignof(uint32_t)`, and the runner records profile/launch errors before pointer-isolation errors. See [run 02 failure analysis](tcc_low_address_bits_02_failure_analysis.md).

The corrected full scan completed as `tcc_low_address_bits_03`: all 8 runs and 16 allocations passed the isolation checks. The bit8 XOR-11 and bit12 XOR-4 ordinal relations were repeatable, while bit9–11 did not yield a stable single-XOR rule. See [run 03 analysis](tcc_low_address_bits_03_analysis.md). The next step is a focused bit12 confirmation using a denser residue set; do not rerun or resume run 02/03.
