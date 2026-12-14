# 静态THLink/PBR模拟器扩展性与经典拓扑正确性

日期：2026-12-10。实验在当前机器真实运行gem5/SimBricks多进程，每台主机、交换机和Type3设备各一个进程；不是Python离线网络估算。

**已完成：经典图拓扑逐事务检查、真实CPU共享/BI检查、扩大系统规模的时间/内存测量，以及5×5 mesh、66进程的压力验证。最大规模16主机、25交换机、25设备，覆盖400条主机—设备路径。** 目前扩展规模后内存增长可控，但超过本机32个逻辑CPU后，保守同步和线程调度的运行开销明显上升。

## 1. 代码与实验产物

| 内容 | 入口 |
| --- | --- |
| 六类图、mesh和四张静态表生成器 | [`THLink_topology_factory.py`](../configs/simbricks/THLink_topology_factory.py) |
| 多目标源、启动屏障、进程CPU测量 | [`THLink_topology_node.py`](../configs/simbricks/THLink_topology_node.py) |
| 池化正确性/资源扩展性运行器 | [`run_THLink_topology_experiments.py`](../scripts/run_THLink_topology_experiments.py) |
| Classic CPU共享通信运行器与BI字段审计 | [`run_THLink_topology_shared_experiments.py`](../scripts/run_THLink_topology_shared_experiments.py) |
| 汇总、负例与绘图 | [`analyze_THLink_topology_experiments.py`](../scripts/analyze_THLink_topology_experiments.py) |
| 新增8项图拓扑配置检查 | [`test_THLink_topology_factory.py`](../tests/simbricks/test_THLink_topology_factory.py) |
| 完整证据、CSV和结果表 | [`THLink-topology-analysis-20261210`](../output/experiments/THLink-topology-analysis-20261210/) |
| 4张图，PNG/PDF/SVG各一份 | [`figures/THLink-topology-20261210`](figures/THLink-topology-20261210/) |

最终二进制SHA256：`ea795f4e4cc5544d694108cde870b33225fe092068a36a3ebbb46c68bd3ddd3a`。

各组均记录启动/结束的二进制与源码哈希、源码快照、具体拓扑、四张表、命令、各进程配置/统计、运行结果。性能组还记录采样内存。最终各组二进制与生产模型源文件相同；运行器先后增加stress/large-correctness case，各组保留实际使用版本。

## 2. 经典拓扑和路由的关系

![经典拓扑](figures/THLink-topology-20261210/classic-topologies.png)

物理网络有环不代表配置不可用；需要避免实际转发路径环和有限缓冲下的通道依赖环。这两种环不同于Unix socket启动监听的依赖环，实验分别检查。

| 物理拓扑 | 交换机数 | 主机数 / 设备数 | 路由策略 |
| --- | ---: | --- | --- |
| 链 | 4 | 4 / 4 | up/down |
| 环 | 4 | 4 / 4 | up/down |
| 星形 | 5 | 5 / 5 | up/down |
| 二叉树 | 7 | 7 / 7 | up/down |
| 全互联 | 4 | 4 / 4 | up/down |
| 2×2 mesh | 4 | 4 / 4 | X后Y的维序路由 |
| 3×3 mesh | 9 | 9 / 9 | X后Y的维序路由 |
| 4×4 mesh | 16 | 16 / 16 | X后Y的维序路由 |
| 5×5 mesh | 25 | 16 / 25 | X后Y的维序路由 |

up/down按BFS层次和节点编号构成全序，路径仅允许若干up边后接若干down边，不允许down再up；在合法路径中选择确定性的最短路径。它不是所有拓扑上的无约束最短路或自适应路由。

mesh固定XY，正向和反向分别计算。因此某对主机/设备的请求可以走“先横后纵”，响应走另一条“先横后纵”的路径，**并不要求响应原路返回**；逐事务oracle独立核对两者。

这些策略生成PBR表项，没有把XY或up/down行为写进交换机。交换机依然仅执行用户约定的四张直接映射表，无VCS/vPPB、无动态FM、无ECMP。

所有Host Edge decoder直接给出最终设备DSP PID，FPort不改SPID/DPID；设备边缘通过SPID→LD-ID、返程通过(DSP,LD-ID)→主机PID转换。FPort的物理端口PID没有冒充最终设备DPID。

socket监听方向按节点编号单独配置成无环依赖，物理mesh/环保持完整，**没有删边把mesh偷偷变成树**。

## 3. 正确性如何验证

### 3.1 池化：逐事务、逐入口、逐字段

每台主机对所有设备的256MiB窗口轮询写入，再读回逐字节验证。相同HPA在不同主机下映射到不同LD的私有后端区域；额外case为各主机选择不同HPA，检验地址与接口身份没有混淆。

对普通拓扑运行信用深度1/立即发送与信用深度8/32ns合包两组。信用1制造实际背压；合包组触发合法多消息组合与隐式数据跨FLIT状态。额外3×3 mesh以8B部分写与64B完整写检查不同HPA。

逐事务oracle从源端操作索引推导Tag、目标窗口、读/写opcode和预期响应，再执行以下检查：

1. 用独立图算法生成正/反向路径，与配置编译器的路径核对；mesh同时核对Manhattan距离。
2. 对每个交换机、每个入口，逐项核对实际`wire_recv`的Tag、opcode、HBR/PBR格式、SPID、DPID、LD-ID、地址。
3. 对DSP→设备请求、设备→DSP响应、USP→主机响应核对边缘格式和字段转换；接收报文集合与预期集合严格一致，拒绝丢失、复制、误投或多走交换机。
4. 分别核对设备HPA→DPA及DPA+LD backing base→后端地址；不把LD内DPA和整个后端地址混为一谈。
5. 校验返回数据、每主机/设备LD计数、所有物理链路两端消息/FLIT守恒、六类信用归还、原native Type3请求/响应统计及排空。

最终20组检查了15452笔请求，实际产生2640个带跨FLIT续传状态的传输。包括最初16组经典拓扑的4892笔请求/300次续传，以及4组4×4/5×5 mesh的10560笔请求/2340次续传。最终计数由[`evidence.json`](../output/experiments/THLink-topology-analysis-20261210/evidence.json)统一生成。

大规模补充组为各主机配置不同HPA，每主机每阶段4×设备数笔操作，信用1/立即与信用8/32ns两种配置均通过。4×4有256条路径，5×5有400条路径，最大路径经过9个交换机；所有入口字段及后端地址均逐事务核对。补充组运行100us，以容纳较小信用带来的串行等待；最初尝试的10us时限未排空，失败日志保留于`THLink-topology-large-short-horizon-20261210`，未纳入通过计数。

未用运行墙钟顺序判断包在不同进程间的虚拟因果；同包的隐式数据关联仍由生产Decoder处理，返回值校验提供端到端证据。observer没有在纯DATA槽中添加Tag。

### 3.2 共享：真实CPU/缓存、DCOH、BI与脏写回

共8组：ring4、tree7、mesh4、mesh9，各运行信用1/即时与信用8/32ns合包。两台真实X86TimingSimpleCPU、Classic WB缓存，通过共享内存传64B消息，每组4轮warmup＋16轮正式测量；两台主机为同一共享后端使用**不同HPA、不同LD接口**，共享读写不执行软件cache flush。

验证范围包括：

- 程序逐轮检查payload、sequence/ack；CPU/cache drain与原native后端drain完成。
- DCOH所有BISnp都有BIRsp，BI在途数归零；主机实际cache snoop产生脏MemWr，不在BIRsp中携带数据。
- 对每条交换机消息，依据入口身份、四张表计算预期出口及HBR/PBR格式、SPID/DPID、LD-ID和BI-ID改写，与实际发送集合比较。
- NDR、DRS、BISnp/BIRsp、MemWr均实际经过交换机；每条物理链路消息/实际FLIT配平。
- mesh XY允许不同正/返程路径，BI以目标主机PID转发，BIRsp以原设备PID转发；共享运行也覆盖这两条独立路径。

| 拓扑 | 即时RTT/ns | 32ns合包RTT/ns | 每组设备BI发出/完成 | 每组主机脏写回 |
| --- | ---: | ---: | --- | ---: |
| ring4 | 3061.625 | 5147.625 | 120 / 120 | 61 |
| tree7 | 3453.625 | 5987.625 | 120 / 120 | 61 |
| mesh4 | 3453.625 | 5987.625 | 120 / 120 | 61 |
| mesh9 | 4237.625 | 7667.625 | 120 / 120 | 61 |

BI/脏写回计数覆盖整个程序含warmup与收尾，RTT只取正式16轮。它们不是同一个统计窗口。这里只用于正确性与依赖路径复核，未把不同路径长度和不同信用的数值当成纯拓扑性能优劣。

共享场景并非所有交换机都承载业务，有些交换机仅握手/同步；真实任意位置的全对全数据路径由池化case覆盖。共享仍是当前保守取X策略，**没有据此证明多主机同时保留S或Ruby协议正确性**。

### 3.3 实际发现并修复的限制

稀疏端点的ring/tree中，一些已连接交换机没有选中的业务路径，其DRT可能为空。编译器允许这种合法静态配置，但C++交换机此前无条件拒绝空DRT。本轮移除这个不必要的初始化限制：无业务交换机可以握手/同步；实际未知请求仍走已有错误响应路径。

8组CPU共享case验证修复生效，包含实际空DRT交换机。没有通过填入伪路由或删除物理交换机规避限制。

### 3.4 不合法配置的负例

运行分析器会生成并检查以下7个反例，均在启动前拒绝，详细理由保存到`evidence.json`：

1. 环上顺时针单向选路：各主机到设备的单条路径可无环，但合起来存在通道依赖环。
2. 在3×3 mesh中故意配置一个真实请求转发环。
3. 删除必要正向路由。
4. 删除必要返程路由。
5. 将请求导向错误设备DSP。
6. 两台主机使用同一DSP上的同一个LD接口。
7. 将socket监听配置成启动依赖环。

这是当前静态路由/模型信用策略下的结构性检查和实际流量验证，**不等于对所有可能THLink协议依赖进行形式化死锁证明**；也不支持“任意最短路总是安全”的结论。

## 4. 扩展性测量方法

### 4.1 机器和时序

- Intel Core i9-14900HX，WSL/Linux，32个逻辑CPU，约7.6GiB RAM；无cgroup CPU配额，测试进程允许CPU0–31。测量未绑核。
- 主机/交换机/设备各独立gem5进程；全局保守虚拟时间同步。
- Standard256B语义FLIT，序列化8ns，传播10ns，同步周期10ns，交换机路由10ns；每类信用8，pack立即发送；native ASIC Type3 + SimpleMemory30ns、12.8GiB/s。
- `m5.instantiate()`与所有链路握手完成后，各节点写ready；总控释放启动屏障。`simulation_wall_s`取最早节点simulate开始至最晚节点simulate结束的真实monotonic区间。
- `startup_wall_s`包含解释器启动、SimObject实例化和握手。总墙钟另计至所有节点退出，包含JSON输出/排空等；不强制其等于两个独立中位数相加。
- 统计`getrusage`进程CPU时间，报告CPU秒/真实秒；包括同步轮询/等待占用，不表示全部CPU时间都是有用事件处理。
- 每100ms采样各存活节点`smaps_rollup`，累计PSS和RSS。PSS分摊共享页；RSS会多次计算同一共享页，不应称为实际物理占用。采样峰值是下界，未计总控Python、OS和文件缓存。
- 性能case关闭逐包trace，正确性case开启trace，二者墙钟不可混用。各规模运行3次，图为中位数及min/max，不是置信区间。

### 4.2 三类规模实验

这些实验改变被模拟的物理系统，**不是把同一个固定系统分给更多线程后的经典并行strong/weak scaling**。脚本名中的strong/weak是工作量控制简称：

| 组 | 工作量 | 目的 |
| --- | --- | --- |
| `steady-strong` | 所有主机合计20736写＋20736校验读，各主机另1次初始读 | 固定总业务量，同时扩大网络 |
| `steady-weak` | 每主机1296写＋1296校验读，另1次初始读 | 固定每主机业务量，规模增大时总业务随之增加 |
| `sync-floor` | 每主机只向每设备各写/读一次，另1次初始读 | 少量流量完成后的长时间同步占用 |

全部运行1ms虚拟时间，规模为1/4/9/16交换机，每交换机一个主机和设备；对应3/12/27/48进程。源端pending64，普通读满64会背压；原写回保留空间仍存在。源端返回值、重试以及所有主机到所有设备路径均检查。

`sync-floor`有少量真实数据业务，不是严格零流量；它只是同步成本参照，不能从总墙钟直接相减得到精确事务处理成本。固定1ms结束也包含业务完成后的同步尾段，所以这里的事务/秒不能误称为饱和事件处理上限。

## 5. 扩展性实测

固定每主机1296写＋1296读，全部1ms虚拟时间，表中时间/PSS为3次中位数，仿真阶段不含启动：

| Mesh | H/S/D | 进程 | 路径数 | 启动/s | 仿真/s | 仿真min–max/s | 采样PSS/MiB |
| --- | --- | ---: | ---: | ---: | ---: | --- | ---: |
| 1×1 | 1/1/1 | 3 | 1 | 0.567 | 0.059 | 0.056–0.062 | 166.8 |
| 2×2 | 4/4/4 | 12 | 16 | 0.950 | 0.316 | 0.273–0.322 | 558.8 |
| 3×3 | 9/9/9 | 27 | 81 | 1.295 | 0.723 | 0.616–0.820 | 1258.5 |
| 4×4 | 16/16/16 | 48 | 256 | 1.905 | 3.120 | 2.963–4.152 | 2123.1 |

![运行时间与PSS](figures/THLink-topology-20261210/mesh-scalability.png)

固定总业务量组的3/12/27/48进程仿真耗时中位数分别为0.299/0.409/0.720/3.118s；少量流量同步组分别0.046/0.201/0.380/2.296s。

这里能观察到：

- 增大网络会增加同步连接/事件、进程数和平均路径长度。固定总业务量也不会保持同样的逐跳工作量，不能期待线性加速。
- 从27到48进程，实际平均CPU利用约27.4→31.4个逻辑CPU，已接近32逻辑CPU上限；同步参照组也显著变慢。数据支持“同步与CPU超额订阅是重要限制”，但没有通过绑核/调度消融单独分离二者比例。
- 内存基本随节点数增长；当前限制先体现在运行时间和同步成本上。它不是无限规模能力证明。
- 图中的强弱负载结果只有一个机器上的范围，不能移植为服务器集群或跨机器SimBricks性能。

![启动与CPU](figures/THLink-topology-20261210/startup-and-cpu.png)

48进程固定每主机负载产生10963580次同步发送，但只有266165次实际hop-FLIT。协议同步流量随时间和链路增加，解释了为何少量业务下也要支付显著模拟开销。同步IPC记录不计为THLink数据FLIT，不应拿二者混算链路带宽。

## 6. 5×5 mesh压力测试

配置16主机、25交换机、25设备，共66进程、81条双向物理链路、400条主机—设备路径；最长请求经过9个交换机。主机数量受当前MLD每设备最多16个LD接口/绑定范围限制，没有擅自扩大LD-ID位宽。

每主机200写＋200校验读，合计6416个主机事务（含16次初始读），1ms虚拟时间：

| 指标 | 结果 |
| --- | --- |
| 三次仿真耗时/s | 10.560、6.779、6.638；中位数6.779 |
| 三次实际hop-FLIT | 均为46432 |
| 同步发送次数 | 均为16156828 |
| 采样PSS峰值中位数 | 3005.4MiB，约2.94GiB |
| RSS之和中位数 | 6631.3MiB，包含共享页重复计算 |
| 有效CPU利用 | 约31.5个逻辑CPU |
| 每次数据/路径/LD/信用/后端排空 | 均通过 |

![压力与内存](figures/THLink-topology-20261210/stress-and-memory.png)

这是容量/前进性压力点，业务量与前述固定每主机组不同，图和数据已明确标注；不能把它当同一weak-scaling曲线的第五个点。最大规模逐事务trace证据另由large-correctness组提供。

## 7. 模型改动与回归

本轮生产/测试源改动有三项：

1. 请求源支持按任意1–32个静态窗口round-robin，覆盖多个设备；原legacy/alternating/grouped默认行为保持。
2. 请求源每阶段最大事务数从1024扩至30000，允许较长固定总业务实验。主机Tag仍只从空闲pending项分配，没有用扩大未完成窗口绕过16bit限制；单次最多60001个标签，不跨本次case的取号回绕。
3. 允许无选中路径的交换机以空DRT初始化，同步仍执行，未知请求使用原错误路径。

回归通过：56项原配置测试、8项新增拓扑测试、FLIT布局/roundtrip/rollover/滚动速率/非法布局检查、65项PBR协议检查、共享协议检查，以及原六进程n24/信用8/即时FLIT反压测试（370 hop-FLIT）。最终构建和`git diff --check`通过。

本轮最终通过计数为20组池化逐事务正确性、39次规模/压力运行、8组真实CPU共享通信，共67次多进程运行；另有默认反压回归和配置/协议检查。早期短规模预实验、失败的首次共享初始化及10us不足时限尝试保留在旧目录，用于追踪问题；论文取数以分析目录列出的成功记录为准。

## 8. 当前证据的边界

- 已验证的是固定拓扑、固定四张表、静态无环路由选择下指定流量的正确性；没有动态路由/故障恢复/链路断连/自适应ECMP。
- 非树经典拓扑使用PBR FPort；没有声称纯HBR层次交换也能直接支持任意mesh。
- Standard256B为语义槽模型，非完整wire bit、CRC/FEC/replay/PHY；本轮不是THLink全协议合规认证。
- 设备后端容量通过native内存对象稀疏映射，实际触及的数据远少于声明容量；约3GiB PSS不表示把整个25设备的全部容量都访问了一遍。
- 共享CPU实验仍采用保守独占策略，未实现同时多主机S副本、Ruby、多主机原子操作全集、有限DCOH目录替换等。
- 交换机内部无独立crossbar带宽和cut-through模型；拓扑正确性不能证明特定交换芯片微架构周期精确。
- 没有多机分布式扩展性测量；66进程是本轮实际验证上界，不是系统理论最大值。
- 墙钟三次波动如实保留，PSS为采样值。源码与虚拟结果可复现，不代表主机墙钟绝对稳定。

## 9. 复现

仓库根目录运行，输出目录需不存在：

```bash
JOBS=2 bash scripts/build_simbricks.sh
python3 -m unittest discover -s tests/simbricks -p 'test_THLink_topology_factory.py'
python3 scripts/run_THLink_topology_experiments.py --group correctness --output output/experiments/reproduce-topology-correctness
python3 scripts/run_THLink_topology_experiments.py --group large-correctness --output output/experiments/reproduce-topology-large
python3 scripts/run_THLink_topology_experiments.py --group steady-strong --repeats 3 --output output/experiments/reproduce-topology-fixed-total
python3 scripts/run_THLink_topology_experiments.py --group steady-weak --repeats 3 --output output/experiments/reproduce-topology-fixed-host
python3 scripts/run_THLink_topology_experiments.py --group sync-floor --repeats 3 --output output/experiments/reproduce-topology-sync
python3 scripts/run_THLink_topology_experiments.py --group stress --repeats 3 --output output/experiments/reproduce-topology-stress
python3 scripts/run_THLink_topology_shared_experiments.py --output output/experiments/reproduce-topology-shared
/tmp/THLink-flit-calibration-venv/bin/python scripts/analyze_THLink_topology_experiments.py
```

分析器默认审计本轮固定`THLink-topology-final-*`目录，生成CSV、证据JSON、负例与4组PNG/PDF/SVG；运行仿真仅需原构建环境，绘图另需numpy/matplotlib。脚本可用`--cases`选择单case，避免完整重跑。
