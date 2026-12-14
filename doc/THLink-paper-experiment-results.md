# THLink 池化与共享：论文方法调研后的先导实验

本轮实际完成 **21 组池化实验**、**3 组简化后端交叉检查**，
以及 **10 个共享配置 × 3 次执行（30 次）**，合计 **54 次成功运行**。
所有纳入下表和图形的实验均通过数据、路径、信用归还、共同停止及后端排空检查。
论文调研见 [来源与实验方法](THLink-paper-experiment-survey.md)，问题与对照见 [实验计划](THLink-paper-experiment-plan.md)。

## 测量边界

这是当前模型下的可复现先导结果，不是硬件性能预测，也不是被引论文绝对性能的复现。
CPU 为 TimingSimpleCPU，Classic 每主机单核；池化 L1D=16KiB、末级 L2=64KiB。
共享程序同样使用 L1D=16KiB、L2=64KiB。池化主矩阵使用原生 DDR；共享矩阵使用
原生 Type-3 控制器加 30ns SimpleMemory，以分离协议交互，不能把两组当作相同介质横比。
链路基线为每段传播 10ns、每次交换处理 10ns、每个语义 FLIT 序列化 2ns。
程序在 SE 模式执行，Linux 全链路功能验收另见
[双 Linux 验收](simbricks-THLink-shared-fullsystem.md)，不能混作本轮的应用性能结果。

共享路径每次可缓存读取保守申请独占，不同时保留多主机 S 副本。消息按一个 256B 语义
FLIT 计费，尚无多消息装槽；因此不声明真实链路线速、协议峰值效率或硅片校准误差。
下文 RTT 包括生产者写入、读轮询、消费者逐字校验和应答，不是裸 THLink 链路往返。

## P1：缓存、放置与顺序访问

| 位置 | 256KiB 随机指针环 ns/access | STREAM-derived Triad 有效 MB/s |
| --- | ---: | ---: |
| local | 111.681 | 327.135 |
| near：一台交换机 | 352.981 | 148.240 |
| far：两台交换机 | 388.364 | 135.881 |

far 相比 near 多 **35.383ns/access**。这是额外网络路径、设备时序与模拟事件相位的
组合，不等同单条物理链路的传播延迟。STREAM 使用三个 256KiB 数组，各为模型末级缓存
的 4 倍；元素数仍小于官方 STREAM 要求，必须称为 scalar STREAM-derived variant。

16KiB 工作集下，local 与 far 指针环分别为
**14.784／14.784ns/access**，
两者计时 ROI 的 THLink 请求均为零。这证明“数据分配在 THLink”不代表每次测量都访问 THLink；
主对照的缓存外远端 ROI 则有 4096 次读请求。

![池化实验](figures/THLink-paper-20261210/pool-overview.png)

## P2：并发、队列和参数敏感性

- Concurrent private pooling per-host dependent_pointer_ring：双主机／单主机的逐主机指标比为 1.0007，ROI 交叠 1.592ms；不表示链路饱和或不存在竞争。
- Concurrent private pooling per-host Triad：双主机／单主机的逐主机指标比为 0.9974，ROI 交叠 57.320ms；不表示链路饱和或不存在竞争。

链路传播、交换处理与序列化分别单独扫描，原始参数和分数保留在 CSV；
趋势应结合 DDR 排队／刷新相位与同步门控解释，不能把每个差值反推为裸硬件部件延迟。
相同种子、相同配置的 far 指针环重复三次完全一致，是执行可重复性证据，不是硬件样本
的统计置信区间。SimpleMemory 三组额外交叉检查单列保存，不与 DDR 主结果混合：将每条链路传播从
10ns 增至 20ns，far 依赖读取精确增加 **60ns**（往返共六条链路）；将每台交换机处理
从 10ns 增至 20ns，精确增加 **40ns**（往返共四次交换处理）。逐拓扑比较确认每组只改
这一个参数，交叉检查误差为 0ns。这检查了所选模型的延迟记账，不是硬件校准。

## S1：共享内存消息通信

所有配置均预热 4 轮，再对 32 轮做生产者
m5 workbegin/workend 虚拟时间测量。共享区不使用 UC 或显式 CLFLUSH 来替代一致性。
吞吐按每轮单向有效 payload 计，ack 和控制字节不算有效 payload。

| payload B | 中位 RTT μs | 有效 MB/s | BI／轮 | 脏写回／轮 |
| --- | ---: | ---: | ---: | ---: |
| 8 | 2.481 | 3.225 | 6.00 | 3.00 |
| 64 | 2.873 | 22.276 | 6.00 | 3.00 |
| 256 | 6.803 | 37.630 | 12.00 | 6.00 |
| 4096 | 85.403 | 47.961 | 132.00 | 66.00 |

每个配置均保留 3 次原始值、均值、范围和标准差；它们重复同一确定性
工作负载，不是独立工作负载抽样。图中使用中位数，不绘制容易造成误解的硬件置信区间。

![共享通信实验](figures/THLink-paper-20261210/shared-overview.png)

## S2：控制字段布局与一致性消息开销

64B payload 下，seq/ack 同行相对分行的 RTT 比为 **1.000**（两者耗时相同）。
但 BI 从 **6.00 增至 7.96875 次／轮**（增加 32.81%），
全跳共享流量放大从 **433.125 增至 552.125**（增加 27.47%）。
本例说明只看总时间会漏掉一致性流量变化，性能与协议开销应当联合报告。
这个实验比较的是控制字段布局，包含真实通信和轮询；不能直接推广成所有伪共享应用的
结论。当前保守独占读取本身也会迁移权限，所以 padding 的收益必须由数据决定，不能
预设为“分行一定更快”。

全跳流量按共享消息在每条物理链路实际发送的次数乘 256B 计算，再除有效 payload。
它包含协议与物理跳数放大；不是端口峰值带宽，也不是完整逐位 Slot 编码的有效率。
统计仅取 coherent 共享消息；私有校验通过计时后的 done 标记门控，没有混入主 ROI。
ROI 采用生产者的统一起止时刻，网络事务可能跨越边界，因此计数是该时间窗口内的速率／
放大率，不声称每一轮都拥有完全独立且精确相同的因果消息集合。

![一致性与网络计数](figures/THLink-paper-20261210/shared-accounting.png)

## 本轮不能回答的论文问题

本轮没有校准硬件，没有饱和负载与高 MLP/O3，多主机只读 S 状态优化、有限目录替换、
BIConflict early/late 的定向竞争、多核 Ruby、运行时 FM、交织及大规模生产应用仍需扩展。
因此这些结果提供模型行为和研究方向的基线，不能单独支撑“全面 THLink 语义”或顶会创新性声明。

下一轮建议按以下顺序形成论文研究主线，而不只是继续堆工作负载：

| 优先级 | 研究假设 | 需要的模型扩展／对照 | 验收指标 |
| --- | --- | --- | --- |
| 1 | 保留 S 能减少只读共享和轮询中的不必要权限迁移 | 全部取独占 vs 合法 S/E 策略；补主机外部权限升级 | 同数据结果下 BI、脏写回、RTT、吞吐的变化 |
| 2 | 目录容量决定共享负载何时出现 BI 放大 | 无界目录 vs 有限组相联 SF；替换必须先回收副本 | 容量／关联度曲线、替换 BI、尾延迟、前进性 |
| 3 | 网络拥塞与设备拥塞可以由内部证据区分 | 有界队列＋可控请求注入强度，固定 victim 加 aggressor | loaded latency、各级等待、饱和吞吐与公平性 |
| 4 | 模型准确性需要独立参照 | 单跳硬件／参考模拟器校准，再做多跳理论交叉检查 | 延迟与带宽误差及适用范围，不只趋势相符 |

以上是后续方案，本轮未将这些尚未实现或未执行的实验记为成绩。

## 复现与原始证据

```bash
python3 scripts/run_THLink_pool_experiments.py --output output/experiments/THLink-paper-reproduce/pool
python3 scripts/run_THLink_pool_experiments.py --native-media simple \
  --cases chase-far,chase-far-link-20ns,chase-far-route-20ns \
  --output output/experiments/THLink-paper-reproduce/pool-isolated
python3 scripts/run_THLink_shared_experiments.py --output output/experiments/THLink-paper-reproduce/shared
```

具体参数以各计划、commands 和 provenance 为准。绘图使用包含 matplotlib 的 Python 环境：

```bash
python3 scripts/analyze_THLink_paper_experiments.py --input-root output/experiments/THLink-paper-20261210
```

- [21 组池化原始汇总](/home/jiake/project/SimTHLink-main/output/experiments/THLink-paper-20261210/pool/summary.json)
- [SimpleMemory 延迟交叉检查](/home/jiake/project/SimTHLink-main/output/experiments/THLink-paper-20261210/pool-isolated/summary.json)
- [共享重复实验汇总](/home/jiake/project/SimTHLink-main/output/experiments/THLink-paper-20261210/shared/summary.json)

- [全部图形 PDF](/home/jiake/project/SimTHLink-main/doc/figures/THLink-paper-20261210/THLink-experiment-figures.pdf)
- [运行开始时的模型与二进制指纹](/home/jiake/project/SimTHLink-main/output/experiments/THLink-paper-20261210/provenance-start.json)

性能只使用模拟虚拟时间；宿主墙钟仅为实验运行成本。源码树含未提交修改，不能只靠
Git HEAD 识别实现，必须同时核对报告中源码／二进制 SHA256。
