# 共享内存通信实验：方法、结果与解释边界

本实验运行当前模拟器的数据面，不把已有全系统功能验收当作性能测量。共享性能
实验采用 SE 模式的真实 `TimingSimpleCPU`、Classic WB 缓存、两主机、两四表
交换机、两 Type-3 设备与 SimBricks 保守时间同步；没有启动 Linux。此前的双
Linux 驱动全链路验收仍见 `simbricks-THLink-shared-fullsystem.md`。

## 工作负载与测量

程序：`tests/THLink_tests/THLink_shared_experiment.c`。
配置：`configs/simbricks/THLink_shared_experiment_host.py`。
运行器：`scripts/run_THLink_shared_experiments.py`。

A 每轮写入 payload，release 发布 sequence；B acquire 观察 sequence，逐字验证
payload 后 release 写 ack；A acquire 观察 ack，才开始下一轮。没有跨主机 futex、
locked RMW、共享 UC 映射或共享 CLFLUSH。仅私有池化页在测量之外刷新并重读，
校验真实后端隔离；B 的最终私有维护被独立 done 标志约束在 A 的测量结束之后。

默认 4 轮 warm-up + 32 轮测量。两主机均用 m5 workbegin/workend 返回 Python，
直接读取 gem5 `curTick()`，全局频率固定 1 THz。主要时间取 A 的 workbegin 到
workend，单位换算：`elapsed_ns=(end-start)/1000`，每轮 RTT 为其除以 32。
不使用宿主墙钟作为 THLink 性能，不含进程启动、libc 启动、私有初始化、原生后端
最终 drain 和共同停止等待。B 在其 workend 后等待 A 的 done 标志，可能在 A 的
最后 ack 完成前先发起一次额外共享控制行读取；因此按 A 的一致时间窗口统计，
而非声称逐条消息已按应用轮次因果归属。32 轮下边界常数会体现在流量计数中。

RTT 包含 A 生成/存储数据、B 加载/校验、软件循环和 release/acquire polling，
是这个应用协议的往返时间，**不是空载 THLink 链路往返延迟**。
`useful_payload_Bps = payload_bytes * rounds / elapsed_seconds` 仅计单向有效载荷，
不计 ack 字节；是 stop-and-wait 应用有效吞吐，不是设备或链路峰值带宽。

所有节点开启 transaction trace。流量窗口使用 A 的 workbegin 到 workend，
主字节指标只计 `event=wire_send && coherent=1`，每个语义消息在每条物理链路
按 256B 计费，求和得到 shared all-hop bytes。除以应用 payload 字节得到
`wire_amplification_all_hops`。它包含转发重复传输和一致性开销，不能与“唯一
数据字节/请求头字节”或网络单端口利用率混为一谈。完整 run 的计数则包括 warm-up
及私有检查，只用于资源、数据和信用守恒验收。

## 固定模型与单变量矩阵

- 每主机单核 1 GHz TimingSimpleCPU；L1D 16 KiB、L2 64 KiB，64B 缓存行。
- 远端布局：共享设备经 2 个交换机、3 条链路；近端布局经 1 个交换机、2 条链路。
- 设备复用原生 Type-3 控制器，本批介质用 30ns SimpleMemory，以便先观察协议。
- 基线传播延迟每链路 10ns、路由处理每交换机 10ns、每语义 FLIT 序列化 2ns。
- 基线每消息类深度 8，六个独立逻辑信用池。深度敏感性改为 1。
- 4 个 payload：8B、64B、256B、4096B。
- flag layout：sequence/ack 放在相邻两个 64B 行，或分别位于同一行偏移 0/8。
  payload 自偏移128开始，算法、循环次数和数据校验相同。这是通信标志的伪共享
  比较，不是通用原子计数器 benchmark。
- 近端实验仅交换两个物理设备的共享/私有 backing profile，并相应改变目标 PID；
  主机算法、共享 HPA、容量、链路与端点微架构保持相同。

每配置执行 3 次完全相同的确定性工作负载。三次全部虚拟结果相同，说明执行可
复现；它们**不是三个独立输入样本，也不能据此给出真实硬件的统计置信区间**。

## 已执行结果

结果目录：`output/experiments/THLink-paper-20261210/shared`。30/30 trial 验收通过，
累计 trial 墙钟约48.35秒。结果以 `trials.csv` 和每 trial `summary.json` 为准。

| 配置 | 应用每轮 RTT/ns | 有效吞吐/MB/s | BI/消息 | shared all-hop字节/有效字节 |
| --- | ---: | ---: | ---: | ---: |
| 8B，padded，远端 | 2481 | 3.225 | 6 | 3465.000 |
| 64B，padded，远端基线 | 2873 | 22.276 | 6 | 433.125 |
| 256B，padded，远端 | 6803 | 37.630 | 12 | 216.281 |
| 4096B，padded，远端 | 85403 | 47.961 | 132 | 148.518 |
| 64B，packed flags | 2873 | 22.276 | 7.969 | 552.125 |
| 8B，packed flags | 2481 | 3.225 | 7.969 | 4417.000 |
| 64B，深度1 | 2891 | 22.138 | 6 | 433.125 |
| 64B，传播40ns | 5213 | 12.277 | 6 | 433.125 |
| 64B，路由40ns | 4433 | 14.437 | 6 | 433.125 |
| 64B，共享设备近端 | 2301 | 27.814 | 6 | 288.750 |

可以观察到：

1. 较大 payload 摊薄控制与头部开销，有效吞吐上升；本程序逐字生成/校验，
   不能把上限解释为纯内存带宽。
2. 近端配置每轮快572ns；相对于远端基线，RTT降低约19.9%。这是当前协议、
   软件和路径配置的联合结果，不能归结为“一个交换机固定贡献572ns”。
3. 相同缓存行内的两个 flag 增加约32.8%的 BI 和约27.5%的 hop-byte放大，
   在此串行协议中 RTT却没有变化；不能为了迎合“padding一定更快”而改写结果。
4. 深度1到8仅使此 stop-and-wait 协议略有变化，不说明队列深度对多请求负载
   无意义。需要多 outstanding、多个消息槽或多生产者实验才适合考察吞吐扩展。
5. 传播/交换处理延迟提高会显著增加多次依赖交互的应用 RTT；依赖数应结合 trace，
   不能用一条 THLink request 的两次单向传播简单解释整个共享协议。

## 必须保留的结论边界

当前可缓存共享读保守申请独占，BI 使用 invalidate/I，尚不保留多主机 S 副本。
因此读轮询本身也会引起所有权迁移，放大 BI；padding 结果受到这个策略影响。
每消息一个 256B 语义 FLIT，没有多消息 Slot packing、逐位编解码、CRC/FEC。
本批不验证 Ruby、多核、本地弱内存序、全部 BIConflict early/late 分支或标准 FM。
不能把这些数值称为某款真实 THLink 设备的性能，也不能声称精确复现某篇论文。

## 复现

```bash
python3 scripts/run_THLink_shared_experiments.py \
  --output output/experiments/THLink-paper-shared-reproduce \
  --rounds 32 --warmup 4 --repeats 3
```

输出保留 binary hash、每个命令、编译后拓扑快照、逐主机 stdout/stderr、m5 ROI
起止快照、原始 trace、全节点最终结果和分组汇总。任何 payload、BI、信用或后端
检查失败都会留下 `verified=false`，不应只读取时间列。
