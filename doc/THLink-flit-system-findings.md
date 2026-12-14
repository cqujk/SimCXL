# FLIT策略系统实验：已观察到的取舍与重打包事件顺序

本文件记录实际gem5 / SimBricks SE实验，区别于此前独立Python槽位微基准。
主矩阵24组×32轮、补充3组×256轮、派发消融5组×32轮及2组×256轮均已通过数据校验、六类credit归还、CPU/native backend
drain、同tick协调停止和实际FLIT双端记账检查。模型、配置、适用范围见
[实验方法](THLink-flit-system-experiment-method.md)。这些是语义槽位与完整事务执行的系统
结果，不是完整wire-bit/CRC/FEC/replay模型或真实硬件测量。

## 1. 原始证据

- 主矩阵：[THLink-flit-system-20261210](../output/experiments/THLink-flit-system-20261210/)。
- 长运行：[THLink-flit-system-long-20261210](../output/experiments/THLink-flit-system-long-20261210/)。
- [主矩阵图](figures/THLink-flit-system-20261210/packing-shared-tradeoff.png)，同目录有PDF/SVG。
- 每个目录的 `invocation.json` 保存当次gem5二进制、工作负载和配置源码hash；`summary.json`
  / `trials.csv`汇总，case/repeat子目录保留原始trace和所有节点结果。旧数据不随后续代码重建而覆盖。
- [逐跳重打包原始见证](../output/experiments/THLink-flit-system-20261210/repacking-order-witness.json)。
- [BI间隔原始见证](../output/experiments/THLink-flit-system-20261210/packing-bi-conflict-evidence.json)。

## 2. 已观察：FLIT更少，应用往返仍可更慢

64B共享消息、无背景，4轮预热、32轮测量；序列化256B/8ns、每跳传播10ns、路由10ns。
应用往返使用A的总ROI除以32，含CPU/cache/轮询/校验等工作。FLIT为所有链路方向上的
**实际FLIT hops / 应用轮**，不是消息数×256的估算。

| 策略 | 应用平均往返ns | 实际FLIT hops/轮 | 设备BI P99 ns | ROI内late BIConflict次数 |
| --- | --- | --- | --- | --- |
| legacy一消息一FLIT | 3418.813 | 108.281 | 386 | 0 |
| packed立即发送 | 3636.813 | 96.188 | 527 | 64 |
| packed等待2ns | 3816.813 | 96.188 | 563 | 64 |
| packed等待8ns | 4356.813 | 93.000 | 671 | 64 |
| packed等待16ns | 5076.813 | 93.188 | 815 | 64 |
| packed等待32ns | 6516.813 | 90.188 | 1103 | 64 |
| critical，窗口32ns | 3836.188 | 90.156 | 379 | 0 |
| slot-aware，窗口32ns | 6516.813 | 90.188 | 1103 | 64 |

立即发送→等待32ns：FLIT减少约6.24%，应用往返增加约79.19%。critical策略在此配置中
保留相近线路成本，但显著减少BI关键路径等待。它没有优于立即发送的应用平均往返，
不能称为全局最优。低并行共享通信中slot-aware与FIFO32ns结果相同，是应保留的阴性结果；
槽型偏好不保证在所有工作负载都有效。

背景流和256B消息也已测量，不能把其差异全部归于相同offered trace：它们是闭环CPU工作负载。

| 工作负载/策略 | 应用往返ns | FLIT hops/轮 | ROI背景访问A/B |
| --- | --- | --- | --- |
| 256B / immediate | 7998.813 | 186.188 | 0 / 0 |
| 256B / wait32 | 13758.813 | 180.188 | 0 / 0 |
| 256B / critical32 | 8775.313 | 180.125 | 0 / 0 |
| 64B+bg4 / immediate | 4249.469 | 167.344 | 328 / 288 |
| 64B+bg4 / wait32 | 7427.094 | 174.969 | 376 / 332 |
| 64B+bg4 / critical32 | 5267.938 | 153.844 | 280 / 256 |

bg4中等待32ns甚至增加总FLIT，因为通信变慢改变了软件轮询和背景迭代次数。
这体现闭环反馈，也说明必须另用固定轨迹开放环实验分离纯packing效率。

## 3. 长运行：现象不是单个32轮边界点

8轮预热、256轮测量，其他条件相同；每组有1536个完整位于ROI中的设备BI样本。

| 策略 | 总ROI/轮 ns | 轮内区间P50/P99 ns | FLIT hops/轮 | BI P99 ns | late conflicts |
| --- | --- | --- | --- | --- | --- |
| immediate | 3636.102 | 3602 / 3602 | 96.023 | 527 | 512 |
| wait32 | 6516.102 | 6482 / 6482 | 90.023 | 1103 | 512 |
| critical32 | 3835.367 | 3801 / 3802 | 90.020 | 379 | 0 |

总ROI/轮包含轮间循环和marker相关指令，轮内区间从该轮payload操作前到ack之后，
因此数值不同。P99使用有限样本nearest-rank，并非统计置信区间；前两种策略的轮内区间
完全确定，不应把重复值包装成真实硬件随机尾分布。critical有小范围离散变化。

## 4. 新发现：交换机重打包改变同一FLIT内的BI与完成顺序

这是**当前实现/调度策略下的可复现事件顺序敏感性**，不是“THLink必然要求BI先处理”的结论。
接收端也可使用协议允许的不同通道调度；应通过独立receiver-dispatch消融检验其依赖。

一个可完全追溯的实例：HostA PID16，设备mem2 LD0，HPA `0x110000000`，普通请求Tag55，
BITag25。设备侧BI-ID0，主机侧经边缘转换为BI-ID64。时钟单位为ps。

| 节点/端口 | tick | 事件/槽布局 |
| --- | --- | --- |
| mem2 / link0 | 517846000 | DCOH对Tag55、LD0授予；该请求HPA为上述同一行 |
| mem2 / link0 | 517906000 | 数据/完成消息入发送路径，同tick因后续请求生成BITag25的BI |
| mem2 / link0 | 517914000 | 发送FLIT：S0=DRS(Tag55)，S1..4=data，S5=Cmp-E(Tag55)，S6=BISnp |
| switch2 / mem2端口1 | 517924000 | 接收上述FLIT |
| switch2 / ISL端口0 | 517942000 | 输出PBR FLIT，仍是DRS→Cmp-E→BI的槽顺序 |
| switch1 / ISL端口3 | 517952000 | 接收上述FLIT |
| switch1 / HostA端口0 | 517970000 | 重打包输出HBR：S0=BISnp，S1=DRS(Tag55)，S2..5=data，S6=Cmp-E(Tag55) |
| HostA / link0 | 517980000 | 收到FLIT；当前slot-order派发先处理BI，随后完成Tag55 |

因此不是凭空给某消息附加固定延迟，而是实际出口仲裁和槽顺序发生改变。主机在BI处理时
看见同地址请求尚pending，进入已有BIConflict/Ack流程。代表性主机内部时间线，相对BI接收：

```text
0ns      BISnp接收；读尚pending → 发送BIConflict；同tick收到MemData/Cmp-E
148ns    BIConflictAck到达，按现有规则归为late冲突
163ns    主机真实缓存探测产生dirty MemWr
171ns    MemWr开始发送
379ns    MemWr的Cmp到达；BI完成并排入BIRsp
```

相同工作负载legacy代表性实例中，Cmp-E在517124000到达，BI在517132000到达，前者早8ns。
主机无需BIConflict：BI后22ns产生dirty MemWr，238ns收到其Cmp并排入BIRsp。
两种主机BI处理间隔238→379ns的差值141ns，能够由新增冲突握手和后续snoop时刻解释。

32轮的packed immediate恰有64次late冲突，即每应用轮2次；legacy/critical32均0。
semantic message hops从legacy108.281/轮变为packed immediate120.281/轮，增加12/轮，
与每轮两次BIConflict/Ack跨3hop往返相符。packed实际FLIT hops仍更少，说明消息数和
FLIT数不能互换，也不能用固定应用消息图假设它们始终相同。

该现象对同FLIT控制消息派发顺序和DCOH/主机瞬态策略敏感。下面的合法派发消融
进一步区分合包等待和当前微架构选择的作用。

## 5. 已完成的派发消融与后续因果检验

已完成一项独立消融：只改变**主机**收到同FLIT时的内部消息派发，交换机保持原来的重打包
策略、所有NDR保持FIFO，不跨FLIT重排。新构建加入参数后，默认slot-order控制组与原构建的
RTT、FLIT数和冲突次数完全一致，排除了额外代码改动导致的基线漂移。原矩阵按原二进制hash冻结。

| 主机派发/策略，32轮 | 应用往返ns | FLIT hops/轮 | late conflicts | BI P99 ns |
| --- | --- | --- | --- | --- |
| slot-order / immediate，新构建控制 | 3636.813 | 96.188 | 64 | 527 |
| NDR-first / immediate | 3636.813 | 96.188 | 64 | 527 |
| responses-first / immediate | 3370.813 | 84.188 | 0 | 394 |
| responses-first / wait32 | 5866.813 | 78.188 | 0 | 778 |
| responses-first / critical32 | 3836.188 | 90.156 | 0 | 379 |

NDR-first没有效果：该主机实现等待普通读的data与permission都到齐才将pending标为完成，
单独提前Cmp-E但仍让BI先于DRS，不会消除瞬态。responses-first先处理该完整FLIT中已重组的
普通NDR/DRS，再处理BI，因此消除了这组样本中的冲突。不能将slot-order产生的全部额外
BIConflict称为协议不可避免的成本；它属于FLIT布局、接收调度及主机瞬态实现的相互作用。

规范依据：THLink4.0 §3.4 / Table3-58（正文183页，附件PDF186页）对BISnp、NDR、DRS
规定独立通道的阻塞／bypass关系，并非要求同FLIT按物理槽序串行提交给主机一致性状态机；
其中E6a约束同一cacheline的BIConflictAck不能越过先前Cmp类完成。§3.5.1.3及Fig3-25
（正文188页，PDF191页）给出活跃请求与BI的early/late冲突流程，MemData相对Ack没有
同样的排序要求。本消融只改变同一已完整接收FLIT内的主机派发，保留NDR相对FIFO，不
改写wire数据顺序或提前处理未来FLIT，是明确的微架构选择。该子集复核不构成完整协议
一致性认证。

控制冲突因素后，立即发送→等待32ns仍然出现**FLIT减少约7.13%，应用往返增加约74.05%**。
设备BI P99 394→778ns，说明等待取舍并非完全由上述冲突路径造成。critical32在responses-first
条件下的线路成本与应用往返都高于immediate，不能由原slot-order结果推广成总是更好的策略。

长运行256轮复核：responses-first immediate为3370.102ns/轮、84.023FLIT hops/轮；
wait32为5866.102ns/轮、78.023FLIT hops/轮，均0次冲突，1536个BI样本/组。
轮内P50/P99分别3336/3336ns与5832/5832ns，为确定性样本。

原始数据：[派发消融32轮](../output/experiments/THLink-flit-system-rxdispatch-20261210/)、
[派发消融256轮](../output/experiments/THLink-flit-system-rxdispatch-long-20261210/)，
每目录有独立二进制hash、默认控制、raw trace、analysis和PNG/PDF/SVG图。

仍待继续：

1. 将同FLIT接收派发、跨消息优先级和有限接收流水作为显式设计变量，记录NDR顺序和
   不同地址公平性，避免把一种软件派发顺序当成唯一THLink实现。
2. 固定开放环轨迹，去掉CPU轮询反馈，检查合包窗口与线路成本本身；再返回闭环应用。
3. 更高MLP/多数据头流量检验slot-aware是否在真实可竞争负载生效；当前低MLP相同结果
   不否定所有槽感知策略，也不能据此宣称优势。
4. 共享状态策略、设备有限SF、不同dirty比例和receiver资源容量要逐项控制，不能同时改变
   coherence policy后把所有BI差异归给packing。
