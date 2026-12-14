# FLIT／链路模型审计与最小实验设计

> 本文是本轮集成前的实现快照。审计之后已新增生产槽位引擎和真实系统实验；当前能力与
> 限制以 [集成模型说明](THLink-flit-integrated-model.md) 为准。保留本文用于解释旧基线。

审计日期：2026-12-10。依据当前工作区实际源码；工作区已有未提交的池化、共享和实验
改动，本审计未修改这些实现，也未执行新的模拟。以下“已实现”仅指实际运行路径，
“拟新增”不代表已经有实验结果。

结论：**当前是 THLink.mem 消息语义模型，带逐端口排队、分类信用和每消息一个 256B 的
序列化预算；尚不是能够研究合法 Slot packing／unpacking／rollover 的 FLIT 格式模型。**
把 `send_latency` 改小可以研究带宽预算敏感性，但不能据此宣称测出了打包算法收益。

## 1. 实际对象和计费单位

```text
一条 Transaction
    ↓ pbr::encode()
一个 128B SimBricks Message（固定含一个64B data数组）
    ↓ 端点或交换机出口独占 send_latency
一个“按256B计费”的语义 FLIT
    ↓ Fabric::flush() 加 link_latency 时间戳
下一跳收到整个 Message，直接 pbr::decode() 还原 Transaction
```

- `THLink_pbr_protocol.hh:40–54` 的 `Transaction` 是普通 C++ 结构，保存 Tag、地址、
  LD/PID、BE、部分一致性字段和数据；不是规范 wire message 的位级布局。
- `THLink_pbr_wire.hh:15–38` 把**一条** Transaction 编入**一个** Message。`context`
  用私有 ABI 装字段，未传输规范 G/H/HS 槽数组。`THLink_transport_message.hh` 的 Message
  通过 `static_assert(sizeof(Message)==128)` 固定大小，进程间不传指针。
- `THLink_pbr_protocol.hh:192–230` 的 `Flit` 仅保存一个 Transaction；常量为 256B，
  HBR/PBR 分别按 16/32B 保守 header budget，64B data budget，另有固定开销。
  **`headerBytes()/dataBytes()/unusedBytes()` 当前只见于独立单元测试，不参与生产
  调度、准入、传输或实际输出统计。** `GeneralSlotBytes=16` 也没有生产槽操作。
- `flitSerializationTicks(bandwidth)` 也是可用的预算帮助函数，当前仅在单元测试调用。
  运行时 Host/Switch/Device 直接使用配置的 `send_latency`；并不在运行时根据 G/H/HS
  编码位数、有效数据字节数或协商速率自动计算它。
- 实际可用的 256B 统计主要是 `flits_sent` 或端口 `sent * Flit::WireBytes`。
  当前假设下它们等于所计方向上的消息数／消息数×256，而不是一个真实 packer 的装箱结果。

因此，128B 信封小于 256B 不构成模拟带宽优化；前者是宿主传输表示，后者是虚拟链路
计费单位。两者不应混作链路利用率的分子或分母。

## 2. 已在运行路径中存在的行为

| 行为 | 实际实现 | 可测的真实模型效应 | 具体边界 |
| --- | --- | --- | --- |
| 主机消息排队 | `PbrHostAdapter::txQueues` 和 `auxiliary` | 排队、请求背压、BI/写回与普通流量竞争 | 没有“当前部分填充的 FLIT”或聚合等待窗口 |
| 主机端口发送仲裁 | `processTx()`，逐消息类 round-robin，auxiliary 优先于同类普通队头 | 信用不足跳过该类、单端口忙状态、必要写回独立推进 | 一次只选择一条消息，按固定 sendLatency 发射 |
| 设备响应排队 | `responseQueues[6]`、`PooledMemoryDevice::processTx()` | NDR/DRS/BI 各自准入，独立排队与信用阻塞 | 两条可合并响应仍分别占两次256B预算 |
| 交换机输出队列 | 每出口 `inputs[ingress * CreditClasses + outputClass]` | 同出口多入口／多类竞争，队头阻塞与 RR 仲裁 | 不是一个真实输入 FLIT 的拆解结果；队列元素是完整消息信封 |
| 交换机路由处理 | `onMessage()/forward()/queue()` | HPA/PID/LD/BI-ID 转换、按目的出口转发，`ready=curTick()+routeLatency` | 路由解码和内部处理合并为一次固定延迟，没有逐槽解码流水 |
| 每个交换机出口独立发送器 | `processOutput(output)` 中每出口各有 busy/event | 各出口可并行，单出口按 sendLatency 串行 | 没有共享 crossbar 带宽、每输入读带宽、fabric cell 搬运或独立转发延迟 |
| 分类信用 | `Fabric::reserveTx()`／`releaseRx()`，v3六类独立池 | 真正有界的每链路消息资源；信用不足会停止发送 | 每条消息消耗一个对应池的单位，不是规范所有 message/data/FLIT 资源的精确实现 |
| 信用返回与接收占用 | 交换机转发结束后释放原入口；设备操作最后响应发送后释放请求；主机按响应处理释放 | 停留时间与端到端背压会影响窗口、拥塞和前进性 | 资源生命周期是本模型选择，不能自动等同产品接收缓冲的硬件容量 |
| 固定序列化占用 | 各端 `*_tx_start` 到发射事件间隔为 sendLatency | 同一出口发射率受限；请求、数据和完成消息都计同样256B时间 | 没有bit/lane/64B半块传输，也没有接收半个FLIT后即可开始解码的事件 |
| 传播和保守同步 | `Fabric::flush()` 的 timestamp=now()+latency，`processGate()` 取得安全输入时刻再分发 | 真实跨进程时间戳、传播预算、同步顺序与确定性 | 宿主共享内存轮询时间不是模拟传播时延；sync interval不是packer超时 |
| 全双工方向 | 相邻节点各自的 TX 状态与 SimBricks双向环 | 两个方向可以分别推进 | 不是逐位复用、链路训练或物理电气模型 |

关键代码位置：

- [主机 TX](../src/simbricks/THLink_pbr_host.cc)：`processTx()`，当前约289–336行。
- [交换机排队与 TX](../src/simbricks/THLink_pbr_switch.cc)：`queue()`、`processOutput()`，约270、408行。
- [设备 TX](../src/simbricks/THLink_pbr_device.cc)：`processTx()`，约651行。
- [传输／信用](../src/simbricks/THLink_transport.cc)：`reserveTx()`187行、`releaseRx()`213行、
  `flush()`230行、`pump()`258行、`processGate()`392行。
- [语义 FLIT budget](../src/simbricks/THLink_pbr_protocol.hh)：`Flit`200行。
- [一消息信封编码](../src/simbricks/THLink_pbr_wire.hh)：`encode()`15行。

行号会随后续编辑变化，符号名是更稳定的查找入口。

额外应区分：Credit 和 SYNC 是模拟器自己的传输记录。Credit 经过传播时间，但没有再占
一个普通消息的 sendLatency，也没有与真实 THLink FLIT 的 credit update 字段共同打包。
当前它们可用于正确限制所选抽象资源，不足以评价真实 credit 编码开销。

## 3. 尚未实现，不能直接用现有计数声称已经研究的项目

| 项目 | 当前状态 | 实验上容易产生的误判 |
| --- | --- | --- |
| G/H/HS 槽及槽格式编号 | 无 Slot 类型、fmt 位图、字段截短／零扩展／合法组合查表 | 把C++对象大小或16B常量当作规范消息编码长度 |
| 一个 FLIT 装多条消息 | 无消息数组、多个头或共享数据槽 | 按“消息数=FLIT数”推导优化packer的利用率 |
| packer 聚合策略 | 无等待窗口、装满／超时／优先级flush原因 | 把sendLatency或syncInterval扫参称作聚合超时实验 |
| 纯数据槽隐式归属 | 完整64B数据直接附在消息结构中 | 把交换机完整事务转发称作已经验证逐数据槽路由 |
| 跨 FLIT 数据／BE／trailer／rollover | 无剩余数据槽数、跨FLIT解析上下文或trailer状态机 | 声称已经验证packed write在剩余槽不足时的行为 |
| 接收逐槽解码与反压 | 收到信封后一次还原完整消息 | 用现有routeLatency扫描证明unpacker吞吐或拆槽代价 |
| 交换机拆解／按出口重新打包 | 只有逐消息语义字段转换，出口仍一消息一信封 | 把重编码C++字段称为真实repacking收益 |
| store-and-forward / cut-through 选择 | 当前在整消息序列化完毕、整信封到达后处理；无部分到达事件 | 仅减routeLatency就宣称cut-through |
| 68B／256B协商与低延迟模式 | 无模式协商；本路径固定256B预算 | 仅除以68/256比例冒称支持68B模式；尤其BI不支持68B |
| 完整CRC/FEC、重放、链路训练、IDE／ARB/MUX | 未建模其编码算法、缓冲、错误或调度 | 把固定overhead预算或字段命名当成功能实现 |
| 规范精确BE成本 | byteEnable在私有信封中传输，未产生规范BE/trailer槽 | 小写省略数据字节就误算线上利用率；BIConflict保留零也不能算应用有效载荷 |

`Flit::unusedBytes()` 是保守估算工具，不应作为论文的规范槽利用率数据来源；生产路径
甚至没有调用它。特别是 PBR header budget=32B 是估算，并非宣称某消息必占两个实际槽。

## 4. 共同的最小实现基础与对照要求

未来对比前，先保留现有一消息模型作为清楚标记的参考，并增加一层可替换端口引擎：

```text
消息队列 → 准入/消息类调度 → SlotEncoder / Packer
          → TxFlitFIFO → 端口Serializer → SimBricks
SimBricks → Flit到达/片段到达 → Unpacker → 完整消息或可路由片段
```

所有物理端口，包括 USP/DSP/FPort 和 Host/Device port，都应拥有独立 TX/RX packing
与 rollover 状态。共用编码实现可以，但不能把不同物理端口的序列化占用混成全局锁。

建议内部数据至少区分：

```cpp
MessageDescriptor { msg_id, opcode, fields, data_ref, required_resources }
SlotDescriptor    { slot_kind, slot_format, owner_msg_id, data_offset, valid_bits }
FlitDescriptor    { local_flit_id, format_profile, slots, physical_bytes, flush_reason }
RxAssembly        { decoded_headers, ordered_data_owners, bytes_remaining, trailer_state }
```

`owner_msg_id` 是模拟器内部的验证辅助信息，不能被解释成规范纯数据槽上新增的线上标识。
Unpacker 必须用合法头／数据顺序和跨FLIT状态恢复归属；检查器再用该辅助身份核验。

SimBricks私有128B单消息信封不足以直接承载任意多消息FLIT，应升级版本化接口：可选择
一个可序列化的FLIT信封，或多个承载同一FLIT的宿主记录。无论如何，宿主记录数不能
变成虚拟FLIT数、序列化次数或规范credit消耗；禁止跨进程传原始C++指针。

公平对照需固定：输入消息语义、地址/目标分布、数据与BE、源端**offered**产生时刻、
拓扑／路由、信用容量和后端配置。记录 offered/accepted 差别，不能把背压后实际接收
时刻相同冒称源流量相同。先用私有只读消息+确定性后端隔离网络效应，再用真实CPU闭环
负载评价最终程序收益；CPU闭环下packing改变完成时间后会自然改变后续请求时刻，不能
要求它们仍是逐时刻相同轨迹。两类实验应分开报告。

共享一致性消息还具有因果依赖：不能固定重放一串旧BI/BIRsp/MemWr而跳过真实DCOH和主机
状态机，却称为完整共享性能。首个packing实验宜用私有路径；共享实验固定应用和初态，
允许合法消息流随时序变化，并完整记录变更。

## 5. 三组最小对照

### A. 装槽收益与聚合等待：同一只读轨迹，比较三种打包策略

固定：同一个 Host→Switch→Device 路径，同一批 N 个64B缓存行读，固定地址序列和
生成时刻，固定返回数据和后端；先用确定性服务时间，且让burst大于队列窗口。

对照：

1. `single-message`：现有一消息一个256B预算，明确这是参考策略。
2. `legal-pack-immediate`：在合法槽组合、消息排序和可用资源内尽量装当前可用消息，
   不为未来消息刻意等待；实际准备发送时即flush。
3. `legal-pack-bounded-wait`：相同编码与调度，仅增加有上限的聚合窗口。

做三档同一流量家族：稀疏、短burst、持续高offered rate；每档在三策略间保持轨迹完全相同。
必须保证发送器调度语义允许同tick消息先入队再决定flush，避免事件优先级暗中改变策略。

主要问题：多少物理FLIT被省下？排队与packer等待会不会抵消序列化收益？低负载P99是否变差？

新增计数：每方向flit_tx、messages_tx、messages_per_flit分布、header/data/BE/空槽数、
pack_wait_sum/p50/p95/p99、flush_full/timeout/no-more-ready/credit/ordering各原因、
serializer_busy_ticks、每类credit_stall_ticks、端到端p50/p95/p99。

插入点：在Host `processTx()`、Device `processTx()`选择候选之后、当前schedule(sendLatency)
之前加入共同Packer；FlitFIFO成为Serializer输入。接收端在`onMessage()`前插Unpacker。
不得把一个含多个消息的FLIT只消耗一个Req credit而忽略其余消息资源。

### B. 跨 FLIT 数据关联：同一混合轨迹，比较合法padding与rollover

固定：同一端口、同一组完整写/部分写/读响应，至少包含有64B数据和BE trailer的消息；
先预置前导头/数据，使下一条消息在某个FLIT余量不足的边界到达。固定消息与内容、到达时刻、
资源容量和后端合并语义，避免把数据内容或部分写比例也一起改变。

对照：

1. `legal-no-rollover`：只采用所选规范profile允许的不跨FLIT放置方式，余量不够则合法填空并
   从后续FLIT开始该消息；不能使用规范不允许的头/数据顺序。
2. `legal-rollover`：保持相同消息次序与编码选择，允许规范许可的数据／trailer延续，显式保存
   RxAssembly状态。其他条件不变。

两个小场景已足够形成因果闭环：无背压、在续传前恰好施加一次接收背压。若所选profile某类
消息没有padding-vs-rollover的合法二选一，则换成允许的消息组合，不能为对照造非法wire流。

主要问题：rollover减少多少空槽／FLIT？跨FLIT上下文占用、续传阻塞与尾延迟增加多少？
完整写及BE合并结果是否完全一致？

新增计数：rollover_messages、continuation_flits、active_assembly_peak、assembly_lifetime_ticks、
wait_for_continuation_ticks、trailer_slots、padding_slots、partial_write_bytes_enabled、
decode_errors/orphan_data/duplicate_data/missing_bytes、每条消息完成时刻与数据校验。

插入点：新SlotEncoder/Packer的装槽循环以及RX Unpacker的数据归属队列；信用准入必须覆盖
跨FLIT消息所需的头／数据资源。本组不能只在现有Transaction外加一个“rollover delay”。

### C. 交换机目的分流与重新打包：同一输入 FLIT 流，比较出口聚合和转发粒度

固定：Host输入的一批合法packed FLIT，包含去往两个设备的只读消息；同一拓扑、四表路由、
输入消息/slot顺序、offered时间与后端。分别选“全部同出口”及“交替两个出口”两条固定轨迹。
不要让一整只FLIT携带一个DPID替代其中各消息的路由。

第一对照隔离 **repacking**：所有模式先收齐输入FLIT，decode能力与内部搬运完全相同。

1. 出口一消息一个FLIT。
2. 出口按相同规则合法聚合多条消息，聚合超时固定（例如先取0）。

仅在第一对照成立后，再做第二对照隔离 **forwarding granularity**：固定相同出口packer，
比较收齐完整消息后转发与所选合法profile可支持的片段cut-through。需要明确片段到达事件、
内部仲裁粒度及资源占用。两项变量不可同时改变，否则收益来源不清。

主要问题：一个输入满FLIT分流后产生多少输出FLIT？出口聚合能恢复多少利用率？慢出口是否
阻塞快出口？消息数据跨FLIT时能否保持归属与所需顺序？

新增计数：每入/出端口flit/message/slot数、每输入FLIT的出口fanout、输出padding、
同出口可聚合候选数、per-egress queue residency、arbitration_wait、credit_block_ticks、
slow-port与fast-port的独立p99、内部fragment_bytes/cells_moved（仅真建模后记录）。

插入点：Switch `onMessage()`前的Unpacker → 每消息`forward()` → `queue()`描述符队列 →
`processOutput()`前的EgressPacker。四表路由可保留；原`routeLatency`需拆成或明确包含
decode/route/fabric阶段，不能在旧固定延迟外盲目再加一遍。

## 6. 统一插桩和结果判定

| 插桩位置 | 必存时间／计数 | 用途 |
| --- | --- | --- |
| 消息源与端口入口 | offered_tick、accepted_tick、message_id、class、target、data/BE摘要 | 确认各策略输入相同，区分源压力与背压 |
| Packer | first_candidate_tick、flit_ready_tick、flush原因、slot布局与消息成员 | 分离装槽、等待与空槽开销 |
| Serializer | start/end_tick、port、flit_id、physical_bytes | 测真实端口占用与FLIT发射率 |
| Transport | publish_tick、arrival_tick、同一虚拟FLIT对应的宿主记录数 | 不把宿主ABI开销当链路字节；检查传播只记一次 |
| Unpacker | first/last_fragment、header_decoded、message_ready、assembly_id | 测解码吞吐、跨FLIT等待和数据完整性 |
| Switch | route_ready、fabric_grant、egress_queue、egress_flit_id | 分离路由、搬运、出口竞争和重新装槽 |
| Backend | request/service/completion与原message_id关联 | 确认后端一致，区分网络收益与后端排队变化 |
| Endpoint完成 | data_ready、permission_ready、architectural_complete | 不把先到数据当共享访问已完成 |

现有trace已经提供host/device/switch的tx_start、wire_send/recv、部分请求/后端事件；可以在
现有一消息策略下离线估算某些阶段。它缺独立FLIT编号、slot布局和packer边界，因此无法
事后恢复未发生的packing过程。Tag会复用，不应单独作为整个trace的永久唯一ID；建议
内部message_id加入源接口及代次，wire字段保持标准约束。

利用率至少分开报告：

```text
物理载荷利用率 = 实际协议载荷字节 / 已发送物理FLIT字节
槽利用率       = 所选合法profile中有效占用槽位 / 可供使用槽位
应用有效效率   = 应用需要的数据字节 / 已发送物理FLIT字节
```

BE、保留零、头、trailer与协议开销分别计数；一次8B load取回64B时，64B线上数据和8B应用
需求不是同一分子。各阶段流水可以重叠，端到端延迟用事件依赖或关键路径解释，不把所有
资源busy时间直接相加。p99需足够样本并记录分位数定义；不能从几轮通信编造尾延迟结论。

最低验收：消息数量／顺序约束／数据校验一致，输入轨迹哈希一致，无孤立数据槽、越界字段、
重复完成或信用泄漏；最终所有assembly、flit FIFO和消息事务排空。合法槽组合需由所选
THLink规范版本的表驱动验证，并为边界FLIT、混合头、BE、跨FLIT、目的分流与信用阻塞构造
定向测试。共享应用仍须通过真实缓存/DCOH闭环，不以消息重放替代一致性。

## 7. 可立即诚实报告与需要后续实现的界限

当前可报告：固定一消息一256B预算下，端口排队、分类信用、路由/传播/序列化参数对
应用时延和流量的影响；本轮已有实验可以作为这类模型基线。

当前不能报告：G/H/HS利用率优化、slot packing算法比较、unpacking吞吐、跨FLIT状态代价、
交换机repacking或cut-through收益。这三组拟议实验需先完成相应编码/端口模型与验证，
不能从现有21组池化扫参或共享BI计数中推导出这些尚未实现的效果。
