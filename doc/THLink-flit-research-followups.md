# FLIT科研实验第二轮：冻结校准、时间局部性与论文启发

日期：2026-12-10。本轮已实际运行 **18个训练点、702个独立留出测试点、3,510条模型预测**。程序为 [run_THLink_flit_calibration_experiments.py](../scripts/run_THLink_flit_calibration_experiments.py)，原始数据见 [THLink-flit-calibration-20261210](../output/experiments/THLink-flit-calibration-20261210/)。

**这些是独立RwD语义槽位参考实验，不是gem5系统实验、不是实际硬件校准，也不证明完整THLink协议符合性。** 它们用于决定生产模型该保留哪些状态，后续gem5/交换机/BI结果需要单独列出。

已经得到一个比“FLIT比事务模型准确”更具体的研究方向：**每类平均线路成本可以很好拟合大突发及某些混合流；但相同事务数、相同全局到达率和相同出口占比，仍可能因目的地时间排序不同而产生显著不同的FLIT数。** 实验要揭示失效条件，也要保留简单模型成功的条件。

## 1. 训练和评估如何避免只击败粗弱基线

不可修改地导入上一轮 `run_THLink_flit_microexperiments.py`。本轮没有修改这个参考程序或生产路径。

每个格式分别用420、840、1680条同时就绪消息训练，完整MemWr和8B有效MemWrPtl分别训练。三个长度均覆盖所选格式的完整布局周期，避免有限尾部填充被误拟合为稳态成本。

训练取得两组参数：每类平均wire bytes/message，以及串行byte-service不能解释的平均接收重组offset。先将参数保存到 `frozen-model.json`，然后才计算留出结果，执行结束再次检查参数和参考源码hash不变。所有held-out长度和到达场景均未用于拟合；每条轨迹保留SHA256。

HBR/forced-G PBR使用相同CKID=0x100；PBR zero-tail为CKID=0的条件布局。假定从合法TSP/目标加密配置快照出发，不研究密码计算、配置命令或安全验证。延续上一轮的Standard256B、H14/G14、隐式64B数据/BE及rollover子集。

| 对照 | 已实现定义 | 必须保留的边界 |
| --- | --- | --- |
| 一消息256B | 每消息序列化256B | 原实现风格基线，不能作为唯一对手 |
| 连续语义字节 | 完整头位数/8 +64B数据，partial另加8B BE | 刻意省略槽/PHY开销的连续成本模型，不称规范wire布局 |
| 完整写单成本校准 | 各格式仅用full训练出的B/message，适用于全部消息 | 观察不区分partial会怎样 |
| 每类成本校准 | full和partial分别拟合B/message与平均offset，逐出口FIFO byte-service | 不含FLIT尾部和发送busy时自然积累的显式状态 |
| 每类成本＋已知批次取整 | 按相同到达时刻、相同物理出口分批，批次成本向上取整到256B | 更强的简单计数基线；只预测wire，不虚构其时序模型 |

最后一种基线可以直接观察输入轨迹中哪些消息同时到达，不使用参考模型的FLIT边界。它不能跨不同到达批次识别发送器busy期间的聚合，因此不是完整打包器。

训练得到：

| 格式 | full B/message | partial B/message | full平均offset/ns | partial平均offset/ns |
| --- | --- | --- | --- | --- |
| HBR | 85.333 | 102.400 | 2.667 | 3.200 |
| PBR zero-tail | 85.333 | 102.400 | 2.667 | 3.200 |
| PBR G-required | 91.429 | 109.714 | 3.714 | 3.429 |

模型速率32GB/s、完整FLIT序列化8ns。时延指标为TX入队到DATA/BE完整到达RX的单向重组，不包括后端、Cmp或返程。所有负载为有限开放环轨迹；过载下的积压均值不能称为稳态时延。多出口时只统计合并平均值，**没有把各出口P99做加权后冒充全局P99**。

## 2. 已运行矩阵

- 144个小突发：每格式、full/partial、N=1..24。
- 30个到达间隔：每格式、full/partial、120条消息、间隔4/8/16/32/64ns。
- 42个周期突发：每格式、full/partial、240条消息、突发大小1/2/3/4/7/12/24、周期128ns。
- 108个混合流：partial比例25/50/75%，240条、间隔0/4/16ns，grouped/alternating/两个随机排列seed。
- 378个出口时间局部性：N=12/96/240，1/2/3/4/6/8/12个物理出口、间隔0/4/16ns、round-robin和按出口聚集排列。

出口实验直接规定消息到达各出口TX队列的时间，没有入口拆FLIT、crossbar或路由的因果时序，因此称为**egress trace实验**，不能写成完整交换机系统结果。

## 3. 结果：一个更强的简单模型确实能预测一部分曲线

HBR的48个full/partial小突发和14个周期突发，**每类成本＋批次取整的wire预测误差均为0**。

例如完整写小突发的线路成本就是 `256×ceil(N/3)`。一个模型只要知道该流的成本和batch边界，就能复现这个台阶，而不必逐数据槽解码。

另外，240条同时就绪、50% full＋50% partial交替流：

| 模型 | wire bytes | 相对槽位参考误差 | 平均重组/ns |
| --- | --- | --- | --- |
| 槽位参考 | 22528 | — | 357.067 |
| 仅full成本校准 | 20480 | −9.091% | 324.000 |
| 每类成本校准 | 22528 | 近似0% | 356.267 |
| 每类＋batch取整 | 22528 | 0% | 未建模 |

每类校准在这个留出混合点甚至把平均重组误差降至约−0.224%。这支持一个应当保留的负结果：**仅证明“partial比full开销大”或“有限batch有台阶”，还不足以证明完整FLIT引擎不可替代。**

## 4. 结果：固定平均成本无法同时解释稀疏流和自然聚合

固定120条完整写、HBR，所有模型输入轨迹相同：

| 消息间隔 | 参考FLIT数 | 参考wire bytes | 每类校准预测 | batch取整预测 |
| --- | --- | --- | --- | --- |
| 4ns | 61 | 15616 | 10240（−34.426%） | 30720（＋96.721%） |
| 16ns | 120 | 30720 | 10240（−66.667%） | 30720（0%） |
| 64ns | 120 | 30720 | 10240（−66.667%） | 30720（0%） |

间隔4ns时，当前FLIT发送占用8ns，busy期间到来的消息会自然进入下一次打包。仅按输入的相同时刻分批，把它们全视为独立batch，反而高估线路成本。

间隔16ns时，发送器每次已有空闲，不等待就会发出不满FLIT。由大突发校准出的每消息85.333B不再适用。每类校准的平均重组预测为5.333ns，参考为8ns，偏差−33.333%。

这证明的是两种**明确省略发送/批次状态**的抽象在特定场景失效；不能推广成所有事务级模型都无法预测。若事务级模型加入等价的busy/coalescing状态，它已保留了本现象的关键机制。

## 5. 新发现：出口的时间局部性比出口数量本身更有区分度

固定96条完整写、HBR、全局每4ns一条、4个独立32GB/s出口，每个出口恰好24条，传播与后端均不加入。只改变目的地排序：

| 排列 | 每出口到达特征 | 总FLIT数 | wire bytes/message | 平均重组/ns |
| --- | --- | --- | --- | --- |
| round-robin | 同出口每16ns一条 | 96 | 256.000 | 8 |
| 按出口连续聚集 | 同出口连续每4ns一条，之后空闲 | 52 | 138.667 | 10 |

两种排列具有**完全相同的消息数、消息类别、全局到达时间、出口访问占比和路径属性**。固定每类B/message模型对两者预测同样8192B，却无法区分参考的24576B与13312B。

按出口聚集减少45.833%的总FLIT，却增加25%的平均单向重组时间。原因是出口在连续局部流量中形成自然合包和短排队；round-robin分散到达使每个出口发送器空闲后立即发出一条消息。

这不是交换机仲裁策略实测，也不是多主机BI慢了25%；它提供了一个适合接入生产交换机的受控输入。下一步固定真实入口到达与crossbar资源，通过受约束重排/出口调度观察这个取舍是否仍存在。

![冻结校准与留出实验](../output/experiments/THLink-flit-calibration-20261210/calibration-heldout.png)

## 6. 结合论文继续发掘的实验

本轮直接复核已有三篇全文，并新增读取 Sun等 *Demystifying THLink Memory with Genuine THLink-Ready Systems and Devices*（MICRO2023，作者预印本）。[原文](https://arxiv.org/pdf/2303.15375)、[正式DOI](https://doi.org/10.1145/3613424.3614256)。下载快照、文本与SHA256见 [papers/manifest.json](../output/experiments/THLink-flit-calibration-20261210/papers/manifest.json)；以下页码均指所读PDF物理页码。

### E1：相同平均负载，不同突发相关性

启发：Demystifying §4.1（PDF4–5页）区分依赖pointer chasing与16条独立随机访问；它们利用并行路径的能力不同。FlexTHLink §IV及§IV-A（PDF6–7页）同样将确定性流量与应用ROI区分。

实验：固定每主机平均消息率、类别计数、目的地直方图，比较均匀到达、周期burst、同主机burst、跨主机同步burst、随机相位burst。禁止同时改变CPU配置和后端。第一步回放同一已记录轨迹，再在多独立pointer-chain/不同MLP负载上闭环验证。

指标：逐出口合包率、空槽、FLIT interdeparture、queue occupancy、credit stall、P50/P99及逐主机公平性。新意应在**标准合法装槽下，时间相关性改变哪个资源瓶颈或策略排序**；“burst影响尾延迟”本身不是新发现。

本轮egress-locality结果已给出第一条可复算证据，但尚未包含有限缓冲和主机反馈。

### E2：packing优化是在消除瓶颈，还是把压力推给下一层

启发：FlexTHLink §IV-A.3，Fig.8（PDF7页）固定DRAM队列增加switch queue后，switch-full下降而DRAM admission压力增加；THLink-DMSim §V-D，TableIV（PDF10页）把响应queue耗尽、上游反压和LLC MSHR耗尽联系起来。

实验：以同一offered trace对照pack立即/有界等待/高填充策略，二维扫描RX reassembly entries与后端queue，另固定总buffer字节而不是只固定entry数。先使用固定介质服务，再接DRAM。

问题：FLIT更满会在一个接收事件同时释放更多完整消息，形成后端microburst；是否在相同平均带宽下增加后端排队？如果只看到上游stall减少，下游stall增加，应称瓶颈迁移，而不是无条件优化。

指标：每FLIT完成消息数分布、每周期backend admission、RX有效字节/entry占用、各层stall时间、MSHR阻塞和应用进度。这里需要实际消息准入、reassembly和后端事件；仅换一个固定延迟不能完成实验。

### E3：按事务公平、按FLIT公平与按字节公平是否一致

启发：FlexTHLink §III-F、§IV-E（PDF5–6、11–12页）已有多主机FIFO/RR/WRR，不能把“比较RR与WRR”当首创。

实验：主机A以稀疏控制/BI依赖为主，B以满载DRS/RwD为主。保持各流请求数与路径固定，比较以message、wire-byte、FLIT或slot预算计费的有界仲裁；再交换A/B角色排除host编号偏好。

问题：一FLIT可能装多条消息，一条数据消息也可能跨FLIT。按FLIT轮转是否偏向易合包或控制消息密集的主机？slot偏好是否通过减少空槽提升利用率，却饿死另一类？

指标：每主机完成率、normalized slowdown、最大等待、Jain公平性、BI闭环和总线效率。必须保留必需写回/BIRsp的前进性，不能为“公平”堵住完成依赖。

### E4：full-duplex最佳读写比例会否随合法packing变化

启发：Xerxes §5.3、Figs.17–19（PDF13–14页）已经系统扫描读写比×header overhead并研究实际trace；Demystifying §4.2（PDF5–6页）显示不同指令/设备的读写带宽效率不同。

实验：使用真实Req/RwD/NDR/DRS槽规则，固定后端，扫描读写比、独立请求窗口、目的地局部性和MDH开关。将Xerxes式平均头开销模型拟合在一个比例，再评估其他比例，而不是只重画“1:1优于只读”。

指标：两个方向各自的header/data/BE/空槽/FLIT、实际有效带宽、因协议依赖产生的反向空闲。研究焦点是**离散slot限制是否改变最佳比例或近似模型误差**。本轮仅RwD单方向，不能提前声称观察到该结果。

### E5：BI空间合并与FLIT时间合包会互相帮助还是冲突

启发：Xerxes §5.2，Fig.16（PDF12–13页）已发现InvBlk减少控制操作，却会增加host处理和数据竞争，不能复述其结论当新贡献。

实验：在后续实现合法Block BI后，固定失效行集合，分开开关InvBlk与业务FLIT合包；再改变脏行比例、同设备行连续性与CPU cache状态。比较四种组合，而不是直接把两项优化同时打开。

问题：空间合并减少BISnp数量，是否反而降低时间合包机会或形成脏写回burst？更多被动失效是否延后后续miss？

指标：每回收一行的FLIT与hop-wire bytes、host snoop处理、dirty MemWr、DCOH等待、无用失效与应用缓存miss。当前未实现Block BI，明确作为后续候选。

### E6：哪些条件可以安全使用较粗模型，节省仿真成本

启发：本轮batch取整在一部分held-out上完全正确，说明完整逐槽状态并非所有实验都必须保留。FlexTHLink的fixed消融和Xerxes的仿真开销评估提供了比较精度与成本的方法，但本方向还需要独立实现。

实验：以合法FLIT层作为参考，建立只保留必需状态的轻量层，例如format/class成本＋per-egress busy/deadline＋明确的batch尾部；训练/验证集分开，扫描何时需要回退精确slot层。

指标：wire/latency/策略排序误差、模拟墙钟、事件数与内存。只在已证明的子集和边界内切换；不能因均值拟合良好就忽略数据关联、BI前进性或周期合法性。

这也可能形成有价值的研究成果：明确何时粗模型足够，何时必须启用FLIT细节，并以可复现条件说明其代价。

## 7. 正确的先后次序

1. 用本轮trace和expected output检查生产引擎：尤其小burst、busy期间自然聚合、跨FLIT和同出口时间局部性。
2. 固定protocol/coherence policy，先做E1/E2的开放环资源对照，再运行gem5多主机共享小包＋背景流。
3. 把BI→必要写回→Cmp→BIRsp的每段等待关联到实际FLIT trace，检验“更多合包而更慢”的因果链。
4. 在完成DRS/BI混合合法packing、有限credit和资源生命周期后开展E3/E4；E5依赖Block BI扩展。
5. 报告简单模型成功点和失败点；如果策略排序没有反转，不能用先验假设代替结果。

## 8. 复现与文件

```bash
cd /home/jiake/project/SimTHLink-main
python3 scripts/run_THLink_flit_calibration_experiments.py
# 若需要同时生成图表，使用安装matplotlib的Python环境：
/tmp/THLink-flit-calibration-venv/bin/python scripts/run_THLink_flit_calibration_experiments.py
```

训练、留出、逐模型预测与分组摘要均同时保存JSON/CSV。`counterexamples.json`收录上述代表点；`provenance.json`记录参考脚本、本轮脚本和已读论文hash、训练ID、全部held-out trace hash及冻结参数hash。`calibration-heldout.{png,pdf,svg}`为四联图。

随机seed只改变明确的消息排列，用于可重现工作负载样本；没有把确定性重复当作硬件置信区间。所有误差都是相对于所选slot reference子集，不是针对真实THLink硬件的误差。
