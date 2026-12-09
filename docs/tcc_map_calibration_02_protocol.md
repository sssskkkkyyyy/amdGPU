# TCC map calibration 02

本轮实验已完成；结果与解读见 [calibration 02 分析](tcc_map_calibration_02_analysis.md)。本文件保留实验协议和复现命令。

## 目的

Calibration 01 已确认计数器采集可用，但不同 kernel 对象的 read/control 差值含有固定残差，部分逐实例差值为负，不能作为每个 TCC 的纯输入读取计数。因此 calibration 02 先修复基线：两个条件复用同一个 HIP kernel 对象，只由运行时参数决定是否加载输入。

这仍是单进程映射校准，不测争用，也不证明隐蔽信道。

## 实验设计

- 目标 kernel：`tcc_cal_probe`。read 与 control 使用同一代码对象、网格、active-thread 数、地址计算、归约及输出写入；control 仍计算相同地址索引，但跳过输入 load。
- 计数器：`TCC_READ`、`TCC_REQ`、`TCC_BUSY`。运行开始时会自动预检：同一 kernel 两次 dispatch 均须对每个计数器返回 32 个 `DIMENSION_INSTANCE` 值。
- 每个模式覆盖固定的 8 MiB 地址跨度；stride 为 128 B–8 KiB，基址偏移为 0、128 B–64 KiB 的 2 次幂。
- 每种 stride/offset 组合使用一个互不重叠的 10 MiB GPU 虚拟地址 region slot；slot 在每个 run 内随机分配。每个 run 77 组 × read/control 两次，共 154 个目标 dispatch；默认执行 8 个独立 run。
- GPU 输入分配约 770 MiB。程序运行前检查空闲显存；余量不足会停止并记录日志。
- 独立统计单位是完整 run。主要观察 read/control 总量差值残差、逐实例差值是否仍出现负数，以及 offset-effect 向量在独立 run 间是否方向稳定。Counter 差值只作为校准信号，不能直接视为精确的逐 TCC 输入请求数。

## 服务器运行

在服务器仓库根目录执行：

```bash
git pull --ff-only
python3 scripts/run_tcc_map_calibration.py \
  --plan-only --device 0 --runs 8 \
  --out results/tcc_map_calibration_02

mkdir -p results
set -o pipefail
python3 scripts/run_tcc_map_calibration.py \
  --device 0 --runs 8 \
  --out results/tcc_map_calibration_02 \
  2>&1 | tee results/tcc_map_calibration_02.console.log
```

进度和完成状态：

```bash
tail -n 30 results/tcc_map_calibration_02.console.log
find results/tcc_map_calibration_02/run_* -name complete.json -type f | wc -l
tar -tzf results/tcc_map_calibration_02.tar.gz >/dev/null && echo ARCHIVE_OK
```

完成时日志应以 `Complete:` 收尾，完成标记数量应为 8。将 `results/tcc_map_calibration_02.tar.gz` 和 `results/tcc_map_calibration_02.console.log` 发回分析。若任务失败，先查看 console log 尾部及对应 `attempt_*/profile.log`；修复原因后，使用原输出目录加 `--resume`。不要覆盖已经包含成功 run 的结果目录。

## 判读边界

- 同一 kernel 对象消除了两个独立 kernel 代码对象之间的差异，但 read/control 的执行路径仍因运行时分支而不同；所以差值仍需通过负值比例、总量残差和重复性评估，不能先验当成完全可加。
- GPU 虚拟地址偏移不等于物理地址位。即使某些 offset 的逐实例向量可重复，也只能作为后续映射假设，不能直接命名物理 TCC 实例或宣称已逆向出地址 hash。
- profiler JSON 中实例值的序列位置没有物理 TCC ID 证明。分析文件中的 `dimension_instance_ordinal` 仅表示序列 ordinal。
- 只有在独立 run 上复现稳定的 offset 选择性后，才值得设计小规模映射确认实验；没有映射证据时不进入定向争用或信道实验。
