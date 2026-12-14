# 静态 PBR CPU/缓存基准实测结果

生成时间：`2026-11-29T16:58:23.205304+00:00`。源目录：`output/benchmarks`。
共扫描 27 份 summary；18 组 verified 运行、20 条通过程序校验的逐主机结果，排除 9 组。其中正式对照 16 组，回归/smoke 2 组。

只有 `verified is True` 的完整运行进入性能表；程序记录还必须 `validation is True`。失败运行即使输出了部分 ROI 或完整 kernel 数值也不补采、不当成成功结果。机器可读结果、原始参数/映射/硬件与 provenance 见 [JSON 报告](simbricks-THLink-benchmark-results.json)；实验方法见 [方法与论文对照](simbricks-THLink-benchmarks.md)。

本轮通过的是 gem5 SE + 单核 1GHz TimingSimpleCPU；不是完整 Linux NUMA 测试。L1D=16KiB、L2=64KiB、cacheline=64B、预取器关闭。主结果使用原生 DDR5_4400 后端，SimpleMemory 30ns 作为参数对照。更细的实际值以各源 summary 的 hardware 为准。

## DDR 主结果

指针环：256KiB、4096 次相关访问、64B 节点间距、random seed=1，先预热 8192 次；STREAM-derived：三数组总计 768KiB，每数组 256KiB、32768 个 double，3 次迭代，带宽按后两次中的最短 kernel 时间计算。每数组是 L2 的 4 倍，但元素数少于官方 STREAM 的一百万元素要求，因此均为 variant 分数。

| 位置 | 指针环 ns/access | Copy MB/s | Scale MB/s | Add MB/s | Triad MB/s | 源记录 chase / stream |
| --- | --- | --- | --- | --- | --- | --- |
| local | 111.595 | 370.305 | 296.409 | 365.002 | 327.097 | [chase-local-ddr-256k](../output/benchmarks/chase-local-ddr-256k/summary.json) / [stream-local-ddr-768k](../output/benchmarks/stream-local-ddr-768k/summary.json) |
| near | 352.756 | 156.449 | 142.733 | 155.811 | 148.233 | [chase-near-ddr-256k](../output/benchmarks/chase-near-ddr-256k/summary.json) / [stream-near-ddr-768k](../output/benchmarks/stream-near-ddr-768k/summary.json) |
| far | 388.639 | 142.727 | 131.532 | 140.536 | 135.880 | [chase-far-ddr-256k](../output/benchmarks/chase-far-ddr-256k/summary.json) / [stream-far-ddr-768k](../output/benchmarks/stream-far-ddr-768k/summary.json) |

在这组参数下，near/far 指针环分别是 local 的 3.161×/3.483×；far 比 near 多 35.883ns/access（10.17%）。该差值包含本拓扑额外交换/ISL 路径与设备时序，不等同于一条裸链路的物理时延。
Triad 的 near/far 有效带宽分别是 local 的 45.32%/41.54%。这反映当前 CPU、缓存、桥接与消息打包策略的组合；尚未证明 THLink 链路或 DDR 峰值饱和。

## SimpleMemory 参数对照与访问模式

以下保持源记录的 CPU/介质、工作集和模式标识；双主机逐一列出，不把两个独立最短 kernel 带宽直接相加。

| 运行 | 主机 | CPU | 位置 | 环模式 | 工作集 B | 访问数 | ns/access |
| --- | --- | --- | --- | --- | --- | --- | --- |
| [chase-far-256k](../output/benchmarks/chase-far-256k/summary.json) | hostA | timing | far | random | 262,144 | 4,096 | 348.104 |
| [chase-far-dual-256k](../output/benchmarks/chase-far-dual-256k/summary.json) | hostA | timing | far | random | 262,144 | 4,096 | 348.104 |
| [chase-far-dual-256k](../output/benchmarks/chase-far-dual-256k/summary.json) | hostB | timing | far | random | 262,144 | 4,096 | 348.104 |
| [chase-far-stride-256k](../output/benchmarks/chase-far-stride-256k/summary.json) | hostA | timing | far | stride | 262,144 | 4,096 | 348.104 |
| [chase-local-256k](../output/benchmarks/chase-local-256k/summary.json) | hostA | timing | local | random | 262,144 | 4,096 | 82.104 |
| [chase-near-256k](../output/benchmarks/chase-near-256k/summary.json) | hostA | timing | near | random | 262,144 | 4,096 | 304.104 |
| [chase-near-stride-256k](../output/benchmarks/chase-near-stride-256k/summary.json) | hostA | timing | near | stride | 262,144 | 4,096 | 304.104 |

| 运行 | 主机 | 位置 | Copy MB/s | Scale MB/s | Add MB/s | Triad MB/s |
| --- | --- | --- | --- | --- | --- | --- |
| [stream-far-768k-long](../output/benchmarks/stream-far-768k-long/summary.json) | hostA | far | 157.615 | 140.948 | 156.591 | 148.824 |
| [stream-far-dual-768k](../output/benchmarks/stream-far-dual-768k/summary.json) | hostA | far | 157.615 | 140.948 | 156.591 | 148.824 |
| [stream-far-dual-768k](../output/benchmarks/stream-far-dual-768k/summary.json) | hostB | far | 157.615 | 140.948 | 156.591 | 148.824 |
| [stream-local-768k](../output/benchmarks/stream-local-768k/summary.json) | hostA | local | 456.970 | 340.304 | 448.470 | 390.151 |
| [stream-near-768k-long](../output/benchmarks/stream-near-768k-long/summary.json) | hostA | near | 176.770 | 156.072 | 175.483 | 165.786 |

## ROI 时间、指令和 THLink 访问证据

程序 elapsed 来自程序内部 `CLOCK_MONOTONIC`；ROI 由 gem5 workbegin/workend ticks 独立记录。本报告转换采用 `1e+12` ticks/s（1ns=1000 ticks）。gap=ROI−程序，保留其符号。STREAM 的包围 ROI 包含全部三次迭代，kernel 分数只取后两次，口径不同。

accepted/completed 在 ROI 两端可能受在途事务影响而相差少量，不能据此直接判为丢请求。local 的 THLink 计数应为 0；远端 ROI 的 accepted/read/write 是请求确实离开主机桥的证据。

| 运行 | 主机 | 程序 ns | ROI ns | gap ns | ROI 指令 | accepted | completed | read | write |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| [chase-far-256k](../output/benchmarks/chase-far-256k/summary.json) | hostA | 1,425,832 | 1,426,322 | 490 | 16,475 | 4,096 | 4,096 | 4,096 | 0 |
| [chase-far-ddr-256k](../output/benchmarks/chase-far-ddr-256k/summary.json) | hostA | 1,591,864 | 1,592,354 | 490 | 16,475 | 4,096 | 4,096 | 4,096 | 0 |
| [chase-far-dual-256k](../output/benchmarks/chase-far-dual-256k/summary.json) | hostA | 1,425,832 | 1,426,322 | 490 | 16,475 | 4,096 | 4,096 | 4,096 | 0 |
| [chase-far-dual-256k](../output/benchmarks/chase-far-dual-256k/summary.json) | hostB | 1,425,832 | 1,426,322 | 490 | 16,475 | 4,096 | 4,096 | 4,096 | 0 |
| [chase-far-stride-256k](../output/benchmarks/chase-far-stride-256k/summary.json) | hostA | 1,425,832 | 1,426,322 | 490 | 16,475 | 4,096 | 4,096 | 4,096 | 0 |
| [chase-local-256k](../output/benchmarks/chase-local-256k/summary.json) | hostA | 336,296 | 336,786 | 490 | 16,475 | 0 | 0 | 0 | 0 |
| [chase-local-ddr-256k](../output/benchmarks/chase-local-ddr-256k/summary.json) | hostA | 457,093 | 457,583 | 490 | 16,475 | 0 | 0 | 0 | 0 |
| [chase-near-256k](../output/benchmarks/chase-near-256k/summary.json) | hostA | 1,245,608 | 1,246,098 | 490 | 16,475 | 4,096 | 4,096 | 4,096 | 0 |
| [chase-near-ddr-256k](../output/benchmarks/chase-near-ddr-256k/summary.json) | hostA | 1,444,889 | 1,445,379 | 490 | 16,475 | 4,096 | 4,096 | 4,096 | 0 |
| [chase-near-stride-256k](../output/benchmarks/chase-near-stride-256k/summary.json) | hostA | 1,245,608 | 1,246,098 | 490 | 16,475 | 4,096 | 4,096 | 4,096 | 0 |
| [stream-far-768k-long](../output/benchmarks/stream-far-768k-long/summary.json) | hostA | 52,061,830 | 52,062,250 | 420 | 3,540,164 | 172,524 | 172,526 | 122,880 | 49,644 |
| [stream-far-ddr-768k](../output/benchmarks/stream-far-ddr-768k/summary.json) | hostA | 57,135,787 | 57,136,207 | 420 | 3,540,164 | 172,524 | 172,526 | 122,880 | 49,644 |
| [stream-far-dual-768k](../output/benchmarks/stream-far-dual-768k/summary.json) | hostA | 52,061,830 | 52,062,250 | 420 | 3,540,164 | 172,524 | 172,526 | 122,880 | 49,644 |
| [stream-far-dual-768k](../output/benchmarks/stream-far-dual-768k/summary.json) | hostB | 52,061,830 | 52,062,250 | 420 | 3,540,164 | 172,524 | 172,526 | 122,880 | 49,644 |
| [stream-local-768k](../output/benchmarks/stream-local-768k/summary.json) | hostA | 19,375,750 | 19,376,170 | 420 | 3,540,164 | 0 | 0 | 0 | 0 |
| [stream-local-ddr-768k](../output/benchmarks/stream-local-ddr-768k/summary.json) | hostA | 23,215,968 | 23,216,388 | 420 | 3,540,164 | 0 | 0 | 0 | 0 |
| [stream-near-768k-long](../output/benchmarks/stream-near-768k-long/summary.json) | hostA | 46,655,110 | 46,655,530 | 420 | 3,540,164 | 172,524 | 172,526 | 122,880 | 49,644 |
| [stream-near-ddr-768k](../output/benchmarks/stream-near-ddr-768k/summary.json) | hostA | 52,137,731 | 52,138,151 | 420 | 3,540,164 | 172,524 | 172,526 | 122,880 | 49,644 |

## 全程序流量（独立于 ROI）

以下是初始化、预热、计时、校验与收尾在内的最终 Host fabric 计数，不能代入 ROI 时间计算 kernel 带宽。flits_sent 是主机发送的模型消息/Flit 计数，不是整个网络所有方向的线速流量。

| 运行 | 主机 | accepted | completed | read | write | flits_sent | errors |
| --- | --- | --- | --- | --- | --- | --- | --- |
| [chase-far-256k](../output/benchmarks/chase-far-256k/summary.json) | hostA | 20,480 | 20,480 | 16,384 | 4,096 | 20,480 | 0 |
| [chase-far-ddr-256k](../output/benchmarks/chase-far-ddr-256k/summary.json) | hostA | 20,480 | 20,480 | 16,384 | 4,096 | 20,480 | 0 |
| [chase-far-dual-256k](../output/benchmarks/chase-far-dual-256k/summary.json) | hostA | 20,480 | 20,480 | 16,384 | 4,096 | 20,480 | 0 |
| [chase-far-dual-256k](../output/benchmarks/chase-far-dual-256k/summary.json) | hostB | 20,480 | 20,480 | 16,384 | 4,096 | 20,480 | 0 |
| [chase-far-stride-256k](../output/benchmarks/chase-far-stride-256k/summary.json) | hostA | 20,480 | 20,480 | 16,384 | 4,096 | 20,480 | 0 |
| [chase-local-256k](../output/benchmarks/chase-local-256k/summary.json) | hostA | 0 | 0 | 0 | 0 | 0 | 0 |
| [chase-local-ddr-256k](../output/benchmarks/chase-local-ddr-256k/summary.json) | hostA | 0 | 0 | 0 | 0 | 0 | 0 |
| [chase-near-256k](../output/benchmarks/chase-near-256k/summary.json) | hostA | 20,480 | 20,480 | 16,384 | 4,096 | 20,480 | 0 |
| [chase-near-ddr-256k](../output/benchmarks/chase-near-ddr-256k/summary.json) | hostA | 20,480 | 20,480 | 16,384 | 4,096 | 20,480 | 0 |
| [chase-near-stride-256k](../output/benchmarks/chase-near-stride-256k/summary.json) | hostA | 20,480 | 20,480 | 16,384 | 4,096 | 20,480 | 0 |
| [stream-far-768k-long](../output/benchmarks/stream-far-768k-long/summary.json) | hostA | 208,896 | 208,896 | 147,456 | 61,440 | 208,896 | 0 |
| [stream-far-ddr-768k](../output/benchmarks/stream-far-ddr-768k/summary.json) | hostA | 208,896 | 208,896 | 147,456 | 61,440 | 208,896 | 0 |
| [stream-far-dual-768k](../output/benchmarks/stream-far-dual-768k/summary.json) | hostA | 208,896 | 208,896 | 147,456 | 61,440 | 208,896 | 0 |
| [stream-far-dual-768k](../output/benchmarks/stream-far-dual-768k/summary.json) | hostB | 208,896 | 208,896 | 147,456 | 61,440 | 208,896 | 0 |
| [stream-local-768k](../output/benchmarks/stream-local-768k/summary.json) | hostA | 0 | 0 | 0 | 0 | 0 | 0 |
| [stream-local-ddr-768k](../output/benchmarks/stream-local-ddr-768k/summary.json) | hostA | 0 | 0 | 0 | 0 | 0 | 0 |
| [stream-near-768k-long](../output/benchmarks/stream-near-768k-long/summary.json) | hostA | 208,896 | 208,896 | 147,456 | 61,440 | 208,896 | 0 |
| [stream-near-ddr-768k](../output/benchmarks/stream-near-ddr-768k/summary.json) | hostA | 208,896 | 208,896 | 147,456 | 61,440 | 208,896 | 0 |

## 双主机并发证据

重叠时间由两主机模拟 ROI 区间求交，不使用宿主墙钟启动时间。它证明整个 ROI 存在并发，不证明两个主机的每个 kernel 时间窗严格对齐。两个主机拥有不同 LD 的池化切片，不能称为共享同一 backing。

| 运行 | 主机数 | 进程数 | 运行器重叠 ns | 独立计算重叠 ns | 已验证重叠 | 活跃设备/LD |
| --- | --- | --- | --- | --- | --- | --- |
| [chase-far-dual-256k](../output/benchmarks/chase-far-dual-256k/summary.json) | 2 | 6 | 1,426,079 | 1,426,079 | — | [['mem2', 0], ['mem2', 1]] |
| [stream-far-dual-768k](../output/benchmarks/stream-far-dual-768k/summary.json) | 2 | 6 | 52,062,245 | 52,062,245 | true | [['mem2', 0], ['mem2', 1]] |

当前双主机 SimpleMemory far 运行中，两主机均完成校验，单主机 kernel 带宽与单独运行近似一致。这只说明当前 TimingCPU 负载下未观察到明显吞吐下降；不能据此推断共享 ISL/设备没有竞争，或宣称已测得系统饱和上限。

## 回归与 smoke

这些 verified 短运行用于路径/收尾验证，单列保留，不混入 DDR 主对照。

| 运行 | 主机 | 程序 | 位置 | 工作集 B | 访问数 | ns/access | ROI ns |
| --- | --- | --- | --- | --- | --- | --- | --- |
| [debug-timing-bounded-drain-near-256k-pass](../output/benchmarks/debug-timing-bounded-drain-near-256k-pass/summary.json) | hostA | chase | near | 262,144 | 128 | 305.719 | 39,622 |
| [pilot-local](../output/benchmarks/pilot-local/summary.json) | hostA | chase | local | 16,384 | 256 | 22.547 | 6,262 |

## 未通过与预算耗尽

这些运行不提供性能成绩。`budget_exhausted` 只依据日志明确报出的预算/超时，或 endpoint tick 达到 max_ticks；通用的提前退出错误本身不足以证明预算耗尽。O3 原生 SE 在程序退出后出现 Fetch/IEW 排空问题，当前运行入口将其视为不支持；本报告不宣称 O3 基准已经通过。

| 运行 | CPU | 介质 | 状态 | max_ticks | 错误 | 预算证据（最多两条） |
| --- | --- | --- | --- | --- | --- | --- |
| [debug-o3-drain-structure-local-16k](../output/benchmarks/debug-o3-drain-structure-local-16k/summary.json) | o3 | simple | failed_or_incomplete | 3,000,000,000 | RuntimeError: models exited before common stop: ['hostA'] |  |
| [debug-o3-exit-settle-local-16k](../output/benchmarks/debug-o3-exit-settle-local-16k/summary.json) | o3 | simple | failed_or_incomplete | 3,000,000,000 | RuntimeError: models exited before common stop: ['hostA'] |  |
| [debug-timing-bounded-drain-near-256k](../output/benchmarks/debug-timing-bounded-drain-near-256k/summary.json) | timing | simple | budget_exhausted | 5,000,000,000 | RuntimeError: models exited before common stop: ['switch2', 'switch1'] | hostA: tick 5000000000 >= max_ticks 5000000000; mem1: tick 5000000000 >= max_ticks 5000000000 |
| [stream-far-768k](../output/benchmarks/stream-far-768k/summary.json) | timing | simple | budget_exhausted | 60,000,000,000 | RuntimeError: models exited before common stop: ['switch2', 'switch1'] | hostA: tick 60000000000 >= max_ticks 60000000000; mem1: tick 60000000000 >= max_ticks 60000000000 |
| [stream-far-dual-o3-768k](../output/benchmarks/stream-far-dual-o3-768k/summary.json) | o3 | simple | budget_exhausted | 300,000,000,000 | RuntimeError: models exited before common stop: ['switch1'] | mem1: tick 300000000000 >= max_ticks 300000000000; mem2: tick 300000000000 >= max_ticks 300000000000 |
| [stream-far-o3-768k](../output/benchmarks/stream-far-o3-768k/summary.json) | o3 | simple | budget_exhausted | 300,000,000,000 | RuntimeError: models exited before common stop: ['switch2', 'switch1'] | mem1: tick 300000000000 >= max_ticks 300000000000; mem2: tick 300000000000 >= max_ticks 300000000000 |
| [stream-local-o3-768k](../output/benchmarks/stream-local-o3-768k/summary.json) | o3 | simple | budget_exhausted | 300,000,000,000 | RuntimeError: models exited before common stop: ['switch2', 'switch1'] | mem1: tick 300000000000 >= max_ticks 300000000000; mem2: tick 300000000000 >= max_ticks 300000000000 |
| [stream-near-768k](../output/benchmarks/stream-near-768k/summary.json) | timing | simple | budget_exhausted | 60,000,000,000 | RuntimeError: models exited before common stop: ['switch2', 'switch1'] | hostA: tick 60000000000 >= max_ticks 60000000000; mem1: tick 60000000000 >= max_ticks 60000000000 |
| [stream-near-o3-768k](../output/benchmarks/stream-near-o3-768k/summary.json) | o3 | simple | budget_exhausted | 300,000,000,000 | RuntimeError: models exited before common stop: ['switch2', 'switch1'] | mem1: tick 300000000000 >= max_ticks 300000000000; mem2: tick 300000000000 >= max_ticks 300000000000 |

## 来源与可复现边界

每个源链接都指向运行器原始 summary；JSON 报告保留其路径、SHA256、参数、硬件、VA/HPA 映射和原有 provenance。缺失的 provenance 标为缺失，未用当前 checkout 伪造旧运行版本。Git revision 之外还需检查原始 git_status/source_sha256；未提交的基准实现不能只由基线 revision 标识。宿主 wall_seconds 仅用于模拟开销。

| 运行 | 用途 | CPU | 介质 | 宿主秒 | Git revision | 原始 provenance | summary SHA256 前12位 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| [chase-far-256k](../output/benchmarks/chase-far-256k/summary.json) | measurement | timing | simple | 2.898 | 缺失 | 缺失 | f25a20399a45 |
| [chase-far-ddr-256k](../output/benchmarks/chase-far-ddr-256k/summary.json) | measurement | timing | ddr | 3.450 | 003ceb2fd56d | 有 | 433fd14cb03d |
| [chase-far-dual-256k](../output/benchmarks/chase-far-dual-256k/summary.json) | measurement | timing | simple | 2.897 | 缺失 | 缺失 | dce86de8d92b |
| [chase-far-stride-256k](../output/benchmarks/chase-far-stride-256k/summary.json) | measurement | timing | simple | 2.178 | 缺失 | 缺失 | 6a9445727925 |
| [chase-local-256k](../output/benchmarks/chase-local-256k/summary.json) | measurement | timing | simple | 1.767 | 缺失 | 缺失 | 75f5116f8059 |
| [chase-local-ddr-256k](../output/benchmarks/chase-local-ddr-256k/summary.json) | measurement | timing | ddr | 2.716 | 003ceb2fd56d | 有 | 5a1f31e2418a |
| [chase-near-256k](../output/benchmarks/chase-near-256k/summary.json) | measurement | timing | simple | 2.703 | 缺失 | 缺失 | 58208224a3c9 |
| [chase-near-ddr-256k](../output/benchmarks/chase-near-ddr-256k/summary.json) | measurement | timing | ddr | 3.339 | 003ceb2fd56d | 有 | 22af3cb20d88 |
| [chase-near-stride-256k](../output/benchmarks/chase-near-stride-256k/summary.json) | measurement | timing | simple | 2.034 | 缺失 | 缺失 | 1a3299617e35 |
| [debug-timing-bounded-drain-near-256k-pass](../output/benchmarks/debug-timing-bounded-drain-near-256k-pass/summary.json) | regression_smoke | timing | simple | 2.712 | 003ceb2fd56d | 有 | 54d01a080ddf |
| [pilot-local](../output/benchmarks/pilot-local/summary.json) | regression_smoke | timing | simple | 1.357 | 缺失 | 缺失 | 29c9c10cdfb5 |
| [stream-far-768k-long](../output/benchmarks/stream-far-768k-long/summary.json) | measurement | timing | simple | 11.581 | 003ceb2fd56d | 有 | 6117a8035d55 |
| [stream-far-ddr-768k](../output/benchmarks/stream-far-ddr-768k/summary.json) | measurement | timing | ddr | 13.122 | 003ceb2fd56d | 有 | 6162a4afdea5 |
| [stream-far-dual-768k](../output/benchmarks/stream-far-dual-768k/summary.json) | measurement | timing | simple | 13.248 | 003ceb2fd56d | 有 | 778280a61bbe |
| [stream-local-768k](../output/benchmarks/stream-local-768k/summary.json) | measurement | timing | simple | 7.901 | 缺失 | 缺失 | ad79a18553ae |
| [stream-local-ddr-768k](../output/benchmarks/stream-local-ddr-768k/summary.json) | measurement | timing | ddr | 8.578 | 003ceb2fd56d | 有 | 670b3f9dc4bb |
| [stream-near-768k-long](../output/benchmarks/stream-near-768k-long/summary.json) | measurement | timing | simple | 10.464 | 003ceb2fd56d | 有 | 1fd529104ebf |
| [stream-near-ddr-768k](../output/benchmarks/stream-near-ddr-768k/summary.json) | measurement | timing | ddr | 11.887 | 003ceb2fd56d | 有 | d18b1d6f0f0c |

这些单次短规模运行用于建立可重复的首版基线，尚未形成多次独立运行的置信区间。当前完整 128B 信封按单条 256B Flit 占用假设计时，未实现 slot packing/完整协议物理编码，因此数值仅用于本模型内的配置比较，不能当作真实 THLink 器件校准。

报告再生成：

```bash
python3 scripts/summarize_simbricks_THLink_bench.py \
  --input-root output/benchmarks \
  --output-json doc/simbricks-THLink-benchmark-results.json \
  --output-markdown doc/simbricks-THLink-benchmark-results.md
```
