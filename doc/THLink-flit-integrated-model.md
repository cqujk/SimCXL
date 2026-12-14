# 已接入 gem5 / SimBricks 的 Standard256B 语义槽位模型

2026-12-10。本轮将FLIT层从独立Python参考程序推进到了实际主机、交换机、设备的生产数据路径。
旧模型仍可选择；历史实验不改名、不覆盖。系统结果见 [共享实验](THLink-flit-system-findings.md)、
[高并发池化实验](THLink-flit-pool-experiment-results.md)；冻结校准实验见
[科研扩展与留出评估](THLink-flit-research-followups.md)。

## 1. 实现边界

实现的是**固定Type3事务子集下，合法槽位布局、消息关联、逐出口封包与虚拟时序**。
不是完整规范wire-bit codec、PHY或某家商业控制器的逐周期复刻。物理配置与四张直接映射表
仍在启动前确定，不需要VCS/vPPB类或FM动态管理。

| 内容 | 当前生产路径 |
| --- | --- |
| Standard256B：S0=H，S1..14=G | 实现；每个物理端口/方向有独立状态 |
| 当前六类THLink.mem消息 | Req、RwD、BIRsp、BISnp、NDR、DRS均接入 |
| 一个头槽多个消息 | NDR/BIRsp：H两头，HBR G三头/PBR G两头；DRS同理 |
| HBR G6的BISnp＋NDR混合头 | 尚未利用；本子集仍使用合法但保守的单BISnp头 |
| DATA/BE关联与跨FLIT | RX按已解码头FIFO与剩余长度恢复，DATA不携带Tag/UID/指针 |
| MemWrPtl | 四个DATA槽＋一个BE槽；BE不通过头或带外事务描述符传给RX |
| rolling128B各类头数限制 | 包括跨FLIT的DA边界；不能每FLIT清零 |
| CKID/TC、EMD | 当前Transaction没有完整这些字段，实验固定相应零值/禁用EMD；不能直接跑旧Python高CKID用例 |
| 68B、LOpt/HS、wire位图、CRC/FEC、replay | 未实现；本轮不对此作性能或符合性主张 |
| 有限资源与credit | 保留六类抽象消息credit；并非完整规范CRD编码、credit forcing或物理控制流量模型 |
| Linux全系统、Ruby | 新packed路径已通过双Linux验收；性能矩阵用Classic SE。Ruby不因本轮变为已支持多主机一致性 |

槽位引擎为 [THLink_flit_engine.hh](../src/simbricks/THLink_flit_engine.hh)。消息的字段语义继续沿用
现有 [THLink_pbr_protocol.hh](../src/simbricks/THLink_pbr_protocol.hh) 子集。头槽中保存语义字段，
不是把C++对象的sizeof视为规范消息长度。

## 2. 实际处理路径

```text
Host / Device / Switch 原有消息类队列与路由
    → 每消息取得相应下游credit
    → Fabric每物理出口packQueue（记录真实入队tick）
    → 合包preview、合法槽型/消息数/rolling限制
    → 将选中的头和DATA/BE放入15槽，保存未发送完的DATA状态
    → 一个FLIT占用flit_latency，串行器独占本出口方向
    → 同步共享内存发布完整语义FLIT，传播link_latency
    → 对端RX独立解码、恢复DATA/BE归属
    → 完整消息进入原有onMessage
    → 交换机按原有四表路由、按出口重新排队/封包
       或设备HDM/DCOH/原生后端执行
```

交换机采用完整消息重组后的store-and-forward。它没有对纯DATA槽重新查HPA或PID，而是
根据入口解析状态将其归入相应消息；消息经路由、仲裁后，由出口packer重新生成DATA序列。
各出口可以并行，单出口按FLIT串行。未建模共享crossbar带宽或部分FLIT CRC门控的cut-through。

原来的host/device/switch每消息sendLatency在packed模式中置零，避免在新串行器之外再按
每消息重复收取一次FLIT序列化。旧模式保留原行为。两者不因此具有完全相同的内部缓冲行为：
packed模式中的消息被端点接受进入有限credit约束的输出队列后，可释放原有上游/事务状态；
设备可能在旧授权响应仍在途中时处理后续同地址需求并发BI。主机BIConflict机制应正确处理这种瞬态。

主机的 `sent` 标记和部分设备操作retire表示交给输出路径，**不是保证最后一个bit已离开端口**。
真正线速计费以 `flit_send` 和新transport计数为准。

## 3. IPC表示与虚拟线速成本

实际shared-memory ring在packed模式使用4096B固定entry容纳语义槽数组，header使用定宽POD
字段，raw只有16B数据。没有跨进程指针；保持SimBricks timestamp/ownership ABI偏移。
这4096B是宿主IPC开销，**不是模拟线路FLIT大小**；每次发布按256B虚拟wire cost计量。
legacy使用原128B单消息entry。握手比较entry大小，拒绝两种模式混接。

RX在有效消息头到达时占用相应类别消息资源，包括DATA尚未跨FLIT收齐的情况。只有完整消息
才交给上层，原有releaseRx在消息消费后归还信用。停止检查同时要求packQueue、活动串行器、
TX rollover、RX reassembly、模型Pending和所有信用排空。

信用返回仍是SimBricks侧的独立控制记录，不另收普通数据FLIT序列化；这属于本模型保留的
抽象。不能用当前结果评价精确CRD字段带宽开销、ACK反馈超时或credit return forcing策略。

## 4. 配置与时序

拓扑 `transport` 新增：

```json
{
  "slot_mode": "packed",
  "send_latency_ps": 8000,
  "pack_timeout_ps": 32000,
  "pack_policy": "fifo",
  "rx_dispatch": "slot-order"
}
```

- `slot_mode=legacy/packed`。旧配置默认legacy，避免改变既有实验含义。
- `send_latency_ps`在配置入口同时传为 `flit_latency`，packed时控制每个256B的占用时间。
  8000ps对应32GB/s，是模型参数而非硬件实测。
- `pack_timeout_ps`锚定最老候选消息入队时刻；装满/当前类已无有效容量则提前发；已有跨FLIT
  DATA立即推进。它是业务合包deadline，不是ACK CFT。
- `pack_policy=fifo/slot-aware/critical`。FIFO保持各类队列顺序但可跳过当前受限类别；
  slot-aware优先将没有G密度收益的Req/RwD放H、将多头收益类放G；critical优先关键类并让
  BISnp/BIRsp/NDR/一致性RwD不等待合包窗口。四个FLIT未服务的类别提升优先级，提供有限
  类饥饿保护；没有据此证明整个fabric在所有配置下无死锁。
- `rx_dispatch=slot-order/ndr-first/responses-first`只改变**主机**对同一个已完整接收FLIT内
  完整消息的派发。ndr-first先处理NDR；responses-first先处理普通响应再处理BI。
  两者都保持NDR内部相对次序，尤其Cmp与BIConflictAck，且不跨FLIT提前取未来消息。
  交换机/设备的转发或DCOH顺序不由此重排。

事件使用1ps gem5 ticks。packer在相同tick的消息级队列事件之后收集候选，输出有独立完成
事件。传播、路由、后端和缓存仍由各自模型处理，未另加一个覆盖全链路的固定访问延迟。

## 5. 可以审计的计数与trace

每个transport link新增：

- `actual_flits_sent/received`、`flit_wire_bytes`：真正发送/接收的虚拟FLIT。
- `packed_messages`、`slot_occupied/header/data/trailer`、`carry_flits`。
- `packing_wait_ticks`：从进入packQueue到开始所属头FLIT序列化的累计等待，**包含串行器忙时**，
  不能全部叫主动合包等待。

`wire_send/recv`继续表示语义消息事件。packed模式该事件 `flit_bytes=0`，避免按消息×256
重复收费；`flit_send/recv`才表示实际FLIT，并有15槽结构、各头Tag/class与carry计数。
已有模型结果中的 `flits_sent/request_flits/response_flits`兼容旧脚本，仍可能是旧消息计数，
新实验必须读取明确的transport字段。

测试源码 [THLink_flit_engine_test.cc](../tests/simbricks/THLink_flit_engine_test.cc) 检查有限burst计数、
DATA/BE往返、跨DA限额、非法空数据头/带外payload、stale preview和多类策略等；系统实验再
核对真实内存内容、Tag/BI/信用守恒、每物理链路FLIT双端计数与排空。正确性覆盖是所列子集的
证据，不能替代完整THLink符合性套件或硬件校准。

## 6. 复现入口

```bash
cd /home/jiake/project/SimTHLink-main
JOBS=2 bash scripts/build_simbricks.sh
g++ -std=c++17 -O2 -Wall -Wextra -Werror -I src \
  tests/simbricks/THLink_flit_engine_test.cc -o /tmp/THLink-flit-engine-test
/tmp/THLink-flit-engine-test
python3 scripts/run_THLink_flit_system_experiments.py --output /tmp/THLink-flit-shared-new
python3 scripts/run_THLink_flit_pool_experiments.py --help
```

所有输出目录应保持独立，避免将不同二进制、参数或测量口径混为一个实验。
