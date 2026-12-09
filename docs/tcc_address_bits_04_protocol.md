# MI210 TCC 地址映射冻结预测验证（tcc_address_bits_04）

## 目的

`tcc_address_bits_03` 从 8 个 run 得到 bit16–20 的 dominant-ordinal 条件映射。下一批不重新拟合这些映射，而是把 [03 冻结映射表](tcc_address_bits_03_ordinal_map.csv) 当作固定预测器，在全新的 GPU allocation 和 8 个新 run 上逐对预测翻位后的 dominant ordinal。这样可以区分“可泛化的地址位规律”和“仅在拟合数据中成立的映射”。

本批仍是单进程 counter-profile 验证，不是争用或侧信道测试。bit13 保持负对照；bit16–20 是冻结预测目标。统计单位为完整 run，run 内地址、allocation、重复不是独立样本。

## 运行命令

先同步仓库并确认冻结映射文件存在：

```bash
git pull --ff-only
test -s docs/tcc_address_bits_03_ordinal_map.csv && echo REFERENCE_MAP_READY
```

在服务器仓库根目录检查计划：

```bash
python3 scripts/run_tcc_address_bits.py \
  --plan-only --device 0 --runs 8 --seed 20261218 \
  --residue-step 256 --residue-count 32 --bits 13,16,17,18,19,20 \
  --reference-map docs/tcc_address_bits_03_ordinal_map.csv \
  --out results/tcc_address_bits_04
```

计划应显示 8 runs、每 allocation 224 个地址、每 run 1,792 个目标 dispatch、合计 14,336 个 dispatch，并显示冻结映射路径。随后启动：

```bash
mkdir -p results
nohup python3 -u scripts/run_tcc_address_bits.py \
  --device 0 --runs 8 --seed 20261218 \
  --residue-step 256 --residue-count 32 --bits 13,16,17,18,19,20 \
  --reference-map docs/tcc_address_bits_03_ordinal_map.csv \
  --out results/tcc_address_bits_04 \
  > results/tcc_address_bits_04.console.log 2>&1 < /dev/null &
echo $! > results/tcc_address_bits_04.pid
```

运行过程和完成状态检查：

```bash
tail -n 30 results/tcc_address_bits_04.console.log
find results/tcc_address_bits_04/run_* -name complete.json -type f | wc -l
pgrep -af 'run_tcc_address_bits.py|rocprofv3|tcc_feasibility_probe'
test -f results/tcc_address_bits_04.tar.gz && echo ARCHIVE_READY
```

完成标准是控制台出现 `Complete:`、`complete.json` 数量为 8、归档存在。归档中应包含 `address_bit_reference_validation.csv` 和 `address_bit_analysis.txt` 中的冻结预测汇总。失败时发送控制台日志末尾及失败 attempt 中的 `failed.json`、`profile.log`。

## 预注册判读

- bit16–20 每个位的冻结预测按完整 run 汇总；通过条件为每个位至少 7/8 个 run 准确率不低于 85%，且 8-run 中位准确率不低于 90%。
- 同时报 identity 基线。对 bit16–20，identity 预测中位准确率预期接近 0；若冻结模型没有明显超过 identity，就不认为映射泛化。
- bit13 负对照应继续以 identity 为主，变化率保持低；若它也出现类似高位映射效果，先检查环境或计数器漂移。
- 汇报分母时说明每个 run 的 128 个地址配对是嵌套观测，不能当作 128 个独立 run。
- 即使通过，也只支持“冻结规则能预测 dominant profiler ordinal”；第二计数分量、物理 TCC ID 关联和真实竞争效应仍需另行验证。

## 下一步门槛

若冻结映射在 8 个新 run 中复现，下一步先改变单地址探针的并发规模/访问模式，确认 dominant ordinal 映射和第二分量的行为，再设计少量、预先选定地址对的双进程竞争验证。若冻结预测失败，不要在本批上重新训练后宣称成功；应回到 allocation/页面布局依赖和计数器分量来源分析。
