# FLIT槽位参考微实验：方法与实际结果

运行日期：2026-12-10。程序：[run_THLink_flit_microexperiments.py](../scripts/run_THLink_flit_microexperiments.py)。原始数据：[THLink-flit-reference-20261210](../output/experiments/THLink-flit-reference-20261210/)。

**结果性质：独立、确定性的语义槽位微基准，不是gem5/SimBricks全系统结果，不是硬件测量，不是完整THLink协议实现。** 其用途是验证能够复算的FLIT机制，并挑选值得接入生产模拟器的研究问题。

## 1. 实现与计量口径

- 固定THLink4.0 Standard256B：S0为14B H槽，S1..14为14个16B G槽；其余开销按完整256B收费。
- 只模拟M2S RwD，一个H14/G14头接四个16B数据槽；MemWrPtl另外接一个16B BE trailer，低64bit BE，高位零，不启用EMD。
- 每个rolling128B组最多两个RwD头，检查跨FLIT的DA边界；H槽不能放data，允许按规范约束引入新头。
- 支持data/BE跨FLIT、保序恢复。RawData只带16B值，不带Tag、chunk index、目的地或事务指针。Header是语义对象，并非实际124bit wire encoder。
- 接收器根据header与剩余长度决定G槽是否为隐式数据/BE，使用已知消息与pattern作为测试oracle检查结果。它与TX分开实现，但共享规范布局假设，因此不算外部独立协议认证。
- 不实现完整MemOpcode/SnpType/Meta/LD/PID位编码、真实交换流水、DRS/多头、DCOH/BI、credit、replay、PHY密码或CRC/FEC算法。
- 线路速率为明确的**模型参数32GB/s**，每256B占8ns；不将其称为某款硬件测量值，不额外叠加编码损失。传播、后端和返回Cmp均不在此模型中。
- `mean_reassembly_ns`是消息到达TX队列→其全部DATA/BE所属FLIT完整到达RX的时间，**不是MemWr事务完成时间**。不模拟cut-through。
- 业务合包deadline锚定最老未发送消息的到达时间；FLIT已满就先发，已有rollover立即继续。deadline是策略参数，**不是ACK CFT，也不是THLink规定的唯一打包策略**。

格式条件：

| 标签 | 条件 |
| --- | --- |
| hbr | H14可装完整104bit RwD消息；主矩阵CKID=0，burst/partial的同语义比较使用CKID=0x100 |
| pbr-zero-tail | PBR H14省略的指定尾部位为零，CKID=0，因此H14可用 |
| pbr-g-required | CKID=0x100使指定尾部非零，PBR必须用G14；H槽采用合法无效非RwD格式H4 |

高CKID实验从**假定有效的、已配置并锁定的TSP/目标加密状态快照**开始，key index有效且key type适用；不验证管理握手/密码算法，不启用host/initiator memory encryption。它展示条件编码边界，**不能说所有PBR都损失一个H槽**。具体依据见 [规范核查](THLink-flit-experiment-spec-notes.md)。

## 2. 已执行矩阵与检查

共**1,364组**：到达间隔×合包窗口56组，burst长度×full/partial×格式×rollover共1,152组，partial有效字节×格式24组，目的地/物理出口batch核算132组。

另有：

- 三条HBR全行写恰好一FLIT：头在S0/S5/S10，其余为各自的四数据槽。
- 同CKID=0x100，HBR可用H14而PBR不能；PBR第三条写跨入下一FLIT。
- partial保留64B数据和一个BE槽。
- 384个有限burst与独立周期布局计数公式核对。
- 216个混合full/partial、稀疏/突发、格式、deadline、rollover随机生成用例，均正确重组并排空。
- 一次跨消息DATA交换负例被测试oracle拒绝。没有声称进行了完整丢包/乱序/bit error故障注入。

上述用例全部通过。已知周期oracle为：HBR完整写3条/FLIT；forced-G PBR完整写14条/5FLIT；HBR partial为5条/2FLIT；forced-G PBR partial为7条/3FLIT。有限N均按实际FLIT数计算。

## 3. 观察一：合包收益取决于到达节奏，等待并非总有收益

同一768条64B MemWr、HBR、32GB/s；下表数值来自 `arrival_timeout.json`。时间单位ns。

| 消息间隔 | deadline | 实际FLIT数 | wire B/message | 平均单向重组时间 |
| --- | --- | --- | --- | --- |
| 4 | 0 | 385 | 128.333 | 10 |
| 4 | 8 | 256 | 85.333 | 12 |
| 16 | 0 | 768 | 256 | 8 |
| 16 | 8 | 768 | 256 | 16 |
| 16 | 32 | 256 | 85.333 | 24 |
| 64 | 0 | 768 | 256 | 8 |
| 64 | 32 | 768 | 256 | 40 |

解释：间隔16ns时，8ns deadline尚等不到下一条消息，线路成本不变，只有等待增加。32ns足以聚合三条，FLIT降为三分之一，但平均重组时间8→24ns。间隔4ns时，发送器本身的忙时也能自然聚合；不必人为等到最大窗口。

一消息一FLIT基线的容量是每8ns一消息，HBR持续满载打包上界是每8ns三消息。矩阵含gap1/2等过载点，并已输出 `baseline_offered_over_capacity` / `slot_offered_over_capacity`。这些点是**有限768消息后排空的积压结果**，均值随batch长度变化，不当作稳态延迟。

这证明该子集下一个静态B/message不能同时表达稀疏和聚合情况；尚未证明经过校准的复杂事务级模型无法拟合，更未证明应用性能提升。

## 4. 观察二：跨FLIT策略的收益依赖编码和边界

固定84条同时就绪的64B MemWr，CKID均为0x100，完整数据不变。参考程序在单链路排空；无后端/Cmp。

| 格式 | 不允许rollover | 允许rollover | wire字节变化 |
| --- | --- | --- | --- |
| HBR | 28 FLIT | 28 FLIT | 0 |
| PBR，指定高CKID | 42 FLIT | 30 FLIT | −28.57% |

HBR每条header+4data，S0/S5/S10三个头正好铺满15槽，rollover不带来收益。forced-G PBR若禁止跨界，只能每FLIT放两条完整写；允许延续则14条/5FLIT。不是普遍固定百分比，burst边界和消息类型一变，具体差值也会变。

两个策略都是本子集允许的packing选择；THLink不要求每个实现都追求最大跨界填充。真实实现还要评估reassembly容量、时序与前进性。

## 5. 观察三：小partial不会按有效字节等比例缩小

固定768条协议级写消息，HBR，允许rollover。`modified_bytes=1..63`发送MemWrPtl，64发送MemWr。

| 每条有效修改 | FLIT数 | wire B/message | 应用有效字节 / wire字节 |
| --- | --- | --- | --- |
| 1B | 308 | 102.667 | 0.974% |
| 8B | 308 | 102.667 | 7.792% |
| 32B | 308 | 102.667 | 31.169% |
| 63B | 308 | 102.667 | 61.364% |
| 64B，完整MemWr | 256 | 85.333 | 75.000% |

1..63B间线路成本相同，因为都有64B data+BE trailer；64B完整写不需要该BE槽，成本反而下降。这里的MemWrPtl是直接生成的合法布局子集，**不意味着CPU每次8B store都会生成一条MemWrPtl**；WB cache的写合并与逐出可能形成MemWr。

## 6. 观察四：多出口尾部损失是台阶，不一定单调

固定12条全行写的输入batch，入口HBR为4FLIT；出口使用可H14的PBR，按目的地轮转均匀分配。表中是所有物理输出链路的总FLIT数。

| 最终目的地数 | 共用一个下一跳FPort | 每目的地独立物理出口 | 独立出口 / 输入FLIT数 |
| --- | --- | --- | --- |
| 1 | 4 | 4 | 1.0 |
| 2 | 4 | 4 | 1.0 |
| 3 | 4 | 6 | 1.5 |
| 4 | 4 | 4 | 1.0 |
| 8 | 4 | 8 | 2.0 |
| 12 | 4 | 12 | 3.0 |

3出口时各4条，需要各2FLIT，总6；4出口时各3条，恰好各1FLIT，总4。因此目的地/出口增加不必逐点单调变差。不同最终目的地若共享同一FPort，仍可在该物理链路上合包。

这只是**离线batch的线路字节核算**：先按既定egress分组，再分别调用packer。它没有模拟入端口逐FLIT到达、路由查表、crossbar、egress因果释放或多出口并行时间。总FLIT增加不能直接推导交换延迟增加，更不能据此宣称完整PBR交换机已经验证。

## 7. 图表、原始证据与复现

图表由 [analyze_THLink_flit_microexperiments.py](../scripts/analyze_THLink_flit_microexperiments.py) 生成，位于 [图表目录](figures/THLink-flit-reference-20261210/)，同时提供PNG/PDF/SVG。图中明确标注 isolated / not gem5。

```bash
cd /home/jiake/project/SimTHLink-main
python3 scripts/run_THLink_flit_microexperiments.py
/tmp/bloom-survey-venv/bin/python scripts/analyze_THLink_flit_microexperiments.py
```

数据目录保留：

- `provenance.json`：脚本hash、Python版本、支持/排除功能、时序与安全前提。
- `arrival_timeout.{json,csv}`、`burst_boundaries.{json,csv}`、`partial_write.{json,csv}`、`egress_fanout.{json,csv}`。
- `example.json`：六条8B有效partial消息、forced-G PBR的逐FLIT/逐Slot trace；raw16中仅有真实数据/BE值，没有带外Tag。
- `analysis.json`：分析脚本的证据索引、选取行与计算结果。

这些结果支持下一步优先做F1/F2/F3/F4集成，之后重点验证“更高合包率是否反而延缓BI闭环”。完整路线见 [研究计划](THLink-flit-research-agenda.md)。
