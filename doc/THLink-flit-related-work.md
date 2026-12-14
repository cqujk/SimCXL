# 面向精确 FLIT/slot 建模的相关工作复核与研究主张

调研日期：2026-12-10。本文为新的研究方向补充证据，保留已有实验调研、计划与结果文档。这里的“精确”必须进一步区分：事务语义正确、合法槽位布局与占用正确、链路事件正确、实际逐 bit 编解码正确、硬件周期校准正确；前一项不能自动证明后一项。

本次直接复核三篇原论文的架构、实现与实验段落；没有以源代码审计证明其功能不存在。文中“未展示”均指这些固定版本论文没有给出足以确认的说明或测试，不等于作者的软件绝不支持。PDF 页码均为文件从第一页开始计数的物理页码，Xerxes 的物理第 6 页对应论文印刷页 333。

## 1. 固定来源与证据等级

| 编号 | 固定论文来源 | 此次重点阅读 | 本地原文 |
|---|---|---|---|
| F | Eom 等，*FlexTHLink: A Full-System Framework for Flit-Level THLink Controller DSE in Multi-Host Systems*，TCAD accepted author version，DOI [10.1109/TCAD.2026.3738028](https://doi.org/10.1109/TCAD.2026.3738028) | §III-B–F，PDF 4–6 页；Table II，PDF 6 页；§IV-A–E，PDF 7–12 页 | `/home/jiake/project/papers/THLink-experiments-20261210/flexTHLink-author-version.pdf` |
| X | An 等，*Xerxes: Extensive Exploration of Scalable Hardware Systems with THLink-Based Simulation Framework*，FAST 2026，[官方 PDF](https://www.usenix.org/system/files/fast26-an.pdf) | §3.2–3.6，PDF 6–7 页；§4，PDF 8–10 页；§5.2–5.3，PDF 12–14 页 | `/home/jiake/project/papers/THLink-experiments-20261210/xerxes.pdf` |
| D | Wang 等，*THLink-DMSim: A Full-System THLink Disaggregated Memory Simulator With Comprehensive Silicon Validation*，TCAD，[arXiv v7](https://arxiv.org/pdf/2411.02282v7)，2026-01-11 | §III-B–C，PDF 4–6 页；§IV，PDF 7–8 页；§V-D，PDF 10 页 | `/home/jiake/project/papers/THLink-experiments-20261210/THLink-dmsim-v7.pdf` |

文件 SHA256 与来源记录见仓库外 `/home/jiake/project/papers/THLink-experiments-20261210/source-manifest.json`。此处不给“所有 THLink 模拟器”下结论，尚需扩展 RTL/co-simulation、其他学术平台及公开 artifact 的源码核查。

## 2. FlexTHLink 的 FLIT 级到底做到哪里

### 2.1 它已经实质实现的内容

F §III-B–C（PDF 4–5 页）明确以控制器状态、流控与重试时序为目标，公开 replay buffer、credit availability、ACK/NAK timing、CFT 和 retry state。三类路径包括正常 FLIT 携带 ACK、出错 NAK 触发序列重传、没有正常出站流量时由 CFT 触发独立控制 FLIT。其事件涉及 timeout、ACK/NAK 到达、replay entry 释放和重传；不是只给每条消息增加一个固定延迟。

F §III-C（PDF 5 页）还区分了两个不同的 retry：gem5 TimingPort 对尚未接受消息的重新交接，与 THLink NAK 对已经发送序列的协议重放。其 replay admission threshold 将已提交条目与为延后首发请求保留的资源一起计入占用。

F §III-E（PDF 5 页）的关键原文是：

> “The network interface uses 68B flits, matching the THLink 1.x/2.0 flit-size abstraction, clocked at 500 MHz.”

该网络是独立的 Garnet THLink subnetwork，与 Ruby cache-coherence traffic 分开；request、response、control classes 通过扩展的 Ruby/SLICC message buffer 注入。模型使用 Garnet router pipeline、virtual-channel credit flow control、buffer occupancy、head-of-line blocking 和 switch allocation delay；控制器 stalls、控制 FLIT 与网络注入/弹出关联。

F §III-D（PDF 5 页）采用 DRAMSim3 completion callback 返回响应，因此有随 bank、调度和队列变化的后端服务时间。F §III-F（PDF 5–6 页）有多主机独立 Linux、每主机 PCI/THLink 状态与请求队列、FIFO/RR/WRR 仲裁；所有主机运行在一个 gem5 进程的共同时间线上。它把各主机窗口映射到共享 Type 3 后端的 **disjoint partitions**，这与多个主机共享同一物理 cacheline 的 BI 一致性不是同一项实验能力。

### 2.2 从论文不能确认的内容

F Table II（PDF 6 页）列出 `Packing/Unpacking = 2 Cycle/Flit`。这证明作者为该阶段计入了参数化处理时间，不能仅凭这一行推断已经实现下列所有内容：

1. Standard 256B 的 G/H/HS 槽类型与每种消息的合法字段、槽位置和短槽约束。
2. 多条独立 THLink.mem 消息在同一 FLIT 内的标准合法合包与空槽形成过程。
3. 不携带独立事务标识的隐式 data/BE slots、其顺序关联及跨 FLIT rollover 状态。
4. HBR 与 PBR 消息格式转换，以及交换机逐出口拆分、合并后对线速 FLIT 数的影响。

论文没有展示上述槽级编解码测试、布局样例或逐槽参考检查，因此应写“未在该论文展示”，不能直接写“FlexTHLink 不支持”。同时，68B flit-size abstraction 也不能自动理解成已经实现 THLink 1.x/2.0 每一 bit 的真实线格式。

### 2.3 已有实验覆盖与不能重复包装的结论

F §IV-A（PDF 7 页）验证 ACK/replay 正确释放、错误恢复无重复完成、credit/occupancy 上界、DRAM wrapper 与 native DRAMSim3 的服务一致性，以及独立 offline oracle 对 FIFO/RR/WRR 选择顺序的检查。其 ROI trace、switch queue 与 DRAM queue 分开扫描，都是可借鉴的方法。

F §IV-B（PDF 8 页）比较 FlexTHLink-fixed 与保留 FLIT/flow-control 状态的模型。这个内部消融已经说明抽象链路状态会改变应用执行时间。因此，“首次发现固定延迟模型会漏掉排队/FLIT 影响”“首次扫描队列、仲裁、CFT 或 replay 对 P99 的影响”均不成立。

## 3. Xerxes 的可比范围与边界

X §3.2–3.4（PDF 6–7 页）给出图拓扑、shortest-path-based routing、PBR switch forwarding tables 和独立双向带宽分配。它支持非树拓扑、主机/加速器作为 requester，并非只支持单主机直连。

X §3.5（PDF 7 页）实现设备侧 fully-associative snoop filter，每条目跟踪 cacheline state 和 owner list；权限冲突和 SF 容量替换会触发 BISnp，收齐 BIRsp 后清理条目，脏行写回对应 endpoint。§3.6（同页）通过 gem5 MemCtrl wrapper、Up/DownInterface 和 SLICC CohInterface 将设备 BI 关联到主机 cache hierarchy invalidation。故“PBR+DCOH/BI+gem5”本身不是可单独主张的新能力。

X §4（PDF 8–10 页）对已有 THLink2.0 实机的 idle latency、read/write mix peak bandwidth 和 loaded latency 做校准；对缺少可用硬件的 THLink3.1 PBR/DMC，则与理论逐跳/额外往返模型比较。需要分别称为硬件校准与理论验证。

X §5.2（PDF 12–13 页）已经研究 SF victim policies 与 InvBlk；§5.3（PDF 13–14 页）明确改变 read/write ratio 和 normalized header overhead，报告 bandwidth、bus utility、transmission efficiency。该实验的参数化 header/payload 成本不能等同于标准槽位合法打包，但也意味着“协议头开销与双向利用率影响性能”并不是新的泛化结论。

从该论文尚不能确认 Standard256B G/H/HS 的精确合法布局、多消息 co-packing、隐式 data/BE rollover、HBR↔PBR 槽级重打包。论文使用 packet/request 表述、bandwidth 和 header overhead 的事实，不能单独用来证明源码一定没有这些功能。作者在 PDF 18 页 artifact appendix 给出公开仓库与 evaluated snapshot `d0a5d0f`，未来源码比较应固定该版本。

## 4. THLink-DMSim 的可比范围与边界

D §III-B–C（PDF 4–6 页）在 gem5 内将 ReadReq/WriteReq 转成 M2SReq/M2SRwD、再将 S2MDRS/S2MNDR 转回响应；bridge 和 device 有有限 Req/Rsp FIFO、协议处理时间、地址转换和后端接口。交换机通过扩展 Bridge 支持 THLink2.0 single-level switching。论文报告 full-system 软件栈和硅硬件校准，不能将当前项目“有 Linux 驱动并跑真实应用”视为首次。

D §V-D（PDF 10 页）明确说明 request 发送前需有 receiver request queue credits，且需要响应的请求应预留 response queue 空间以避免死锁。并用 response queue 耗尽→上游 backpressure→LLC MSHR 耗尽解释应用吞吐下降。因此“它完全没有 credit/backpressure，只有固定延迟”不符合该版本原文。

该版本论文没有展示精确 G/H/HS slot 编解码、HBR/PBR repacking 或跨主机同一物理行的 BI 共享过程；这属于可比范围边界，不是否认其有限队列、动态排队和硬件验证。

## 5. 对比维度应怎样写

下表的“未展示”严格按本次论文证据，不表示经过源码审计后确认不存在。

| 维度 | FlexTHLink | Xerxes | THLink-DMSim v7 | 当前项目/计划应如何定位 |
|---|---|---|---|---|
| Full-system/真实软件 | 独立 Linux 多主机，单 gem5 进程 | gem5 集成与 standalone/trace 区分 | gem5 full-system、驱动及硅验证 | 已有工作，不作为单独创新 |
| 有限队列/反压/仲裁 | 实质建模，含 Garnet VC | 可配置 requester/fabric 与双向带宽 | FIFO、request credits、response reservation | 必须做，但属于可信模型基础 |
| THLink 链路 retry | ACK/NAK、CFT、replay 等实质建模 | 不能从所读段落确认完整性 | 不能从所读段落确认 ACK/NAK/replay 完整性 | 未实现时不得声称超越该项 |
| PBR fabric | 所读模型主要强调多主机 switch | 明确实现 PBR/任意图拓扑 | 论文交换范围为 THLink2.0 单层 | 路由本身非首次 |
| 设备 BI/共享 | 多主机后端 disjoint partitions；非同一物理行共享证据 | SF、owner tracking、BI、脏写回、CohInterface | 未展示多主机同一行 BI | 可研究，但不能声称首次 DCOH 模拟 |
| 标准256B G/H/HS精确合法slot | 68B抽象；未展示该项 | 未展示该项 | 未展示该项 | 待实现和验证的潜在区分维度 |
| 多消息同FLIT、隐式data/BE、rollover | 未展示 | 未展示 | 未展示 | 需要独立正确性证据及消融 |
| HBR↔PBR拆分/合并对实际FLIT数的影响 | 未展示 | 未展示精确slot级过程 | 未展示 | 需要在相同事务流上隔离因果 |

当前项目已有结果若采用“一条语义消息占一个 256B FLIT”，只能说明该模型的事务/一致性/排队行为。它既不能计为合法多消息打包研究结果，也不能用 256B 常数覆盖 wire protocol 的全部开销后声称 pin-level 周期精度。

## 6. 四个有区分度、可证伪的研究主张

以下为待验证研究假设，不是已经成立的首创声明。对照必须保持相同 transaction trace、地址、路由、后端和服务预算；否则无法把差异归因于 slot 模型。

### 主张 A：合法槽位打包产生不能由固定每事务字节数表达的性能变化

研究问题：请求类型混合、合法短槽条件和当前可用槽位，会使每事务线速成本呈离散变化；一消息一FLIT或固定平均包大小是否改变瓶颈点及策略排序？

实验：同一事务流分别运行粗粒度语义消息模型与合法槽位模型；改变 Req/DRS/RwD/BI 消息混合、负载强度和可合法短槽比例。先使用无错误链路与相同后端，隔离 ACK/replay 的混入。

证据：逐 FLIT 布局、header/data/BE/空槽数、有效数据字节/线速字节、FLIT/message、吞吐、事务延迟分布、各级等待。至少展示一个粗模型预测成立、精确模型不成立或排序改变的条件；若只有同方向常数缩放，研究贡献会较弱。

### 主张 B：HBR↔PBR边缘重打包与出口离散化改变fabric线速需求

研究问题：相同事务数在入口合包后，因为目标出口、PBR字段和合法槽型变化，在后续 hop 需要多少 FLIT；目的地局部性是否改变链路/仲裁瓶颈？

实验：固定 host offered load 与每设备后端服务，改变一个/两个/多个目标、同端口相邻请求概率、直接设备出口与 FPort 路径，以及入口/出口 pack wait。若协议允许共享一个出站 FLIT 的条件不同，严格依标准筛选，不能先假设“同下一跳即可任意合包”。

证据：每一 hop 的 txn/slot/FLIT 守恒关系、拆分/合并数量、空槽、egress queue wait、path latency；与相同路由但不做精确重打包的内部模型比较。该主张区别于仅增加每跳固定延迟的拓扑扫描。

### 主张 C：隐式数据/BE和rollover是正确性与反压时序共同约束

研究问题：没有 wire transaction ID 的纯数据槽，依赖先前 header 和合法顺序；在消息跨 FLIT、多个数据头、BE、端口仲裁和有限 buffer 下，哪些实现会错误关联或破坏进度，正确实现付出多少缓冲与等待？

实验：独立参考状态机与被测 codec 对相同合法事务流执行 encode/decode；设置边界剩余槽、连续数据消息、MemWrPtl/BE、合法 rollover、暂停恢复和相互竞争出口。随机测试只能从合法生成器出发，非法流作为单独拒绝测试。内部可以给数据片增加私有 message UID 以便搬运和断言，但禁止依赖额外 wire 字段让接收端“猜”出关联。

证据：decode(encode(messages))语义等价、数据/BE/Tag不串线、无重复完成/丢失、buffer有界、可用credit不透支、合法调度下最终进度；报告最小失败轨迹与状态快照。正确性测试是后续性能结果可解释的前提，不能只把测试数量写成性能创新。

### 主张 D：满足协议约束的packing与仲裁策略会在BI尾延迟和线速效率间形成冲突

研究问题：合包等待可能减少线速 FLIT，却延缓一致性闭环；数据/完成/BI 消息的依赖又限制可选调度。何时降低平均线速成本反而放大共享通信 tail latency？

实验：先建立正确基线，再比较立即发送、有限 pack wait、有限批量及允许的 class arbitration；同物理路径分别运行私有 pool、共享只读、ownership ping-pong、clean/dirty BI 和共享小包通信。保持 coherence policy、同一 CPU trace 与后端不变，使用足量样本研究 P99。

证据：FLIT减少量、pack wait、BI completion latency、dirty-writeback dependency、事务/应用尾延迟和公平性。必须把 pack wait 与 FlexTHLink 的 CFT 区分：前者决定业务 FLIT 何时封包，后者用于 ACK/NAK 控制反馈超时，不是同一个参数。

## 7. 实施与论文证据的优先顺序

1. 固定 THLink 版本与支持子集，明确256B/68B、HBR/PBR、共享模式、字段和槽位表；建立可追溯的 feature matrix。第一版可限定256B，但不可写“完整支持所有THLink版本”。
2. 先完成可独立运行的 slot codec/reference checker。逐槽对象表示可以保留，但必须有实际有效位宽、合法布局、data/BE关联和rollover规则，不能只给事务对象新增 SlotFmt。
3. 增加每条链路可审计的 FLIT trace/counter，并与事务完成、信用和数据守恒相互核对。只有“256B×发送次数”的常数不能验证多事务合包。
4. 在单 host→switch→device 上验证 A/C，再扩展两出口与 HBR/PBR 的 B。多主机 BI 的 D 应建立在已验证的 DCOH 与主机 coherence adapter 上。
5. 最后接 Linux/gem5 应用做端到端价值论证，分别报告校准范围、仿真walltime与保守同步成本。内部 oracle、RTL/硬件对照、理论上界三类证据应分开命名。

当前可以将既有池化/共享实验保留为系统基线与回归测试；在新的精确 codec、packer、repacker 和 trace 通过上述验证以前，不应把旧结果重新标成精确 FLIT/slot 实验。

## 8. 不应使用的首创表述

- “首次全系统 THLink 模拟器”“首次多主机 THLink 模拟器”“首次 FLIT 级 THLink 模拟器”。
- “首次建模队列、credit、backpressure、仲裁或发现粗模型会漏掉性能现象”。
- “首次 PBR fabric / DCOH / BI / SF victim policy / read-write mix 与协议头开销分析”。
- “FlexTHLink 没有真正的 FLIT”“Xerxes 只是固定延迟”“DMSim 完全没有信用控制”。
- “实现更多标准细节，因此必然达到顶会标准”。论文仍需证明这些细节对研究结论有实质影响，并给出可信验证及可复现 artifact。

可采用更精确的表述：“面向某一固定 THLink 版本与 Type3 子集，构建可验证的合法槽位打包、隐式数据关联和 HBR/PBR 重打包模型，量化粗粒度抽象在特定工作负载下的误差及策略排序变化。”是否足以构成新的论文贡献，需由更广的相关工作调查、实现和实验结果共同决定。
