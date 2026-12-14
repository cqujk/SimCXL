# FLIT 打包与硬件资源的耦合：第三轮论文实验

日期：2026-12-10。对象：静态两主机、两交换机、两台 Type3 的实际 gem5/SimBricks 六进程模型。

**本轮最有价值的结果：相同的请求序列、相同的前向 FLIT，设备响应资源的变化仍会改变返程 FLIT 数量；因此，设备资源与 Fabric 的有效传输成本存在耦合。** 本轮还隔离了信用窗口、设备请求队列、响应预留窗口和介质服务节奏，得到可复查的资源瓶颈图。

这是指定微架构模型中的现象与设计证据；不是某款实机测量，也没有证明所有 THLink 实现都采取本模型的资源保留方式。

## 1. 本轮完成的工作和证据

最终模型共运行 **99 个配置**，另有此前二进制上的同配置独立运行 99 次。分析器逐项核对两次的读/写批次完成时间、实际 FLIT 数、信用不足调用次数和后端拒绝次数，结果完全一致。两次运行没有随机流量；重复一致性证明复现性，不代表统计置信区间或工作负载覆盖。

| 实验组 | 配置数 | 作用 | 最终数据目录 |
| --- | ---: | --- | --- |
| main | 44 | 信用 2/4/8/16/32/64、合包策略、设备容量/延迟/带宽扫描 | `output/experiments/THLink-flit-hardware-final-main-20261210` |
| isolation | 20 | 信用128排除阻塞；相同入口请求，区分请求队列与响应预留 | `output/experiments/THLink-flit-hardware-final-isolation-20261210` |
| media | 9 | 信用128、设备队列128，仅改变介质带宽及合包策略 | `output/experiments/THLink-flit-hardware-final-media-20261210` |
| cross | 20 | 信用 × 设备队列交叉扫描，另有两个粗模型对照 | `output/experiments/THLink-flit-hardware-final-cross-20261210` |
| n128 | 6 | 每主机请求数96→128，复核资源分配差异 | `output/experiments/THLink-flit-hardware-final-n128-20261210` |

另以最终二进制复跑 3 个 Classic CPU/Cache + DCOH 共享小包配置，见第8节。此前冒烟与调试数据保留在 `THLink-flit-resources-*`；论文取数统一使用 `THLink-flit-hardware-final-*`。

- 运行器：[`run_THLink_flit_resource_experiments.py`](../scripts/run_THLink_flit_resource_experiments.py)
- 分析器：[`analyze_THLink_flit_hardware_experiments.py`](../scripts/analyze_THLink_flit_hardware_experiments.py)
- 统一表格：[`measurements.csv`](../output/experiments/THLink-flit-hardware-analysis-20261210/measurements.csv)
- 因果审计、输入/前向布局哈希及重复核对：[`evidence.json`](../output/experiments/THLink-flit-hardware-analysis-20261210/evidence.json)
- 图片均同时提供 PNG/PDF/SVG：[`figures/THLink-flit-hardware-20261210`](figures/THLink-flit-hardware-20261210/)

最终 gem5 SHA256：`04adc5e2f03e5305d2bb507899dc4662c13262351f335ff2f7b78e6a0abc5aa6`。

## 2. 实验如何隔离因果

### 2.1 固定输入

每主机在2us同时提交96个64B写请求，近端/远端设备各一半；20us同时提交96个校验读，要求写已完成。每主机的地址集合和逐地址写入值在所有对照中一致。n128组改为每阶段128笔。

逐条检查实际接受tick恰好等于预定tick，所有case源侧request retry均为0；因此低信用造成的延迟发生在主机已经接受请求之后，没有把低信用引起的源侧降速混进对照。初始单次读、写后读校验和7ns响应接收反压检查仍执行。

本轮主矩阵是**无CPU的可控内存请求源**，用于隔离资源/打包因果；不是某个Linux应用的性能预测。共享CPU路径由独立回归检查。

### 2.2 将三个“容量”解耦

此前 `queue_depth` 同时控制主机pending和每类链路接收信用。本轮新增主机 `pending_limit`，默认0保持旧行为；实验显式配置128。主机普通读上限128，写可使用等量额外空间，上限256，保留原先避免写回阻塞的策略。

三个主要变量现在分别是：

| 变量 | 单位和意义 | 不应混同 |
| --- | --- | --- |
| Host `pending_limit` | 已接受、尚未完成的主机请求条目 | 不是链路信用 |
| Link `queue_depth` | Req/RwD/DRS/NDR/BISnp/BIRsp各类消息的接收条目/信用 | 不是FLIT个数，也不是字节数 |
| Native controller `req_size` / `rsp_size` | 请求暂存项 / 从接受请求起持有的响应预留项 | 不是同一种驻留时间的资源 |

配置验证同时读取运行后 `config.json`，确认实际实例化的信用、pending、控制器请求/响应容量、SimpleMemory延迟和带宽均匹配实验参数；不只相信命令行或结果标签。

新增统计包括每端口每类信用不足调用次数、RX占用峰值、packer消息队列峰值。`credit_blocked_attempts` 是失败调用计数，**不是阻塞周期或时长**；调用触发频率不同，不能把它当成可直接比较的等待时间。

### 2.3 固定链路与后端

- 每个实际256B FLIT序列化8ns，标称32GB/s/方向；传播10ns，交换机路由10ns。
- Standard256B语义槽模型：S0 H槽+14个G槽，多消息合法合包、隐式DATA/BE与跨FLIT续传状态；全消息存储转发。
- HBR端点链路、PBR交换机互联，四张静态映射表，按出口重新打包。
- Native ASIC Type3控制器两段协议处理各15ns，SimpleMemory默认访问延迟30ns、带宽12.8GiB/s。
- 带宽参数在gem5中转换为ps/byte；例如12.8GiB/s实例化为73ps/byte，64B占用约4.672ns，再与1GHz控制器事件对齐。图中的带宽标为配置值。
- `immediate` 表示无主动合包等待，serializer忙时新到消息仍可自然合包；`wait8`/`wait32`表示非满包最多等待8/32ns，满包提前发送。
- `legacy` 是一消息一256B的消融。它不是代表所有现有事务级模拟器的强基线，不能以击败它证明论文新颖性。

所有case检查：读数据正确，六类信用完整归还，链路两端消息/实际FLIT守恒，路由/LD覆盖，native后端没有绕过且请求响应配平，最终transport和后端排空。

## 3. 现象A：设备队列改变返程FLIT成本，前向输入可以完全相同

将信用设为128，不发生任何信用不足；对每种合包策略，审计器分别核对20个isolation case中的：

1. 设备入口请求的时间戳、地址、LD-ID、Tag、opcode等字段序列完全一致。
2. HostA/HostB及两个交换机前向端口的FLIT起始tick、槽格式、头部序列、跨FLIT续传状态完全一致。
3. 所有case的源地址→写入值集合一致，返回值通过逐笔校验。

因此，这组的差异可以从设备资源/服务时序解释，而无需借助“它发出了不同的源请求”。完整哈希在`evidence.json`。

即时发送、介质30ns/12.8GiB/s：

| 设备Req/Rsp容量（各自） | 读批次/ns | 全程hop-FLIT数¹ | 读阶段前向FLIT | 读阶段返程FLIT |
| --- | ---: | ---: | ---: | ---: |
| 2 / 2 | 3036 | 1189 | 60 | 480 |
| 8 / 8 | 908 | 957 | 60 | 364 |
| 64 / 64 | 656 | 815 | 60 | 293 |

¹全程含初始读、写阶段、读阶段，逐跳相加；同一FLIT在不同链路的传输分别计数。后两列只算正式读阶段，避免把forward减少误归到return。

2→64时，**读返程FLIT减少38.96%**，不是消息数减少。若固定按消息类别、路径给每消息分配常量传输成本，相同消息计数将给出相同成本，无法直接得到这里的变化；能够利用到达节奏和打包状态的更强抽象模型仍可能预测它，不能声称所有事务级模型都必然失败。

实际远端设备一段链路上，96个DRS分别占96、72、57个FLIT。小队列使数据响应接近“一条响应占一包”；大队列下serializer忙期间有新响应积累，一个FLIT可装多条响应头及其数据。

![设备完成节奏与FLIT](figures/THLink-flit-hardware-20261210/response-cadence.png)

轨迹例子，时间以远端首个读结果就绪为0：

- Req/Rsp=2：结果依次在0、5、60、65、120、125ns……就绪，相邻间隔主要为5ns/55ns。
- Req/Rsp=64：0、5、10、15、19、24、29、33ns……，相邻间隔主要为4/5ns。
- 第一个结果触发8ns序列化；第二个结果在5ns到达，但当前包已经封好。小窗口随后长时间没有第三个结果；大窗口在后续包发送期间持续积累结果，后续包能合装。

这给出一个可写进论文的具体解释：**后端资源不仅决定服务速度，还改变Fabric有效传输成本；成本变化由完成间隔与FLIT封包边界的相对关系产生。** 尚不能据此定量预测能耗，因为没有SerDes、时钟门控或能量模型。

## 4. 现象B：请求队列与响应预留不能按相同条目数互换

信用128、介质30ns/12.8GiB/s，单独改变控制器两类容量：

| Req / Rsp | 即时发送读批次/ns | wait32读批次/ns | 即时发送读返程FLIT |
| --- | ---: | ---: | ---: |
| 2 / 64 | 918 | 966 | 417 |
| 64 / 2 | 3036 | 3124 | 480 |
| 8 / 64 | 656 | 748 | 293 |
| 64 / 8 | 908 | 989 | 364 |

第一对均为66项，第二对均为72项。条目数相同不表示物理面积、数据存储或功耗相同；这里证明的是资源功能不可互换，尚未做同面积DSE。

![请求和响应容量](figures/THLink-flit-hardware-20261210/request-response-budget.png)

在native控制器中，请求项在请求被介质接口接受后即可释放；响应预留从控制器接受请求起，一直持有到内存服务并返回响应。所以Rsp=2会限制在途服务数，即便Req=64也不能释放这个限制。

一个可检验的近似上界：

```text
单设备可持续完成率 ≤ min(
    介质服务率,
    响应预留数 / 平均预留驻留时间,
    其余协议/链路服务率
)

本模型无排队时预留驻留时间 ≈ 15ns + memory_latency + 15ns
```

Rsp=2、memory_latency=30ns，两个设备合计数据率上界约`2设备×2项×64B/60ns=4.267GB/s`；实际有限读批次为`12288B/3036ns=4.047GB/s`。改为120ns介质潜伏时间，上界1.707GB/s，实际1.670GB/s。差额包括链路/首尾开销；该近似没有拟合FLIT数。

以12.8GiB/s介质约每4.672ns接受64B估算，60ns预留驻留需要约13项才能接近满服务率；本组Rsp=8仍限制吞吐，Rsp=16/64的效果符合这一方向。此估算只用于解释指定pipeline，不能作为THLink规范要求的最小队列深度。

每主机128笔复核：Req2/Rsp64与Req64/Rsp2即时读批次为1164/3996ns；Req8/Rsp64与Req64/Rsp8为808/1148ns，差异没有随batch略增而消失。

**不要用重试次数单独判断瓶颈。** 例如信用32、Req/Rsp16与64的即时读批次同为656ns，但前者有662次设备后端请求拒绝，后者为0。重试可被流水重叠隐藏；真正的瓶颈需要服务间隔、关键路径和资源扫描共同确认。

## 5. 现象C：延迟收益耗尽后，信用仍可能减少FLIT；缺少设备容量时加信用则不加速

主机pending128固定，介质30ns/12.8GiB/s、设备Req/Rsp64：

| 每类信用 | 即时读批次/ns | wait32读批次/ns | 即时全程hop-FLIT | wait32全程hop-FLIT |
| --- | ---: | ---: | ---: | ---: |
| 2 | 4352 | 6040 | 1911 | 1154 |
| 4 | 2256 | 3119 | 1873 | 827 |
| 8 | 1232 | 1648 | 1689 | 613 |
| 16 | 752 | 975 | 1246 | 536 |
| 32 | 656 | 748 | 949 | 494 |
| 64 | 656 | 748 | 847 | 491 |

即时发送信用32→64：读批次不变，全程FLIT减少10.75%。这部分主要来自前向更集中的消息到达与合包机会；不能把全程节省都归于读返程，后者仍为293。

反过来，信用2时wait32比即时少39.61%全程FLIT，读批次却慢38.79%。信用较小会限制packer能看见的消息集合；主动等待又进入信用循环，产生比单个32ns更大的批次惩罚。当前数据不支持“有限等待在本组吞吐上优于即时”的结论。

![信用拐点](figures/THLink-flit-hardware-20261210/credit-knee.png)

信用与设备Req/Rsp交叉扫描，即时读批次：

| Req/Rsp各容量 \ 每类信用 | 8 | 16 | 32 | 64 |
| --- | ---: | ---: | ---: | ---: |
| 2 | 3036 | 3036 | 3036 | 3036 |
| 8 | 1232 | 908 | 908 | 908 |
| 16 | 1232 | 752 | 656 | 656 |
| 64 | 1232 | 752 | 656 | 656 |

小设备窗口使增加链路信用无法加速；设备窗口扩展后，信用又成为限制。**优化目标应是资源组合及FLIT开销/尾延迟约束，而非一个全局“越大越好”的队列深度。**

![交叉资源面](figures/THLink-flit-hardware-20261210/resource-surface.png)

当前只扫描了所有端口相同的每类信用，尚未研究逐端口/逐类信用不对称分配；那会是下一步机制实验。

## 6. 现象D：更快的介质也能降低线路FLIT成本

信用128、Req/Rsp128，无链路信用不足、无设备后端请求拒绝；固定介质访问潜伏30ns，仅改变SimpleMemory吞吐参数：

| 配置介质带宽/GiB/s | 即时读批次/ns | 即时全程hop-FLIT | 即时读返程FLIT | 一消息一FLIT读批次/ns |
| --- | ---: | ---: | ---: | ---: |
| 3.2 | 1978 | 1025 | 398 | 1986 |
| 12.8 | 656 | 815 | 293 | 976 |
| 51.2 | 448 | 573 | 166 | 976 |

![介质与打包](figures/THLink-flit-hardware-20261210/media-packetization.png)

12.8→51.2GiB/s，精细FLIT模型仍表现出读批次656→448ns和返程FLIT293→166；粗消融则卡在976ns。它将稀疏控制消息和数据返回都按一消息一256B收费，提前制造链路瓶颈；因而可能过早得出“再加快内存没有收益”的设计结论。

这是**抽象改变资源设计结论**的演示，不是击败现有论文模型的证据。需要继续与按训练负载校准、含有限队列并可利用消息到达时序的强基线比较，特别是检查其能否跨设备配置预测这条曲线。

## 7. 与相关工作的关系和论文定位

本轮复用并复核的原论文来源与段落见[`THLink-flit-related-work.md`](THLink-flit-related-work.md)：

- FlexTHLink §IV/§IV-E已研究credit/队列、DRAM侧排队与多主机DSE，不能把“有瓶颈转移、扫描队列”当首次。
- THLink-DMSim v7 §V-D已用响应预留不足、反压与MSHR耗尽解释应用吞吐问题，不能把“响应空间重要”当首次。
- Xerxes已研究PBR、设备BI/SF和消息头开销，不能把“共享一致性和带宽有关”当首次。

本轮更具体、可以继续争取的主张是：

> **在相同的设备入口请求与前向FLIT轨迹下，响应预留/后端服务节奏会改变标准槽位打包形成的返程FLIT成本；这使缓冲和介质优化的收益依赖精细打包状态。**

支持这个主张的证据链：相同输入哈希 → 零信用阻塞 → 预留驻留/完成间隔 → 真实槽占用/输出FLIT → Fabric开销与完成时间。下一步应扩大事务混合和实际应用覆盖，并验证一个资源/时序感知机制是否能改善Pareto前沿，而非继续累积“某参数增大更快”的曲线。

## 8. 回归、边界和仍需补充的能力

最终二进制的3组实际Classic共享64B小包通信回归（64轮，8轮warmup）：

| 合包等待放置 | RTT/ns | hop-FLIT/轮 |
| --- | ---: | ---: |
| 全部即时 | 3370.406 | 84.094 |
| 所有节点32ns | 5866.406 | 78.094 |
| 只在两主机32ns | 3786.406 | 78.094 |

与前轮一致。原始结果：`output/experiments/THLink-flit-hardware-final-shared-20261210`。它验证新增资源参数默认行为没有改变已有共享关键路径，**不把这3组算作设备资源对真实共享应用的完整扫描**。

此外，默认pending回退路径的六进程池化反压回归通过（n24、信用8、packed即时，370 hop-FLIT）；56项配置回归、C++ FLIT布局/roundtrip/rollover/滚动速率/拒绝检查通过；最终源码构建通过，`git diff --check`通过。

限制与对结论的影响：

1. Standard256B语义槽模型，无逐bit完整编码、CRC/FEC/replay、真实PHY训练/能量。不能宣称实机逐周期精确复刻。
2. 信用按六类语义消息条目记录，独立IPC credit返回不收取精确CRD wire成本；硬件实现的信用单位/驻留策略需要单独校准。
3. 本模型设备接收信用持有到操作响应移交TX路径、`finishOperation`释放；不是规范强制所有真实设备必须如此。
4. 交换机全消息存储转发，没有crossbar吞吐限制或cut-through。当前资源面不能用于评价crossbar/VOQ结构优劣。
5. 本轮新资源矩阵采用SimpleMemory以隔离服务节奏，未以DDR bank/row/读写翻转或实机重复校准；需要另补真实应用与DDR负载验证。
6. 共享读仍采用保守独占策略，Ruby尚未集成，多主机同时保留S副本未覆盖；DCOH目录无有限容量替换模型。因此尚不能据这些结果评价读共享缩放、目录溢出或完整snoop风暴。
7. 所有矩阵是有限batch且每类信用统一配置。不能将656ns等批次数值直接解释为任意持续应用的稳态吞吐或最优资源点。
8. 只保留“FLIT更少”和“假设每次传输能量相近时可能降低动态传输成本”的假设，没有功耗测量，不报告节能百分比。

## 9. 复现

从仓库根目录执行；输出目录必须不存在，避免覆盖旧结果。逐个matrix运行也可，不必并行。

```bash
JOBS=2 bash scripts/build_simbricks.sh
python3 scripts/run_THLink_flit_resource_experiments.py --matrix main --output output/experiments/reproduce-main-20261210
python3 scripts/run_THLink_flit_resource_experiments.py --matrix isolation --output output/experiments/reproduce-isolation-20261210
python3 scripts/run_THLink_flit_resource_experiments.py --matrix media --output output/experiments/reproduce-media-20261210
python3 scripts/run_THLink_flit_resource_experiments.py --matrix cross --output output/experiments/reproduce-cross-20261210
python3 scripts/run_THLink_flit_resource_experiments.py --matrix isolation --transactions 128 --cases isolated-c128-req2-rsp64-immediate,isolated-c128-req64-rsp2-immediate,isolated-c128-req8-rsp64-immediate,isolated-c128-req64-rsp8-immediate,isolated-c128-req2-rsp64-wait32,isolated-c128-req64-rsp2-wait32 --output output/experiments/reproduce-n128-20261210
/tmp/THLink-flit-calibration-venv/bin/python scripts/analyze_THLink_flit_hardware_experiments.py --prefix reproduce --figures doc/figures/reproduce-hardware
```

分析命令默认核对本轮固定最终目录及此前重复，生成5张图和统一证据表。`--prefix`选择同样命名约定的另一组完整目录；`--figures`选择图输出路径。分析环境需要matplotlib和numpy，原始gem5运行不需要它们。

首轮isolation的CSV导出曾因可选列未纳入fieldnames失败，20个模拟结果本身均完成且校验通过；已在保留原数据的条件下修复导出，记录于该旧目录`aggregation-recovery.json`。最终全矩阵均在修复后从新目录完整运行，无此恢复步骤。
