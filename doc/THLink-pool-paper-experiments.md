# 静态私有池化：论文式实验方法与首轮结果

本轮实际运行 21 组 DDR 数据面实验及 3 组固定延迟介质交叉检查，全部通过。
这些结果回答本模拟器内部的设计问题，不声称重现某篇论文的绝对硬件性能。
论文与实验范式的具体来源由论文调研报告单独列出。

## 实验问题与控制变量

| 研究问题 | 自变量 | 保持不变 | 指标与必要证据 |
| --- | --- | --- | --- |
| 多一跳网络的代价 | local / near / far | 同 CPU、缓存、程序、数据集、DDR | dependent pointer ns/access；远端 ROI 请求数 |
| 流式工作负载如何变化 | local / near / far | 三数组总 768KiB、scalar、3 轮 | Copy/Scale/Add/Triad 有效 MB/s，保留各轮时间 |
| 双主机池化是否有竞争 | 1 / 2 个活跃主机 | 独立 LD/backing、同一远端设备、同 kernel | 逐主机性能与模拟 ROI 重叠；不把两者各自最短 kernel 时间直接求和 |
| 是否被缓存命中掩盖 | 16KiB / 256KiB pointer ring | 同 seed/stride、4096 次依赖访问 | ns/access 与 ROI THLink accepted=0/4096 对照 |
| 网络参数敏感性 | 链路传播、交换处理、FLIT 序列化、credit depth 分别变化 | 每组只改变一个参数 | ns/access；保存每组完整输入 topology |
| 模型是否可重复 | 同 seed、同参数重复 3 次 | 相同二进制、拓扑与程序 | 模拟结果一致性；不是硬件独立样本置信区间 |
| 延迟预算是否逐跳记账 | SimpleMemory 下 link / route 各改变一次 | 固定介质 30ns、其余完全相同 | 与 6×link Δ、4×route Δ 比较，并机器验证只改一个字段 |

## 实现与测量口径

- 1GHz TimingSimpleCPU，每主机一核；Classic L1D 16KiB、L2 64KiB、64B 缓存行，预取关闭。
- 每个 Host、Switch、Device 都是独立 gem5 进程；单主机 5 进程，双主机 6 进程。
- 使用最终设备 DSP PID 的四表路由。由已验证共享拓扑生成私有版本：移除 coherent/share_group，恢复各 LD 独立 backing；没有 VCS/vPPB 对象或运行时 FM。
- 基线参数：link propagation=10ns、switch processing=10ns、serialization=2ns/256B 语义 FLIT、sync interval=10ns、queue depth=8。
- 主结果使用原生 SimTHLink Type-3 + DDR；隔离预算检查保留原控制器，仅介质改 SimpleMemory 固定 30ns。
- Pointer ring 是 lmbench-inspired dependent load；256KiB、64B 间距、4096 次计时访问、8192 次预热、seed=1。双主机 seed 分别为 1、2。
- STREAM-derived scalar variant：三数组总 768KiB、每数组 256KiB、3 次迭代，报告后两轮最短 kernel 时间的有效带宽，单位十进制 MB/s。它不符合官方 STREAM 元素数量要求，不能冠以官方 STREAM 分数。
- 应用计时为 gem5 虚拟 `CLOCK_MONOTONIC`，独立保留 workbegin/end 的模拟 tick 与指令计数。1ns=1000ticks。墙钟只记录模拟开销。
- 所有运行必须程序校验、响应/credit 排空和原生后端 drain 全通过，才进入表格。原始 summary 记录二进制/source SHA256 与配置。全程序流量包括初始化和预热，不用其除以 ROI 时间计算“带宽”。

## 首轮 DDR 结果

| 位置 | Pointer ns/access | Copy MB/s | Scale MB/s | Add MB/s | Triad MB/s |
| --- | --- | --- | --- | --- | --- |
| local | 111.681 | 370.293 | 296.407 | 369.552 | 327.135 |
| near | 352.981 | 156.434 | 142.728 | 155.841 | 148.240 |
| far | 388.364 | 142.741 | 131.532 | 140.524 | 135.881 |

这组配置中 near/far 的依赖读时延分别为 local 的 3.161×/3.477×；far 比 near 多
35.383ns。该差值是完整路径与后端状态的结果，不能直接当作一条裸物理链路延迟。

缓存控制中，16KiB local 和 far 都为 14.784ns/access，计时 ROI 的 THLink accepted 均为
0；256KiB near/far 都实际产生 4096 次远端读取。因此远端内存工作负载若未配合计数，
极易把缓存命中错报成 THLink 时延。

双主机 far pointer 分别为 388.643/388.644ns/access，相比单主机平均高 0.072%；
Triad 逐主机均值为 135.521MB/s，较单主机低 0.264%。两主机 ROI 确有模拟时间重叠。
这组单核 TimingCPU 工作负载没有显示强烈性能竞争，不能推出链路或设备不拥塞，也不能
声称测得其峰值带宽。未来饱和实验需要增加内存级并行度、核心/请求者数量或明确的负载发生器。

| 单参数敏感性（far pointer，DDR） | 参数值 | ns/access |
| --- | --- | --- |
| 传播延迟 / link | 10 / 20 / 40ns | 388.364 / 455.485 / 564.557 |
| 交换处理 / switch | 5 / 10 / 20 / 40ns | 385.886 / 388.364 / 431.332 / 516.818 |
| FLIT 序列化 | 2 / 8 / 32ns | 388.364 / 431.328 / 564.862 |
| credit depth | 1 / 2 / 8 | 388.550 / 388.550 / 388.364 |

DDR 调度和访问相位参与总延迟，曲线不要求每点严格线性；不能把不同点差值全部归到被改动模块的服务延迟。
同一 seed 的 far 基线三次结果完全相同（388.364013672ns/access），证明本设置的重复性，
不是对真实硬件方差或置信区间的估计。

## 固定介质预算交叉检查

far 路径每方向经过 3 条物理链路和 2 个交换机，单个依赖读没有跨请求流水重叠。
固定介质时，逐 JSON 检查只修改一个字段，其余输入（含 sync10ns、serialization2ns）完全一致：

| SimpleMemory 用例 | 实测 ns/access | 相比基线增量 | 预算预测 |
| --- | --- | --- | --- |
| 基线 link10ns / route10ns | 348.103515625 | — | — |
| 仅 link10→20ns | 408.103515625 | 60ns | 6×10ns=60ns |
| 仅 route10→20ns | 388.103515625 | 40ns | 4×10ns=40ns |

这两个增量与逐跳预算精确一致。本检查用于隔离验证本设置的传播与路由记账；
不是实际 THLink 硬件的校准。机器判定见 `pool-isolated/latency-crosscheck.json`。

## 复现与原始证据

```bash
# 主矩阵（21 组，单组串行；本次墙钟总 122.81s）
python3 scripts/run_THLink_pool_experiments.py \
  --output output/experiments/THLink-paper-20261210/pool-reproduce

# 固定介质交叉检查（3 组；本次墙钟总 10.86s）
python3 scripts/run_THLink_pool_experiments.py \
  --output output/experiments/THLink-paper-20261210/pool-isolated-reproduce \
  --native-media simple \
  --cases chase-far,chase-far-link-20ns,chase-far-route-20ns
```

输出目录默认拒绝覆盖已有失败 case；`--resume` 仅复用已完整验证的 summary。
复用时仍应人工核对 provenance 是否属于预期的二进制版本，不能跨版本混合比较。

原始主矩阵：[summary.json](../output/experiments/THLink-paper-20261210/pool/summary.json)、
[measurements.csv](../output/experiments/THLink-paper-20261210/pool/measurements.csv)。
固定介质：[summary.json](../output/experiments/THLink-paper-20261210/pool-isolated/summary.json)、
[latency-crosscheck.json](../output/experiments/THLink-paper-20261210/pool-isolated/latency-crosscheck.json)。
每 case 子目录还包含拓扑快照、实际命令、逐进程结果、日志、stats 和程序校验。

当前模型每消息占一个 256B 语义 FLIT，未实现完整多消息 slot packing 或 PHY 编码，
所有数值适用于该明确策略下的相对比较。池化实验是 SE CPU/cache 实验，不能冒称
Linux 驱动全链路实验；后者由双 Linux 共享实验单独提供。
