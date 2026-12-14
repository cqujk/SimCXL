# THLink 论文实验调研与当前模拟器的可执行映射

调研日期：2026-12-10。这里的目标是借鉴研究问题、控制变量和证据结构，不是宣称复现论文的硬件性能或模拟精度。阅读证据分为四篇原论文 PDF 和一套作者原始共享实验 artifact；后者没有取得论文全文，单独标注，不能当成已经阅读原文图表。

源文件及 SHA256：`../papers/THLink-experiments-20261210/source-manifest.json`（从项目根目录看）；本仓库外的绝对目录为 `/home/jiake/project/papers/THLink-experiments-20261210`。所有 PDF 版本固定，不将同名软件仓库的更新功能倒推成旧论文能力。

## 1. FlexTHLink：把队列瓶颈和主机竞争分别归因

**论文**：SeongJae Eom 等，*FlexTHLink: A Full-System Framework for Flit-Level THLink Controller DSE in Multi-Host Systems*。附带作者稿首页注明 accepted for IEEE TCAD，2026，DOI [10.1109/TCAD.2026.3738028](https://doi.org/10.1109/TCAD.2026.3738028)。已读附件全文中的实验设置及评估，特别是 Table II、§IV-A–E、Figures 9–18、Table IV。

- **平台**：gem5 v23.0.0.1、Linux 6.7.3、X86 O3CPU；默认两级缓存；主机 DDR5-4400 3GB，THLink 后端 DDR4-2400 8GB。Table II 给出 Switch Queue 12/16/24/32、DRAM Queue 4/8/16/24/32、replay buffer 16/32/64、CFT 50/100/500/1000ns。每个参数都属于作者选定模型，不能拿来当标准规定。
- **校准与基线**：Fig.9 的外部路径测试对照 THLink-DMSim/ASIC 文献的 STREAM、LMbench；Fig.10 比较 THLink-DMSim、FlexTHLink-fixed、FlexTHLink。后两者保持相同 timing transport/DRAMSim3，只抽象或保留控制器链路状态；这是比跨模拟器简单比较更可解释的内部对照。
- **工作负载和指标**：Ligra 图算法运行时间及带宽；Redis GET/SET 的 P99；YCSB A/B/C 吞吐和 P99；TPC-H/TPC-DS 的错误敏感性；两/四主机 victim-aggressor（YCSB-C 与 STREAM）及确定性 trace。保留 replay、switch residence、DRAM admission 等内部量。
- **最值得复用的设计**：§IV-A 独立改变交换队列与后端队列以寻找瓶颈迁移；§IV-E 固定 victim 请求负载后再加入 aggressor；Fig.17/18 区分应用 P99 和事务 P99。
- **重要限制**：论文多主机使用不同主机到共享 Type 3 后端的 **disjoint partitions**，因此其“多主机 pooling”实验不能用作本项目同一物理行 BI 共享的正确性来源。原文还明确指出单 client 无 aggressor 与四线程 victim 的巨大 P99 差不能全部归因于跨主机硬件干扰。
- **本项目可做**：P3 私有 LD 竞争；P4 队列深度、链路时延、序列化扫描；单独报告端到端与各级排队时间。暂不可做 CFT、ACK/NAK、replay/error rate DSE，因为当前没有对应细粒度机制。

## 2. Xerxes：空载、满载、负载曲线与应用分开评估

**论文**：Yuda An 等，*Xerxes: Extensive Exploration of Scalable Hardware Systems with THLink-Based Simulation Framework*，USENIX FAST 2026。已读[官方论文](https://www.usenix.org/system/files/fast26-an.pdf) §4 和后续拓扑评估，特别是 Figures 6–8、Table 3。官方页面：[FAST26 presentation](https://www.usenix.org/conference/fast26/presentation/an)。

- **硬件参照**：双 socket 服务器及 Montage THLink 2.0 expander，四条 DDR5-4800 DIMM；作者解释因连接安排，每 socket 可用的链路相当于 PCIe 5.0 x8。模拟端用 requester、bus、四个 memory endpoint，后端 DRAMSim3。
- **三个微基准指标**：Fig.6 空载访问延迟和不同读写比的峰值带宽；Fig.7 不同 background request intensity 下的平均 loaded latency。硬件用 Intel MLC，模拟端直接注入内存请求，调 request queue size 和 issuing delay；有独立预热。
- **比较对象**：本地 DDR、remote NUMA、真实 THLink、MESS、THLinkMemSim、gem5-garnet 等。部分行为模型输入直接来自真实硬件曲线，是校准后的比较，不是所有模型完全无校准预测。
- **PBR/BI 验证**：因为缺 THLink3.1硬件，逐跳 PBR 路径和 BI 额外往返用理论分解验证。该验证不能称为对真实 PBR 硬件的校准。对有脏数据的 Type 3 主机 BI，本项目还需计入 MemWr/Cmp 等依赖，不能只套一个 BISnp/BIRsp 常数。
- **应用**：SPEC CPU2017 gcc/mcf；standalone 先用 Intel PIN trace 并经模拟 cache 过滤，gem5 集成模式执行 SE 程序。两种路径单列，不将 trace 注入性能冒充 CPU 应用吞吐。
- **本项目可做**：P1 local/near/far 依赖读取，P4 同一消息路径逐跳延迟分解；将 CPU 程序端到端分数和合成 request intensity 扫描分开。现在的 TimingSimpleCPU 并行度低，不能以其单核 STREAM 结果宣称链路饱和峰值。

## 3. THLink-DMSim：缓存容量扫描与本地归一化基线

**论文**：Yanjing Wang 等，*THLink-DMSim: A Full-System THLink Disaggregated Memory Simulator With Comprehensive Silicon Validation*，IEEE TCAD，DOI [10.1109/TCAD.2025.3607145](https://doi.org/10.1109/TCAD.2025.3607145)。此次固定阅读 [arXiv v7](https://arxiv.org/pdf/2411.02282v7)，PDF 标注 2026-01-11；不混用2024年v1的实验段落。实验方法见 §IV、Tables I–III、Figures 9–10。

- **平台与基线**：实机 Xeon Platinum 8468V；比较 local DDR-L、remote DDR-R、THLink FPGA、THLink ASIC；gem5 v23.1 full-system X86O3CPU，修改的Linux5.4.49，模拟48核。作者实机与模拟缓存、内存配置有明确表格，并对参数进行实测校准。
- **延迟**：LMbench lat_mem_rd 以工作集大小和 stride 扫描缓存/主存层级，最终工作集2048MB、stride64B；硬件 BIOS 禁用预取。虽然论文称其为 random read，原 LMbench 的固定 stride 指针环和随机置换环仍应在本项目中分别命名。
- **带宽**：STREAM Copy/Scale/Add/Triad，data size1024MB，归一化到DDR-L。原文只写data size，不推断这是每数组还是三数组总和。
- **应用**：Redis-YCSB，以及后续容量/带宽相关案例。原文硬件/模拟误差是作者对其设备参数的校准结果，不能直接移植到本模型。
- **本项目可做**：P1 cache-resident→memory-resident 工作集扫描；P2 STREAM-derived 的四kernel并按local归一化，同时列出有效流量和实际THLink线路流量。现有工作集如果小于LLC，结果只能标缓存行为／pilot，不能称为远端带宽峰值。CPU、cache、预取及后端固定后再比较placement。

## 4. THLinkMemSim：拓扑与采样模型的性能验证方法

**论文**：Yiwei Yang 等，*THLinkMemSim: A pure software simulated THLink.mem for performance characterization*。此次固定阅读 [arXiv 2303.06153v2](https://arxiv.org/pdf/2303.06153v2)，版本日期2025-06-17；它是预印本版本。不能将2023首发年份或2026 HPDC另一题名的新修订论文与该v2实验混用。已读 §5、Figures6–9、Table2。

- **机制**：对未改应用进行采样/epoch延迟注入，建模latency、bandwidth、congestion和ROB影响；其运行速度/模拟开销与gem5并非同一fidelity层次。
- **验证**：可编程FPGA延迟，微基准包含 load/store × parallel/serial；对单pool、两级hierarchy、sharedswitch、complexmultipool作比较；应用包含SPEC mcf/wrf、图算法、数据库、vectorDB、llama.cpp。Fig.8还扫描PEBS sampling frequency，分析观察开销。
- **可借鉴**：把访存依赖（串行pointer chase）和并行流式负载分开；同时报告模拟虚拟时间与宿主墙钟速度；拓扑按相同工作负载比较。
- **谨慎之处**：该版本应用误差叙述有数值/措辞不一致，例如“wrf更准确”与所列误差不能直接相容；Table2也不足以复原所有硬件配置。因此此处仅提取实验方法，不照抄这些准确率数字，不以其延迟注入模型作为当前BI硬件状态机正确性的ground truth。
- **本项目可做**：P1/P2的serial与stream分组，P4拓扑/时延敏感性；未来另做仿真walltime与保守同步成本。当前没有PEBS/ROB抽象，不进行对应采样参数比较。

## 5. 多主机共享：作者原始 artifact 提供实验结构，不是已读全文的论文

**来源**：作者仓库 [dupeiran001/THLink-shm-bench](https://github.com/dupeiran001/cxl-shm-bench)，[Zenodo artifact DOI](https://doi.org/10.5281/zenodo.21753320)。README自述对应SC26论文 *Quantifying the Cost of Software-Managed Synchronization on Multi-Host THLink Memory*。此次实际读取的是作者顶层README、benchmark/README、benchmark/rtt/README、synchronization/README及reproduce脚本；未取得该论文正文，不将作者所标Fig/Table编号冒称为已检查论文图。

- **实机设置（作者artifact自述）**：最多四个Intel Xeon6787P主机，经XConn XC50256/H3 Falcon内存服务器共享THLink Type3模块。共享工作负载使用四模块512GB窗口；带宽特定曲线需要八模块。作者说明当前artifact硬件仅四模块，八模块点不能在该配置直接重现。
- **微基准结构**：local DRAM/local THLink/remote THLink；读缺失、clean flush、store+flush；共享DAX publish/observe RTT。工具参数有iter、offset、clwb。benchmark/README明确 RTT→TableII、RDMA comparison→TableIII；顶层摘要的笼统对应不可覆盖更具体runbook。
- **同步负载**：LFM、Peterson、Bakery、centralized及仅单host的spin对照；控制host数、每host线程、锁数、持有时间、间隔；输出avg/p50/p95/p99 acquire/unlock、重试、polling、总时长和互斥错误计数。centralized每个channel把request/grant/release/release-ack各放独立cacheline。
- **重复性**：reproduce脚本默认RUNS=3；保存raw测量和variance，并保留paper_baseline。复现要求原设备、kernel/build配置，不能在本模型上直接宣称重现其hardware分数。
- **与本项目最重要的区别**：该artifact明确研究 **non-coherent跨主机内存上的软件flush同步**；我们当前是BI硬件一致性共享且保守独占读取。可以借鉴payload、往返、同步字段布局、host数和重复统计，不能把“软件flush成本”数字与本项目BI结果当同机制横比。
- **本项目可做**：S1共享消息payload与round-trip；S2 seq/ack是否共行和payload是否隔离带来的BI/回写放大；S3 queue与链路参数敏感性。锁原语、cross-host locked RMW、GAPBS、PARSEC多线程和RDMA比较需补支持或外部基线，当前不硬跑。

## 可立即执行的实验映射

| 研究问题 | 变量 | 固定条件与baseline | 首选指标 | 来源抓手 | 当前边界 |
|---|---|---|---|---|---|
| 远端路径是否可解释 | local/near/far；cache内/外工作集 | 同CPU/cache/后端/种子；local基线 | ns/dependent load、cache miss、设备请求 | DMSim Fig9；Xerxes PBR理论路径 | 程序成本，不是器件pin延迟 |
| 流式性能受什么限制 | Copy/Scale/Add/Triad | 同数组大小；local归一化 | useful MB/s、实际FLIT字节、backend读写 | DMSim Fig10；FlexTHLink Fig9 | STREAM-derived，不是官方成绩；一消息一FLIT |
| 私有pool是否仍有性能干扰 | A alone vs A+B独立LD | 相同victim负载/地址局部性 | victim延迟、aggregate吞吐、queuewait | FlexTHLink §IV-E | 私有容量隔离不代表带宽隔离 |
| 额外交换跳如何放大开销 | link/route/send latency | 仅改一个参数 | 请求完成延迟及分解 | Xerxes §4 | 不可称校准误差 |
| 小包共享通信如何摊销 | 8/64/256/1024/4096B payload | 相同release/acquire协议、轮数、placement | RTT、effective MB/s、BI/message、dirtyWB/message | shared作者artifact RTT | 保守X策略会增加BI |
| 伪共享是否造成协议放大 | seq/ack同一行 vs 独立行 | 保持逻辑通信和payload相同 | RTT、BI/round、WB/round、reprobe | artifact分行协议布局＋本项目机制推导 | 是新实验假设，不能说论文已验证BI伪共享 |
| credit/排队改变什么 | depth1/2/4/8 | 相同payload/link/rounds | RTT/吞吐、linewait、BI/reprobe | FlexTHLink queue隔离；Xerxes loadedlat | CPU发射瓶颈需同时检查 |

## 统计与结论规则

1. 同一case多次运行明确重复次数、warmup与计时区间；虚拟结果稳定时报告范围/重复性，而不是把墙钟抖动当性能误差条。
2. 每条结果都保存source/binary hash、拓扑、模型参数、CPU/cache、commands、guest/SE校验、ROI ticks、实际message/credit/backend计数与停止证据。
3. RTT是往返时间，不能无说明除2冒充单向延迟；有发布/观察/校验时应说明包含的程序工作。
4. 轮数很少时只报告均值和逐样本，不用几十个样本宣称稳定P99。tail研究应增加采样量并单列热身。
5. 失败case单列，不能用部分打印结果参与性能汇总；计数0的机制不记为覆盖。
6. 数据支持的结论限定为当前保守X策略和一消息一256B语义FLIT，不能推断最优S共享、精确packing、CRC/FEC/replay或商业交换机性能。
