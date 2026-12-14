# FLIT科研实验：已完成结果与下一轮优先项

> 后续新增118组实际系统实验及更具体的机制发现，见 [第二轮insight与证据](THLink-flit-insights-round2.md)。
> 本文保留第一轮结果，日期相同不表示其运行模型或矩阵与后续完全一致。

日期：2026-12-10。对应用户要求的三个方向：校准事务模型的泛化能力、packing与共享通信关键路径、槽位策略与逐出口重打包。

**已经完成74组实际gem5/SimBricks性能运行；另有独立校准与生产codec策略实验，以及双Linux集成验收。** 这些证据分层报告，不能合并称为74组硬件验证或全部属于全系统应用。

![实际gem5实验的线路成本与完成时间取舍](figures/THLink-flit-system-20261210/research-overview.png)

## 1. 本轮实现与实验清单

生产数据路径新增Standard256B语义Slot packer/unpacker：15槽、六类THLink.mem消息、H/G容量、多消息头、各类rolling128B限额、隐式64B数据/BE、跨FLIT解析、每物理出口独立打包/串行化、交换机按出口重新封包。完整范围见 [模型说明](THLink-flit-integrated-model.md)。

| 证据层 | 实际运行 | 主要用途 |
| --- | --- | --- |
| 真实gem5 timing包源/SimBricks/原生设备 | 池化40组 | 有限并发、实际路由重打包和批次完成时间 |
| 真实gem5 CPU/Classic/SimBricks/DCOH | 共享主矩阵24组；256轮复核3组 | packing窗口、应用RTT、BI闭环、背景流 |
| 同一系统的主机同FLIT派发消融 | 32轮5组；256轮2组 | 区分BIConflict与合包等待的因果作用 |
| 冻结校准的独立RwD参考 | 18训练＋702留出，3510个预测 | 简单模型何时能拟合、何时会失效 |
| 生产C++codec独立饱和回放 | 216组，每组512消息 | 同一固定ready序列上的策略排序，排除CPU反馈 |
| 双Linux＋真实驱动镜像验收 | 4轮，packed模式 | 内核/镜像、缓存、BI/写回与实际FLIT全链路兼容；不作应用性能对照 |

74组性能运行全部通过各自的数据、请求/BI、逐类credit、peer收发和排空检查。另两组早期SE smoke未计入性能矩阵。完整机器索引见 [research-index](../output/experiments/THLink-flit-research-index-20261210.json)。

## 2. 发现一：校准的平均事务成本，仍会漏掉时间局部性

在大突发单链路训练各消息类的平均wire cost，再冻结参数。HBR full为85.333B/message、partial为102.4B/message。加入“相同时刻batch取整”的更强基线后，HBR小突发与若干周期突发的线路字节**可以准确预测**；这些阶梯不能据为只有逐槽模型才可观察。

但该模型仍缺少发送器busy和per-egress聚合状态。例如相同96条完整写、全局每4ns一条、4个出口且各出口各24条，只改变目的地排序：

| 目的地排列 | FLIT总数 | 平均单向重组/ns |
| --- | --- | --- |
| round-robin | 96 | 8 |
| 按出口连续聚集 | 52 | 10 |

两者类别计数、全局到达时刻和出口直方图相同，固定每类平均成本给出相同预测，却无法表达96与52的差别。**必须保留的抓手是出口上的时间局部性和发送忙时，不是仅记总事务数与平均带宽。**

这里是直接规定出口到达轨迹的参考实验，未模拟crossbar和主机反馈。不能把其等待数值冒充交换机实测。方法、强基线成功点和失败点见 [冻结校准实验](THLink-flit-research-followups.md)。

## 3. 发现二：合包减少线路流量，却可能增加真正的请求完成时间

实际六进程gem5池化：每主机96次64B写后96次校验读，每类窗口32，两设备路径、后端和8ns/256B的发送预算相同。

| 策略 | 实际全拓扑hop-FLIT | 写批次/ns | 读批次/ns |
| --- | --- | --- | --- |
| 一消息一FLIT | 1928 | 976 | 976 |
| 合法槽位，立即 | 1087 | 656 | 744 |
| 合法槽位，等待8ns | 932 | 680 | 847 |
| 合法槽位，等待32ns | 513 | 724 | 1074 |

立即→等待32ns：FLIT减少**52.81%**，读批次增加**44.35%**。不是单向重组估算，而是经过真实原生后端、返回响应、请求retry和checked-read后的完成时间。

FLIT数覆盖初读/写/读全程；读批次是读阶段makespan，两者口径明确分开。包源是有限窗口的闭环注入，策略改变后的接受时刻可能变化；不能声称逐条offered trace完全相同。见 [池化结果](THLink-flit-pool-experiment-results.md)。

## 4. 发现三：控制接收瞬态因素后，BI闭环中仍有显著等待取舍

两台单核1GHz TimingSimpleCPU、Classic WB缓存，以64B共享payload执行A→B→A往返。固定32轮、4轮预热、32GB/s模型速率、10ns传播/交换处理、30ns SimpleMemory。主机接收采用responses-first，在同一FLIT中先处理完整普通响应，保持NDR FIFO。本表均无BIConflict。

| 策略 | 实际hop-FLIT/应用轮 | 应用平均RTT/ns | 设备BI间隔P99/ns |
| --- | --- | --- | --- |
| 立即 | 84.188 | 3370.813 | 394 |
| FIFO等待32ns | 78.188 | 5866.813 | 778 |
| critical窗口32ns | 90.156 | 3836.188 | 379 |

立即→等待32ns：FLIT减少**7.13%**，应用RTT增加**74.05%**，BI间隔394→778ns。256轮复核仍为约3370.102→5866.102ns/轮，且零冲突。

critical优先关键类并跳过这些类的主动合包等待，但它也改变发送类序和闭环消息轨迹。本场景中critical的BI间隔更短，却没有在应用RTT或FLIT总量上优于立即发送。不能只用BI一个指标宣布最优。

背景流也已运行。背景访问数随等待改变，某些窗口甚至使总FLIT增加，说明CPU轮询反馈不能由固定消息图取代。当前共享读保守申请独占、BI保守失效，尚无多主机保留S副本的优化；绝对数值不能泛化到所有THLink共享实现。

应用RTT包含CPU/cache/校验/轮询和marker指令；BI P99是有限确定性样本的nearest-rank，并不是硬件随机尾延迟或置信区间。完整结果见 [共享系统发现](THLink-flit-system-findings.md)。

## 5. 发现四：交换机重新封包与接收派发会改变一致性瞬态

保存的逐跳trace显示：设备原输出为 `DRS → Cmp-E → BISnp`，经switch1出口重新封包后变成 `BISnp → DRS → Cmp-E`，它们仍是同一行的授权和随后BI。

slot-order主机先处理BI，发现同地址读尚pending，会发BIConflict；32轮产生64次late冲突。只将NDR排到BI之前仍无效，因为正常读还在等待DRS。改为同FLIT的完整普通响应优先后，冲突64→0，平均RTT3636.813→3370.813ns。

这证明本例必须一起考虑**出口类仲裁、合法槽顺序、RX派发以及主机Pending状态**。它不是THLink规定的必然罚时：规范允许相应通道越过，NDR内的Cmp/Ack顺序仍必须保持。原始槽位、请求Tag/HPA/LD/BI-ID关联和tick见 [机制见证](../output/experiments/THLink-flit-system-20261210/repacking-order-witness.json)。

原/新二进制结果分目录冻结；新binary默认slot-order控制点与旧结果完全匹配。responses-first是显式设计变量，未悄悄取代默认模型。

## 6. 发现五：槽位感知启发式的优劣会随消息混合反转

直接调用生产C++ Packer/Decoder，对同一固定512条ready消息的队列，方向分开、无限信用、无CPU/后端反馈。比较FIFO、slot-aware、critical，共216组。

| 固定输入 | FIFO FLIT | slot-aware FLIT | critical FLIT |
| --- | --- | --- | --- |
| PBR，BI回复密集，grouped，一半RwD为partial | 95 | 58 | 59 |
| PBR，均衡返程，alternating | 69 | 89 | 71 |
| HBR，写密集，alternating | 136 | 136 | 136 |

同一启发式第一组减少38.95% FLIT，第二组增加28.99%。第二组空槽6→306，BISnp平均首头FLIT index约33.8→58.8；优先数据/完成可能留下被rolling消息数上限约束的控制尾部。

即使总FLIT相同，类等待仍不同：第三组BIRsp平均首头index为6.156/2.375/2.813。index不是纳秒，也不是应用事务时延。当前启发式并非最优packer；HBR G6的BISnp＋NDR混合头尚未利用。独立backlog只研究已ready消息，不证明整个队列可由同一真实应用或一致性依赖图产生。

真实系统池化/共享的对应slot-aware32与FIFO32则完全相同；那些负载缺少足够竞争，未体现该优化。两种证据都保留。详见 [生产codec策略实验](../output/experiments/THLink-flit-policy-20261210/README.md)。

## 7. 按科研价值安排后续实验

论文复核包含FlexTHLink、Xerxes、THLink-DMSim v7，以及新增读取的MICRO2023 *Demystifying THLink Memory*。
精确章节、论文PDF/hash和对已有工作的重叠分析见 [后续研究说明](THLink-flit-research-followups.md)。

| 优先项 | 已有结果提供的依据 | 下一轮控制与目标 |
| --- | --- | --- |
| A：同平均负载，不同burst相位/出口时间局部性 | 96→52FLIT、消息直方图不变 | 在实际交换机用固定开放环轨迹，扫描跨主机同步/错峰，保留有限缓冲和逐跳因果时序 |
| B：packing与主机RX派发联合设计 | 64→0冲突；控制后等待代价仍存在 | 将解析宽度、RX队列资源和类调度显式建模，分离纯wire成本、冲突和队列等待 |
| C：按message、FLIT、wire-byte公平是否不同 | 216组策略排序反转与类等待差异 | 多主机不对称控制/数据流，固定资源总字节，测normalized slowdown与最大等待，保持BI完成路径前进性 |
| D：节省上游流量是否将压力转移到后端 | 一个FLIT可同时释放多条完整消息 | 固定介质再换DDR，二维扫描RX reassembly与backend队列，测每周期准入microburst而非只看平均带宽 |
| E：全双工的最优读写比会否改变 | 已有六类codec，原池化阶段分离不足 | 以混合Req/RwD/DRS/NDR、MDH及目的地局部性检验Xerxes式平均头开销模型的泛化 |
| F：何时可以安全使用较粗模型 | batch取整在部分留出点准确 | 保留最小busy/deadline/egress状态，测误差/排序保持与仿真walltime；不能只比较未校准粗基线 |

Block BI与时间合包交互、retry与合包耦合依赖尚未实现能力，作为后续候选，不计入本轮已完成实验。

当前最可支撑的研究表述是：**合法FLIT打包、逐出口重打包与接收调度共同改变线路成本、一致性瞬态和系统关键路径；固定每事务开销可在明确条件下失效，而某些更强的简单模型在特定范围仍足够。** 是否具备论文首创性还需更广源码比较和外部验证，不能由实验数量或“实现更细”单独决定。

## 8. 正确性、限制与证据定位

- 生产codec独立测试、实际包源checked-read、共享payload校验、native后端执行、六类信用排空和peer FLIT双端守恒通过。
- 双Linux packed模式验收：4轮、1852 actual hop-FLIT、68次BI、12次dirty BI写回；原vmlinux只读、磁盘per-host COW。见 [验收](../output/validation/THLink-flit-fs-20261210/packed-link-validation.json)。这不是Linux应用性能矩阵。
- 本轮无完整bit codec、CRC/FEC算法、replay、68B或LOpt/HS，无目标硬件周期校准。端口处理/串行化事件准确只针对所定义的模型。
- credit仍使用抽象控制记录，不建模全部规范CRD wire成本；交换内部无共享crossbar瓶颈或cut-through。
- 同步共享内存里的4096B语义IPC entry不等于线路大小。线路成本按真实虚拟256B FLIT计。
- 所有性能使用模拟ticks。重复/长运行提供确定性复核，不能作为硬件统计置信区间。
- 二进制/源码hash、配置、命令、逐槽trace、错误和结果分目录保存；历史数据不覆盖。未来运行器在启动前保存源码快照并检查运行前后hash。

入口和复现命令在各方法文档；总览图/机器索引用 [summarize_THLink_flit_research.py](../scripts/summarize_THLink_flit_research.py) 生成。
