# SimTHLink：四进程 THLink 内存交换结构的实现

本实现保留 gem5 23.1，增加独立的 `THLinkHostAdapter`、`THLinkSwitch` 和
`THLinkMemoryDevice`。目标拓扑是两个主机通过一台交换机访问一个独立内存设备，
先用确定性 timing 请求源验证，再运行完整 Linux 主机。

本文描述实际代码和可复现命令。**运行验收以对应输出目录的 `summary.json`
及每个节点的 `result.json`、`fabric.jsonl` 为准；实现完成、编译通过和完整 Linux
拓扑通过是不同层次的结论。** 完整主机的构造、客体测试和停止流程另见
[`simbricks-THLink-fullsystem.md`](simbricks-THLink-fullsystem.md)。

## 1. 进程与模型边界

```text
gem5 进程 Host 0                               gem5 进程 Switch
CPU/cache 或确定性请求源 ─ THLinkHostAdapter ──────┐
                                             │
                                             ├─ THLinkSwitch
gem5 进程 Host 1                              │     │
CPU/cache 或确定性请求源 ─ THLinkHostAdapter ──────┘     │
                                                   │
                                          gem5 进程 Device
                                            THLinkMemoryDevice
                                                   │ mem_side
                                               SimpleMemory
```

交换机和设备都是独立的 `gem5.opt` 进程，使用 gem5 的 `System`、SimObject
和事件队列，但**不创建 CPU、不启动操作系统**。它们不需要用一颗模拟 CPU
执行交换逻辑；C++ 模型的事件回调就是硬件行为。确定性测试中的两个主机也不创建
CPU，而由 `SimBricksTHLinkFabricTest` 产生原生 gem5 timing 请求。完整 Linux
配置才在 Host 0、Host 1 中实例化 CPU、缓存、本地 DRAM 和操作系统。

没有承担消息转发的中央 SimBricks 守护进程。四个 gem5 分别链接 SimBricks 库，
在各自进程内运行传输适配器。Python runner 是额外的编排进程，负责启动、
检查结果、协调退出和失败清理；普通请求与响应不经过 Python。

本轮 `THLinkSwitch` 有 `host_count` 个上游端口和一个下游端口；一个下游设备具有
`host_count` 个静态分区。增加主机可以增加上游 socket 和 `host_count`，但当前
确定性 runner 固定测试两个主机。多个下游设备、交换机级联与运行时重接线没有实现。

## 2. 每条链路实际建立了什么

每条双向链路有两个单向共享内存环形队列：

```text
端点 A                               端点 B
TX 指针 ──► 同一条 A→B 共享队列 ◄── RX 指针
RX 指针 ──► 同一条 B→A 共享队列 ◄── TX 指针
```

`A.TX` 与 `B.RX` 指向同一批共享槽位，而不是先写入 A 的私有队列、再拷贝到 B
的私有队列。双方的虚拟地址可以不同；Unix socket 握手传递共享内存文件描述符，
两端 `mmap` 后得到各自进程内可用的指针。消息就绪由槽位的 ownership byte 表示。

在当前拓扑中，设备监听交换机连接，交换机监听两个主机连接。因此有三条链路、
六条单向队列。**六条队列不等于六个共享内存文件**：每条链路的监听端创建一个
包含两个方向的共享内存池，对端映射这个池。主机各映射一个池，交换机映射三个池，
设备映射一个池。它们对同一共享池的映射不应重复计算为独立消息存储。

每个槽位固定 128 字节。每方向 `E=ring_entries` 个槽位时，三条链路的逻辑
消息存储总量为 `3 × 2 × E × 128` 字节，不含文件系统、页对齐和模拟器自身
开销。星形拓扑的链路数随主机数线性增加；显式建立全互联网络才会产生二次方条数
的链路。本实现没有为任意主机对额外创建主机间直连队列。

## 3. 这是私有 THLink.mem 事务协议

`THLink_transport.hh` 定义一个项目私有的 128 字节 `Message`。它使用 SimBricks
Base 的共享队列、时间戳和 ownership ABI，**不是完整的标准 THLink flit、THLink.io
或 THLink.cache 协议实现，也不与原 `SimBricksMem` 消息格式互通**。

主要字段如下：

| 字段 | 当前用途 |
| --- | --- |
| `transaction` | 当前这一跳可识别的事务 ID；主机和交换机分别分配 |
| `address` | 原始主机物理地址 HPA，交换机转发时保持不变 |
| `host` | 静态主机/分区 ID；交换机按入端口核验，设备用它选择分区 |
| `length` | 有效数据长度，当前为 1～64 字节 |
| `context` | 主机请求的可用 context ID；Credit 控制消息中表示返还数量 1 |
| `status` | 当前正常响应为 0；后端错误或非法完成会报错 |
| `timestamp` | 对端允许交付此消息的模拟时刻，单位为 ps |
| `own_type` | 消息类型及共享槽位所有权；偏移 63，与 Base ABI 对齐 |
| `data[64]` | 写请求或读响应的字节负载 |
| `sequence`、`flags` 等 | 预留字段；当前没有把它们作为完整排序或重传协议使用 |

业务类型为 `ReadReq`、`WriteReq`、`ReadResp`、`WriteResp`；`Credit` 是容量
控制消息，Base `SYNC` 则用于虚拟时间同步。它们的作用不同：**Credit 允许占用
接收容量，SYNC 允许推进模拟时间**，不能相互替代。

握手还核验协议 magic、版本、端口角色、消息大小、端序标记、链路延迟、同步间隔、
同步开关和队列几何。参数不兼容直接失败，避免以不同消息布局继续运行。

## 4. 主机：保留原 Packet，只序列化必要事务信息

主机实现位于 `THLink_models.hh/.cc` 的 `HostAdapter`。其 `port` 是原生 gem5
`ResponsePort`，上游可以是确定性请求源，也可以是 CPU/cache 后的互连。

`timingRequest()` 接受请求后分配从 1 开始的单调事务 ID，并建立：

```text
host transaction ID → 原 Packet 指针、序列化 Message、是否需要上游响应、状态
```

原始 `Packet`、`Request` 及 sender-state 链保留在主机进程。跨进程消息中没有
这些对象的地址。远端既不解引用主机指针，也不试图恢复主机侧 C++ 对象。
上游传入的 `headerDelay`、`payloadDelay` 被计入本地待发送时间后清零。

发送事件按以下状态运行：

```text
recvTimingReq
  ├─ 本地 pending 已满/已 freeze → 返回 false，保留上游所有权
  └─ 接受 → pending + txQueue
              ↓ txEvent，等本地 ready 时刻
          reserveTx 成功？
              ├─ 否 → 等对端 Credit 触发 onCredit
              └─ 是 → TX BUSY，调度 now + send_latency
                            ↓ txEvent
                       sendReserved → TX IDLE → 尝试下一条
```

信用在开始占用输出序列化资源前预留，不能先占满输出端口、再等待未知接收容量。
`send_latency=0` 受支持，但仍通过同一时刻的事件执行状态转移。

`onMessage()` 收到完成后核验 ID、主机号、地址、长度、请求/响应类型和状态，
然后将读数据拷贝到保留的原始 Packet，调用原生 `makeResponse()`。需要上游响应
的 Packet 进入 `responseQueue`，由 `responseEvent` 调用 `sendTimingResp()`。
如果上游拒绝响应，则等待 `recvRespRetry()`；原事务继续占据有界 `pending`
容量，避免把已完成响应积成无限队列。腾出请求容量后通过 `sendRetryReq()`
通知上游重试先前被拒绝的请求。

脏写回等不要求上游响应的写请求仍有 wire `WriteResp`，用于回收资源；主机不会
凭空给它制造一个上游没有期待的响应。CleanEvict/WritebackClean 没有内存侧修改，
在本地完成。`freeze()` 拒绝新请求，但允许已有事务继续完成和排空。

`sync=False` 下还提供阻塞的 atomic/functional 功能路径：直接发送并在
`pollFunctional()` 中等完成，不在阻塞的函数栈中等待本地未来 `txEvent`。
它返回 1 tick，**不是准确访问时延**。`sync=True` 时显式拒绝 atomic/functional
访问，防止将这种功能路径误当成同步时序结果。

## 5. 交换机：独立收包，共享下游输出仲裁

交换机 `Switch::onMessage()` 按上游入端口绑定 `host`。它不会相信请求自行声称
的任意主机号。两个主机都可以使用本地事务 ID 1；交换机再分配全局 ID：

```text
switch transaction ID → 入端口、原主机 transaction ID、host、地址、长度、操作类型
```

下发请求中的 ID 改成交换机 ID。设备响应使用这个 ID，交换机由表项确定返回端口，
在发布回程消息时恢复原主机 ID。因此，来自不同主机的同值 ID 不会混淆。
事务表上限为 `host_count × queue_depth`，未知响应、重复完成和重复在途源事务
都会报错。

每个输出端口拥有自己的状态机、一个可复用事件和按输入端口划分的候选 FIFO。
候选包的 `ready = arrival + route_latency`。输出空闲时，对当前已就绪候选按
round-robin 选择一个，预留信用，再占用 `send_latency`。完成发布后才返还原
入端口的 RX 信用，随后尝试下一个候选。

因此，两个上游端口可在同一模拟时刻独立接收；去往同一个下游端口的请求仍需仲裁、
依次占用该输出。不同上游回程输出彼此独立，能够并行发送。当前延迟是固定消息
序列化时间，没有依据负载字节数自动计算真实 THLink 链路带宽。

## 6. 内存设备：转换 DPA，使用本地原生 timing 后端

设备 `MemoryDevice` 为每个有效请求创建新的本地 `Request`、`Packet` 和
`BackendState`，使用设备自己的 `System::getRequestorId(this)`，而不是复制
主机进程内的 requestor ID 或地址。普通 `ReadReq/WriteReq` Packet 还显式标记
SimTHLink 的 `M2SReq/M2SRwD`；响应侧映射为 `S2MDRS/S2MNDR`。

当前静态分区的地址计算为：

```text
DPA = backend_base + host × size_per_host + (HPA - window_base)
```

例如两台主机都访问 HPA `0x100000000`，`size_per_host=16MiB`、
`backend_base=0` 时，Host 0 对应 DPA `0x0`，Host 1 对应 DPA `0x1000000`。
这两个 OS 访问各自私有分区，**没有实现跨主机共享缓存一致性**。设备核验主机号、
HPA 范围、长度和地址溢出；设备 trace 的 `aux` 字段记录转换后的 DPA。

实际内存后端通过 `mem_side` 原生 `RequestPort` 连接，可配置 `SimpleMemory`
或合适的原生 timing 内存控制器。本轮确定性测试使用延迟 30ns 的 `SimpleMemory`。

```text
收到请求 → Operation + requestQueue
               ↓ issueEvent，arrival + request_latency
          mem_side.sendTimingReq(local Packet)
               ├─ false → 保留 Packet，等 recvReqRetry
               └─ true → 等后端响应；不通过轮询反复重试
                                  ↓ recvTimingResp
                    用 BackendState(transaction) 找回 Operation
                    生成 wire response，设置 response ready 时刻
                                  ↓ txEvent
                    reserveTx → send_latency → 发布 response
                                  ↓
                    releaseRx 原请求信用、删除 Operation
```

后端响应可乱序返回，设备依靠 sender-state 中的 ID 关联，不依赖“当前只可能有一条
请求”的假设。输入信用一直保留到响应发布完毕，因而在途后端操作和待发响应的
总量也被 `queue_depth` 约束。

## 7. 时间同步、输入 gate 与业务事件

传输层 `Fabric` 的事件与模型事件处在同一个 gem5 事件队列：

| 事件 | gem5 优先级 | 工作 |
| --- | --- | --- |
| `syncEvent` | -80 | 发布同步时间界限，必要时固定当前 tick 等待队列容量 |
| `gateEvent`，事件名后缀 `.io` | -70 | 轮询所有输入，取得各端口的安全推进界限，分发到期业务 |
| 主机/交换机/设备业务事件 | 0 | 仲裁、序列化、内存请求、上游响应等 |

同一 tick 内较小优先级先执行。`gateEvent` 不是交换机时钟，也不是“每 10ns
才处理一次业务包”的采样器。它是跨进程因果关系的入口检查。

以 `L=link_latency`、`I=sync_interval` 表示参数。所有同步节点必须使用
1ps tick，并满足 `L>0`、`I>0`、`I<=L`。发送方在本地时刻 `t` 发布的消息由
Base 协议标记到达时刻 `t+L`。SYNC 不承载读写操作，它让接收者知道该有向
队列的后续消息不可能越过已发布的时序界限。

### 在固定 tick 等到安全，而不是让模拟时间偷偷前进

`processGate()` 在时刻 `t` 会反复扫描**所有端口**：

1. 用 `InPoll(now)` 收取时间戳不晚于 `t` 的消息，复制到本地 staged 存储并
   返还物理 ring 槽位；Credit 可唤醒输出事件，业务消息暂不进入模型回调。
2. 刷新待发消息和需要发送的 SYNC。
3. 检查每个输入的下一时间界限。只有所有输入都已证明 `upper > t`，本次
   gate 才可以结束等待。
4. 将本 tick 收集到的业务消息按时间戳、入端口、端口内顺序稳定排序，再调用
   `onMessage()`，最后把下一次 gate 调度到各输入界限中的最早时刻。

如果某一对端现实中运行较慢，回调停留在当前 `curTick()` 的循环中；它会继续
扫描其他端口并让出真实 CPU 时间，不返回 gem5 主循环。因而本进程后续 tick
的 CPU、交换或内存事件不能越过这个 gate。墙钟 timeout 会把失去进展报告为
错误，不会为了继续运行而跳过同步。

尤其是，收到一个时间戳恰好等于 `t` 的 SYNC 后仍不足以结束 gate；必须继续
取得该口更大的界限。发送方可能先发布这个 SYNC，再发布同样到达时刻的数据。
等待严格的 `upper > t`，结合 FIFO 发布顺序，保证不会把同 tick 后发的数据
遗漏到后一个 tick。多端口先收齐、再稳定分发，也让两个同时到达的请求以确定的
次序进入仲裁，避免由宿主操作系统调度决定胜者。

### 前 100ns 没有业务，仍有哪些事件

默认空闲配置 `L=I=10ns` 时，启动会在 0ns 调度 SYNC 和 gate；对端的首个
SYNC 界限是 10ns。之后空闲期仍会有 10、20、30……100ns 的同步/输入检查。
这些事件来自同步协议，不表示交换机做了有负载的路由或内存操作；没有请求时不会
凭空产生 `issueEvent`、输出序列化事件或后端访问。

一旦出现非整周期消息，gate 可以被调度到该精确时间戳。例如发送方在 95ns 发包、
`L=10ns`，包应在 105ns 到达；接收者读到这个队首时间戳后，将 gate 调度到
105ns，而不是量化到 110ns。空闲 SYNC 的间隔不等于业务包的时间分辨率。

正常数据发布也会更新下一 SYNC 截止时刻，所以有流量后的 SYNC 日志不要求仍然
严格落在原先的 10ns 整数网格。确定性验证比较业务事件、数据与结果，不要求
机会性 SYNC 数量或真实轮询次数完全一致。

## 8. 信用、物理 ring 与本地存储上限

队列 ownership 和事务 Credit 是两层约束。接收方将完整消息复制到 staged
存储后立即 `InDone()`，返还的是一个物理 ring 槽位；此时仍占用一个数据 RX
credit，直到模型调用 `releaseRx()` 才真正允许发送方再占用接收业务容量。

握手交换并要求各端配置相同的 `queue_depth`，使主机在途上限与交换机事务表
预算一致；不同深度会在握手时明确拒绝。`reserveTx()` 成功会消耗一个对端 credit；没有 credit
就暂停该输出，等待 `Credit`，不会继续生成无限量业务消息。控制 Credit 不再
消耗业务 credit，否则“返还信用本身也要等信用”会形成死锁。

容量边界是：

- 主机：所有在途及等待上游接收的响应共同占用至多 `queue_depth` 个 pending。
- 交换机：每个输入最多占用 `queue_depth` 个 RX；事务映射至多
  `host_count × queue_depth`；转发完成才归还对应输入容量。
- 设备：至多 `queue_depth` 个 Operation，覆盖等待后端、后端在途和响应发送。
- 每条有向 ring：固定 `ring_entries`，满时同 tick 轮询、释放可接收槽位并等对端。

此外，未来时间戳的 SYNC 在时间未到时不能被消费。传输层要求：

```text
ring_entries >= 4 × queue_depth + 8 + floor((L - 1) / I)
```

其中 tick 是整数。最后一项为一个链路延迟内的额外 SYNC 留空间，防止选择很小
的 `I` 后，双方在还未到可收取这些 SYNC 的时刻就把 ring 填满并互相等待。
默认 `L=I` 时就是 `4 × queue_depth + 8`。

## 9. 两台主机 100ns 同时读的完整时间例

确定性测试使用：主机发送延迟 0ns；每跳链路 10ns；交换机路由 10ns、每输出
序列化 10ns；设备请求/响应处理延迟均为 0ns、输出序列化 10ns；后端
SimpleMemory 延迟 30ns。队列深度至少为 2。

| 步骤 | Host 0 事务 | Host 1 事务 | 争用或并行关系 |
| --- | --- | --- | --- |
| 主机接受、发布读请求 | 100ns | 100ns | 两个独立发送端 |
| 交换机收到请求 | 110ns | 110ns | 两个上游输入同时接收 |
| 请求完成路由，具备输出资格 | 120ns | 120ns | 此时只有一个下游输出 |
| 下游输出序列化 | 120～130ns | 130～140ns | 初始 RR 先选端口 0 |
| 请求到达设备并提交后端 | 140ns | 150ns | 已经过下游排队和链路 |
| 后端完成 | 170ns | 180ns | 30ns 内存访问；默认带宽足够支持间隔 10ns |
| 设备输出序列化 | 170～180ns | 180～190ns | 设备上游也只有一个输出 |
| 响应到达交换机 | 190ns | 200ns | 加一跳 10ns |
| 交换机回程路由完成 | 200ns | 210ns | 各自等待 10ns |
| 对应上游输出序列化 | 200～210ns | 210～220ns | 使用两个独立输出端口 |
| 主机收到响应 | **220ns** | **230ns** | 再加一跳 10ns |

这不是把每个业务阶段都塞进 `ioEvent`：110ns 是输入 gate 将请求交给交换机；
120ns 的输出事件开始仲裁/序列化；130ns 的同一个可复用输出事件结束第一包
并开始第二包；140ns 的设备输入 gate 又触发本地后端请求事件。每类事件只负责
自己的状态转换。

`queue_depth=1` 时第二个请求还要等待设备返还信用，所以上述 230ns 并不是该
参数下的预期值。深度 1 用于验证容量压力和重试，不能仍按深度 2 的流水假设
断言首读时刻。

## 10. 代码定位

| 文件或入口 | 职责 |
| --- | --- |
| `src/simbricks/THLinkFabric.py` | 三种 SimObject 的参数、端口及导出方法 |
| `src/simbricks/THLink_transport.hh` | 私有 wire ABI、角色、传输基类和每链路状态 |
| `Fabric::init()/startup()` | 并行链路握手、mmap、协议参数检查和事件启动 |
| `Fabric::flush()/pump()` | ownership 安全发布、按到达时间收取、Credit 与 staged |
| `Fabric::processSync()/processGate()` | 同步消息和多端口安全推进 |
| `Fabric::dispatch()` | 稳定排序和模型消息回调 |
| `Fabric::checkStop()`、析构函数 | 排空后协调退出、fd/mmap/监听路径清理 |
| `src/simbricks/THLink_models.hh/.cc` | 主机、交换机、内存设备的业务模型 |
| `HostAdapter::timingRequest()/processTx()/onMessage()` | 主机 Packet 保留、发送和完成 |
| `Switch::onMessage()/processOutput()` | ID 映射、每输出仲裁、回程恢复 |
| `MemoryDevice::onMessage()/issueRequests()/backendResponse()` | DPA、后端请求/重试/响应 |
| `src/simbricks/THLink_test.hh/.cc` | 不依赖 Linux 的确定性 native timing 请求源和逐字节校验 |
| `tests/simbricks/THLink_fabric.py` | 单个测试角色的 gem5 配置 |
| `tests/simbricks/THLink_fabric_runner.py` | 启动四个真实进程、正反向验证、跨场景比较 |

## 11. 构建和确定性验收

在本机源码布局下：

```bash
cd /home/jiake/project/SimTHLink-main
SIMBRICKS_ROOT=/home/jiake/project/simbricks JOBS=1 bash scripts/build_simbricks.sh
```

随后运行：

```bash
python3 tests/simbricks/THLink_fabric_runner.py \
  --gem5 build/X86/gem5.opt \
  --output output/validation/simbricks-THLink-fabric
```

默认运行深度 2、深度 1；每种深度运行正常、Host 1 晚启动 200ms、Host 1 在
模拟期间暂停真实时间 200ms 三个场景。每台主机先在 100ns 读零值，再写入
16 个地址，最后逐字节读回。两台主机使用相同 HPA、不同数据模式，覆盖窗口
两端，以检查静态分区和 ID 隔离。突发请求超过队列深度，以覆盖原生 request
retry 和传输 backpressure。深度 2 还逐阶段检查上表的准确 tick。

runner 比较同一深度三个场景的业务轨迹、请求源事件和模型结果，要求实际进程
启动速度或中途墙钟暂停不会改变虚拟结果。默认还运行错误主机号、越界 HPA
两个负面场景，要求明确失败。只有完成全部断言才输出
`SIMBRICKS THLink FABRIC FOUR-PROCESS PASS` 并生成总 `summary.json`。

每个角色输出 `fabric.jsonl` 和 `result.json`，包含业务计数、在途队列、显式
`idle` 和原始 transport 计数。`verified.json` 保存确定性比较使用的语义结果；
transport 轮询/机会性 SYNC 计数保留用于诊断，但不参与跨墙钟场景的等值比较。

## 12. 当前范围与明确不支持的内容

- 当前是固定分区、固定连接的 THLink.mem 事务模型，不实现标准 HDM decoder
  配置流程、Fabric Manager、动态容量管理或完整 MLD 设备管理。
- 不实现 THLink.cache、跨主机缓存一致性、目录协议、原子操作、LL/SC 或 locked RMW。
  masked writes 明确拒绝；单消息数据上限 64 字节，未实现分片和重组。
- 不模拟真实 THLink flit/CRC、重传、链路训练、功耗及按数据量计算的链路编码开销。
- 交换机只有一个下游设备；任意交换层级、多下游地址路由和热插拔不在本轮范围。
- 检测到未知/重复/不匹配响应、非法主机、越界地址或后端错误时终止，未实现
  标准化错误响应和故障恢复。
- 不支持带在途外部连接的 checkpoint/restore，也不保证兼容未匹配 wire 版本的
  其他二进制。现有普通 SimBricks Ethernet/PCI/Mem 接口仍是各自独立的协议。
- KVM 无同步路径只验证功能；完整 Linux 同步 timing 结果必须单独通过相应运行
  验收，不能由确定性请求源通过直接推导。
  gem5 KVM 的 MMIO 路径会把客体访问转成普通 ReadReq/WriteReq，不能完整保留
  客体 LOCK/cmpxchg 的原子元数据，因此本例只用于单 CPU、隔离分区的读写检查，
  不能凭 KVM 功能测试推导跨主机原子语义。原生 timing 路径能识别的 Swap、
  LL/SC、原子算子和 locked RMW 均明确拒绝，防止误降级为普通读写。
  经典缓存发出的可缓存、对齐 `ReadExReq` 取行是例外：它可能继承原 Request
  的历史原子标志，但当前包只取整行，原子操作由主机缓存/MSHR 在回程完成。
  适配器允许这种普通取行，并保留原 Packet/Request，不清除上游还需使用的标志。

本实现没有修改 CPU 或 ISA。新增业务模型和传输层均位于 `src/simbricks/`，
通过构建注册和新配置接入。完整 Linux 示例保留已有 THLinkBridge，用独立 PCI
兼容前端和 HostAdapter 替代该示例主机本地的 THLink 数据后端；原始本地
THLinkMemCtrl 和已有 THLink 路径继续保留。

## 13. 2026-11-26 实际验收记录

本轮在 `codex/simbricks-gem5-23.1` 分支构建，gem5 版本仍为 23.1.0.0。
最终支持路径回归使用编译时间 `Nov 26 2026 00:47:06` 的二进制。

| 验证集 | 结果 | 输出目录 |
| --- | --- | --- |
| 深度 2/1，各 baseline、晚启动 200ms、暂停 200ms；三项负向测试 | 9 项通过 | `output/validation/THLink-fabric-final` |
| 深度 8/2/1，每主机 128 写 + 128 读 + 初始读 | 3 项通过 | `output/validation/THLink-fabric-stress-final` |
| I=5ns、最小 ring 17/13、深度 2/1；三项负向测试 | 5 项通过 | `output/validation/THLink-fabric-short-sync-final` |
| 四进程读取同一纯文本 stop Tick，实际在同一 Tick 退出 | 1 项通过 | `output/validation/THLink-fabric-coordinated-stop-final` |

18 项执行全部通过。三类负向输入是错误主机号、越界 HPA、无法容纳 SYNC
lookahead 的小 ring。它们应被明确拒绝，不是被忽略后继续仿真。
协调停止测试发布 `1025000000` ps，四进程均在该 Tick 因
`THLink fabric coordinated stop` 退出。

压力测试各主机均完成 257 笔事务；交换机和设备均完成 514 笔。
设备两分区读计数为 `[129, 129]`、写计数为 `[128, 128]`，所有模型空闲，
无残留事务，链路信用全部归还。深度 2/8 的初始响应为 220/230ns；深度 1
因下游信用限制为 220/290ns。逐字节检查测试数据，而不只比较事务数量。

原有 Ethernet 双进程、Ethernet 三进程多适配器、BasicMem 双进程读写以及
本地 THLink ASIC/FPGA smoke 回归亦已通过，结果保存于
`output/validation/THLink-fabric-regression`。它们验证原有路径未受本轮接入破坏。

完整 Linux 的启动、客体 ROI 和失败边界请看完整系统文档与对应
`THLink-fs-*/summary.json`，不能把本节无 CPU 的确定性请求源测试当成 Linux 已通过。
