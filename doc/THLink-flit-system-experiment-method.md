# 实际 gem5 / SimBricks FLIT策略实验方法

本文件描述新实验运行器和工作负载，不把尚未通过的运行当成实验结果。实际通过数量、
配置、命令、原始结果和错误均由输出目录中的 `summary.json` / `trials.csv` 给出。

## 固定系统与比较

运行器：[run_THLink_flit_system_experiments.py](../scripts/run_THLink_flit_system_experiments.py)。
两个单核1GHz X86TimingSimpleCPU主机、Classic WB缓存（L1D16KiB、L2 64KiB），
两台四表直接路由交换机和两个原生Type3后端；一个私有池化设备、一个通过不同LD接口
访问同一物理内存的共享设备。默认后端为30ns SimpleMemory，以分离DRAM动态变化。

所有对照固定每256B 8ns的序列化预算（模型参数32GB/s）、每段传播10ns、交换处理10ns、
每消息类深度8、物理拓扑和coherence policy。主机当前保守地对cacheable shared read
申请独占，不能将结果推广成支持多主机并存S副本的最佳协议。

每个工作负载扫描八种设置：

| ID后缀 | FLIT模型 | 合包deadline | 策略 |
| --- | --- | --- | --- |
| legacy | 原有一消息一FLIT | 0 | 原有消息级调度 |
| immediate | 语义合法槽位 | 0 | fifo |
| wait-2ns / 8ns / 16ns / 32ns | 语义合法槽位 | 对应值 | fifo |
| critical-32ns | 语义合法槽位 | 32ns，必要类例外依模型策略 | critical |
| slot-aware-32ns | 语义合法槽位 | 32ns | slot-aware |

这里deadline是业务合包等待，不是ACK控制反馈CFT。准确的策略实现与限制应以生产模型
与配置快照为准；本运行器没有自行用常数估算打包率。语义槽位不是完整wire-bit codec、
CRC/FEC、replay或硬件校准模型。

另外提供按case ID显式选择的主机同FLIT派发消融，默认24组不自动包含它们：
`shared64-{immediate,wait-32ns,critical-32ns}-{ndr-first,responses-first}`。
它只作用于主机接收端、同一完整FLIT中已重组的消息，不改变交换机派发或跨FLIT顺序。
NDR-first保持NDR之间的FIFO；responses-first先处理普通NDR/DRS再处理BI，也保持NDR
FIFO。每次新构建先运行默认slot-order控制组验证原结果不漂移。

## 应用与背景流

新工作负载：[THLink_flit_shared_experiment.c](../tests/THLink_tests/THLink_flit_shared_experiment.c)。

1. A向共享WB缓存区写入带round/index校验的payload，并release写sequence。
2. B acquire轮询sequence，校验每个payload字，release写ack。
3. A acquire等到相同round的ack，完成一次应用往返。

shared64和shared256分别使用64B和256B payload。seq和ack位于不同64B行；共享区没有
CLFLUSH、uncached映射、设备侧RMW或模拟器直接修改CPU缓存。真实BI、必要脏写回及
数据/权限交接仍由模型执行。

shared64-bg4在每次未命中的软件轮询迭代，顺序访问并修改4条私有池化内存中的缓存行。
背景工作集为256KiB，HPA映射位于私有窗口内，与共享区和初始私有检查不重叠。每次
更新检查前值，并在ROI外显式flush/验证实际碰过的行，防止把错误数据当作性能结果。

背景流是同一CPU上的真实应用工作，**不是独立固定速率注入器**。不同策略改变通信
等待时间，也会改变轮询及背景迭代次数；结果保留每主机 `roi_background_ops`。
所以同算法／配置对照是闭环系统实验，不声称具有逐消息完全相同的offered trace；
需要与独立开放环回放实验共同解释。单核TimingSimpleCPU也不适合声称链路峰值饱和。

## 测量边界

默认4轮warmup，32轮测量。`m5 workbegin/workend` 的workid0界定总ROI，workid1..N
记录每轮开始／结束时刻。配置使用 `exit_on_work_items=True`，事件code返回workid；
不使用宿主时钟或未经核实的guest RDTSC。

- 主指标 `round_trip_ns`：A总ROI ticks / rounds / 1000。
- `application_round_latency`：A每轮payload写入前→匹配ack读取后，记录nearest-rank
  P50/P95/P99、mean/min/max及样本数。32轮的P99等于最大样本，只是有限确定性样本，
  不宣称充分统计精度或硬件置信区间。
- `bi_latency.device`：设备生成BISnp→同BI-ID/BITag BIRsp到达设备；只纳入完整位于A ROI
  的样本。
- `bi_latency.host`：主机收到BI→将最终BIRsp放入发送路径；它不含最后网络返程。
- `wire_send`仅统计语义消息；**不以packed消息数×256充当线路字节**。
- `flit_send`实际事件计数×256为ROI所有链路／方向的hop-wire bytes。私有背景也计入，
  不冒称全部为共享payload所需流量。跨ROI消息只按事件时刻计量，未做逐请求归属。
- FLIT trace分别计header/data/trailer/empty、header消息数和carry；同一物理输出FLIT
  只收费一次，避免多个合包消息重复计费。

## 正确性与可复现性

每次运行保留完整编译snapshot、进程命令、trace、程序输出、状态/结果、ROI快照和各主机
round时刻。只有以下全部成立才 `verified=true`：

- 两主机payload和私有区数据检查通过，CPU/cache drain完成。
- 请求完成、BI完成，DCOH没有在途BI；确实观察到dirty BI writeback。
- 六类credit全部归还、所有节点idle、设备原生后端drain完成。
- 各链路两端语义sent/received守恒；packed模式的actual FLIT sent/received也守恒。
- Standard256B trace满足15槽预算与header/data/trailer记账、header消息数一致。
- 六进程在相同协调stop tick停止，退出码均0。

输出 `invocation.json` 保存gem5和新工作负载二进制hash、脚本/config源码hash。
主矩阵和最初长运行保留当时hash；加入派发消融的新构建另外保存14个生产源码/配置文本的
`production-source-snapshot`，标明在执行后、源码保持不变期间采集，不冒称重建旧构建源码。
后续版本运行器会在launch前复制生产/配置/工作负载/运行器源码到`source-snapshot`，并
在结束时核对二进制及源码hash未改变，写出`provenance-end.json`。
单次默认重复用于先导探索。相同输入的确定性重复可验证可复现性，不等于真实机器采样。
主论文若研究应用尾延迟，应扩大工作负载样本、消息轮数并报告分布稳定性。

## 复现

```bash
cd /home/jiake/project/SimTHLink-main
python3 scripts/run_THLink_flit_system_experiments.py
/tmp/THLink-flit-calibration-venv/bin/python scripts/analyze_THLink_flit_system_experiments.py
```

可先指定 `--cases shared64-legacy,shared64-immediate --rounds 8` 作集成检查，或通过
`--output` 写入新的独立目录。运行器拒绝覆盖旧目录。数据仍然是SE模拟结果，不是Linux
驱动性能或真实硬件测量。
