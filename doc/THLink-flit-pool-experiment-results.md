# 实际 gem5 / SimBricks：高并发池化流量的 FLIT 实验

日期：2026-12-10。**40/40组实际六进程gem5共模拟通过**，不是此前离线槽位程序的结果。没有CPU指令或Linux应用；主机使用`SimBricksTHLinkFabricTest` timing包源，设备执行原生Type-3控制器及SimpleMemory后端。

运行器：[run_THLink_flit_pool_experiments.py](../scripts/run_THLink_flit_pool_experiments.py)。节点配置：[THLink_flit_pool_node.py](../configs/simbricks/THLink_flit_pool_node.py)。原始数据：[pool](../output/experiments/THLink-flit-system-20261210/pool/)。

## 固定条件与变量

- 两主机、两交换机、两Type-3设备；主机均交替访问近端和经过FPort的远端设备。私有LD backing隔离，四张直接映射表路由；无FM、无运行中拓扑变化。
- 每台主机先进行一次零数据初读，在2us开始24或96笔并发写，全部写完成后开始同等数量校验读。读返回内容逐字节检查，A/B使用不同数据pattern。
- 每类深度8或32；**实测每主机最大outstanding是16或64**，因此不能把配置深度数字直接当总MLP。事务不足时峰值受burst长度限制。
- 64B完整访问和8B直接包访问各一组；8B写形成MemWrPtl。此处未经过WB cache写合并，不能声称CPU每次8B store都会产生partial消息。
- legacy、packed立即、FIFO等待8ns、FIFO等待32ns、slot-aware等待32ns。legacy发送预算与packed实际序列化均为**8ns/256B**，不使用原默认2ns给legacy额外带宽。
- 所有传播10ns、交换处理10ns、native SimpleMemory30ns、ASIC控制器、native队列64、ring1024。首个写响应被包源拒绝7ns并正确retry，所有模式相同；它属于本验收负载的固定条件。
- 统一stop=10us；仅测量tester事件中的虚拟ticks。墙钟约36.96s仅为本机执行成本。

支持的是Standard256B**语义槽位**模型：H/G合法容量、按类rolling128B限额、DATA/BE隐式关联、跨FLIT恢复和逐出口重新打包。不是位级wire codec、PHY校准或全协议符合性证明。

## 主要实测：FLIT减少，批次仍可变慢

固定每主机96写+96读、64B访问，深度32。下表FLIT是**全拓扑所有跳TX之和**，包含初读、写和读；时间是两主机该阶段最早被接受包到最后完成响应的batch makespan。

| 策略 | 实际hop-FLIT数 | 写批次/ns | 读批次/ns |
| --- | --- | --- | --- |
| legacy，每消息一FLIT | 1928 | 976 | 976 |
| packed，立即发送 | 1087 | 656 | 744 |
| packed，FIFO等待8ns | 932 | 680 | 847 |
| packed，FIFO等待32ns | 513 | 724 | 1074 |
| packed，slot-aware等待32ns | 513 | 724 | 1074 |

立即→等待32ns：hop-FLIT **减少52.81%**，写批次却**增加10.37%**，读批次**增加44.35%**。即使没有BI闭环，多个跳的合包等待也可能抵消线路占用收益。这里已经观察到“更少FLIT不等于更快”，但不把它冒充共享一致性的实测结论。

等待32ns相对legacy：FLIT1928→513显著下降，读批次976→1074反而更长。论文不能只汇报线路利用率，并据此宣布端到端加速。

深度8时，立即发送的96读批次为2280ns；等待32ns则4297ns。更小可用窗口下，合包等待与有限并发资源相互影响更明显。本实验是闭环包源：接受/完成/credit影响下一批可注入的时间，不是固定open-loop到达trace。

![实际gem5池化FLIT实验](figures/THLink-flit-system-20261210/pool-overview.png)

## 没有观察到的收益，也要报告

slot-aware32与FIFO32在全部对应配置上相同。该负载阶段分离，主机一段时间主要只有RwD或Req，返程主要只有NDR或DRS；不足以证明混合类槽位调度的价值。后续需要真实Req/RwD/BI混合，并保持公平与有界等待。

8B配置有时比64B配置的FLIT总数更少，**不能解释成BE更省线路**。本实现中8B也改变native后端包长和返回节奏；叠加合包时序后，最终FLIT数会不同。纯BE成本应使用此前相同到达轨迹的槽位微实验，或新增固定后端服务/固定流量trace对照。当前可干净比较的是**同一access size内的策略差异**。

本轮未单独扫描目的地局部性或“同最终DPID但不同next-hop”。两设备路径都被覆盖，实际入口拆包和出口重新打包在运行，但还不能从本轮直接归纳目的地数量的普遍曲线。

## 统计与正确性证据

- 使用`transport.links[].actual_flits_sent/received`和`flit_wire_bytes`。旧`model.flits_sent`仍是每消息计数，不能拿它替代packed物理FLIT数。
- 每条物理链路的两个方向均检查actual FLIT TX=对端RX，消息TX=对端RX，wire bytes=256×实际TX FLIT。
- 每个host/设备和交换路径的请求响应数守恒；设备原生THLinkMemCtrl及介质计数与接收请求相符，无绕过后端。
- 六类credit逐类归还、保留量为0、RX占用为0；全部模型idle；native设备在共同stop后完成`m5.drain`。
- 通过tester`(phase,index)`关联accepted TX与完整RX，计算mean/p95/max和batch makespan。有限24/96请求中的p95是该确定性样本的分位数，不是硬件统计置信区间。
- 对`flit_send` trace另建**只用于观测的隐式data FIFO**：根据先前头和DATA/BE剩余槽，把只有raw数据的槽归回测试阶段；不在wire数据槽上增加Tag。FLIT按phase-set计数，跨阶段合包时只计一次，避免总数重复。
- 保存完整命令、编译后binary/脚本/模型hash、每case snapshot、tester事件、端口trace与失败记录。矩阵运行前后输入hash一致。

## 复现

```bash
cd /home/jiake/project/SimTHLink-main
python3 scripts/run_THLink_flit_pool_experiments.py
/tmp/THLink-flit-calibration-venv/bin/python scripts/analyze_THLink_flit_pool_experiments.py
```

图提供PNG/PDF/SVG。`measurements.csv`是每主机/每阶段记录，`measurements.json`同时有全局阶段makespan、逐端口计数和阶段wire守恒。`analysis.json`保存上表选取条件和百分比。

实际测量所用runner/config另存`source-snapshot/`。测量完成后runner增加了严格的resume输入hash校验；这是复用数据检查的改进，不改变已保存测量。`--resume`不会把不同模型或binary的旧case混到新矩阵。

这些结果对应当前记录的语义槽位模型与源流量；后续修改接收dispatch、调度、后端或credit生命周期后，应另开实验目录重跑，不能混用旧case或改变同一组原始数据。

## 附：packed模式双Linux全链路验收

后续增加接收端同FLIT消息分派参数并重新编译后，另用新binary执行一次**双Linux、4轮、SimpleMemory**集成检查。数据独立保存为 [THLink-flit-fs-20261210](../output/validation/THLink-flit-fs-20261210/)，不与上面的40组性能矩阵混用。

- 两主机KVM启动、TimingSimpleCPU运行同步THLink ROI；原vmlinux及磁盘只读，每主机独立COW。
- packed256B、序列化8ns、合包等待8ns、slot-order RX、每类credit8；两个交换机、两个设备均实际参与。
- 六节点报告`flit_mode=packed`；1852 actual hop-FLIT，所有物理链路双向TX=对端RX。
- 主机共接收68次BI、12次dirty BI写回；guest数据检查、共同停止、逐类credit归还及native drain均通过。
- 墙钟7.76s只表示本机验收成本，不当作应用性能指标。完整额外检查见`packed-link-validation.json`，其中记录新binary SHA256。
