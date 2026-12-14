# THLink 4.0 FLIT / Slot 实验的规范边界与可用构造

本文只给出可用于独立 packing/unpacking reference microbenchmark 的规范依据、合法输入和可验证构造。它不声称当前 gem5 / SimBricks 数据路径已经具备这些能力，也不把下面的无停顿构造当作真实应用性能曲线。

规范来源是用户附件 `pbr_THLink4.pdf`，Revision 4.0, Version 1.0, August 13, 2025。本文页码默认使用**正文印刷页码**；附件 PDF 的物理页码为印刷页码加 3。已核查 §4.3.2–4.3.7、Tables 4-14–4-19、Figures 4-43–4-45、4-66–4-75，以及相关事务字段和前进性规则。

## 1. 先纠正会使实验失真的基本单位

- Standard 256B FLIT 不是 16 个可任意放请求的 16B Slot。
- Slot0 是 **14B H-slot**；Slot1–14 是 **14 个 16B G-slot**，共 15 个消息／数据槽。
- 另有 2B PHY HDR、2B CRD、8B CRC、6B FEC；合计 256B。Figure 4-43，印刷 p.248 / PDF p.251。
- H-slot 消息预算是 108bit，G-slot 消息预算是 124bit；这两个数均**不包含 4bit SlotFmt**。14B/16B 是实际槽占用，不是消息净信息位数。
- `G14/H14/HS14` 是 **M2S RwD**，不是 S2M DRS。`G15/H15/HS15` 才是 S2M DRS。
- Slot 可能是消息头、隐式数据或隐式 trailer，不能认为每个 Slot 都有可独立识别的 Tag / Address / SlotFmt。
- 256B 模式只支持 64B 数据传输；不能把一次 8B store 变成只传 8B 的普通 MemWrPtl 数据负载。

实验必须把以下统计分开：请求数、消息数、消息头数、数据槽数、trailer 槽数、FLIT 数、wire bytes、64B 行数据字节、BE 选中的应用有效字节。只统计 `semantic_bits / wire_bits` 不能替代合法装槽。

## 2. Standard / LOpt / HBR / PBR 必须显式选择

| 配置 | Slot0 | Slot8 | PBR 支持 |
| --- | --- | --- | --- |
| Standard 256B | H：14B | G：16B | 支持 |
| LOpt 256B | H：14B | HS：12B | 不支持 |

LOpt 的 Slot7 有跨 128B 半部的物理布局；Slot8 的 HS 物理布局也有拆分。Table 4-16 与 §4.3.2 明确：**PBR 不使用 LOpt，因此没有 PBR HS-slot**。不能在 PBR 上人为引入 HS，制造“短头收益”。

首个微基准固定 Standard 256B；LOpt、分段校验与 64B/128B 内部流水另立实验。协议说明中提到“64B link-layer datapath 每周期处理四槽”是实现注记，不是所有设备必须采用的周期数。

## 3. THLink.mem 可用的基本头格式

下表为 Tables 4-14–4-16 的子集，长度是有效消息格式所占位数，不含 SlotFmt。

| 格式 | HBR | PBR |
| --- | --- | --- |
| G4 | 1 M2S Req，100bit | 1 M2S Req，120bit |
| H4 | 1 M2S Req，100bit | 1 M2S Req，108bit transmitted / 120bit reconstructed，须零扩展 |
| HS4 | 1 M2S Req，92bit transmitted / 100bit reconstructed，须零扩展 | 不存在 |
| G5 | 3 M2S BIRsp，120bit | 2 M2S BIRsp，104bit |
| H5 / HS5 | 2 M2S BIRsp，80bit | H5：2 M2S BIRsp，104bit；无 HS |
| G6 | 1 S2M BISnp + 1 S2M NDR，124bit | 1 S2M BISnp，96bit |
| H6 / HS6 | 1 S2M BISnp，84bit | H6：1 S2M BISnp，96bit；无 HS |
| G7 | 3 S2M NDR，120bit | 2 S2M NDR，96bit |
| H7 / HS7 | 2 S2M NDR，80bit | H7：2 S2M NDR，96bit；无 HS |
| G14 | 1 M2S RwD，104bit | 1 M2S RwD，124bit |
| H14 | 1 M2S RwD，104bit | 1 M2S RwD，108bit transmitted / 124bit reconstructed，须零扩展 |
| HS14 | 1 M2S RwD，92bit transmitted / 104bit reconstructed，须零扩展 | 不存在 |
| G15 | 3 S2M DRS，120bit | 2 S2M DRS，96bit |
| H15 / HS15 | 2 S2M DRS，80bit | H15：2 S2M DRS，96bit；无 HS |

表中“3 S2M DRS”等表示该槽中的**最大消息头数**，不是 3 份数据也放在这 16B 内。每个有效的正常 64B 数据响应仍另需四个 G 数据槽。

适用方向也要检查。普通 Host→Type3 使用 M2S Req/RwD/BIRsp，返程使用 BISnp/NDR/DRS。Tables 4-14–4-16 标记的反方向 `D` 仅适用于支持 Direct P2P THLink.mem 的端口，不能把它当作任意端口都支持双向发起这些消息。

## 4. Zero extension 不是发现任意一段零就压缩

零扩展只省略规范指定的**尾部位置**。接收方依据固定格式在指定位置补零，不能任意跳过地址、Tag 或其他恰好为零的字段。

- PBR H14：Figure 4-67 的 G14 布局中 Byte14–15 必须全零，即 `CKID[12:8]`、TC 及这些字节中的 reserved 位全零。`CKID[7:0]` 仍正常传输，可为有效的非零编码。
- HBR H14：完整 13bit CKID 已在 H-slot 能覆盖的布局内；高 CKID 非零本身不妨碍 HBR H14。
- HBR HS14：必须按 Figure 4-66 的固定末尾 12 个消息位补零；不能用“G-slot 最后 12 个物理位”代替。
- PBR H4、HBR HS4 应按各自位图单独实现尾部检查，不能复用 H14 的 CKID mask。
- RSVD 与当前 reserved 的 TC 必须保持规定值。不能通过填非零 TC 或随机 RSVD 强制使用 G-slot。

### CKID 对照实验的额外前提

Tables 3-34 / 3-40 将 CKID 定义为可选的 target device-based data-at-rest encryption key index。其合法解释与设备配置、TSP 锁定和访问类型有关。

若使用 `CKID[12:8] != 0` 构造“不能进 PBR H14”的 MemWr/MemWrPtl：

1. 声明目标支持 CKID-based encryption，已配置并锁定相应 TSP 状态。
2. 选择落在目标支持并配置的有效 CKID 范围内、具有正确 key type 的 CKID。
3. 非 TEE MemWr 使用的 key type 等条件也必须符合 §11.5；不能只把一个整数塞入线上字段。
4. 若不模拟密码算法和管理握手，应明确说明从**预配置的有效安全状态快照**开始，只研究 pack/unpack 与链路占用，密码计算和安全管理流量不在本实验中。
5. 不实现上述配置语义时，可以把该样本称为“布局编码单元测试”，不能称为已验证合法的端到端 THLink 流量。

可用示例是合法配置范围中的低 CKID 与高 CKID，例如配置允许时 `0x001` 对比 `0x101`。数值只是例子，不意味着任意目标默认支持它们。

## 5. RwD 最小子集：一个头 + 四个数据槽 + 可选 BE trailer

建议首个微基准只支持：

- Standard 256B。
- 一个物理发送链路、一个有序消息流、一个最终目的地。
- MDH disabled；对于 RwD 本身一个格式本来就只有一个消息头。
- 正常全行 MemWr：TRP=0，64B 数据，四个隐式 G 数据槽。
- MemWrPtl：TRP=1，仍带 64B 数据，随后一个隐式 G trailer；低 64bit 为 BE，高位按规则置零；不启用 EMD。
- 若测试 8B BE，只研究未启用 host/initiator-side memory encryption 的配置；target CKID-based encryption 是另一层功能。Table 3-41 对 host-side encryption 下的 MemWrPtl 另有 BE 与加密边界对齐限制，不能从一个 target CKID 实验推断任意主机加密配置也合法。
- HBR 使用合法 LD-ID；PBR 使用合法 SPID/DPID；除指定 CKID 对照外其余字段固定合法值。
- 所选区域和 MemWr 元数据/SnpType 组合按 Appendix C 校验。最简单可先使用私有 HDM-H 的正常写路径；若使用硬件一致性共享区域，必须由主机已取得所有权，写回 SnpType=No-Op。

数据槽没有 SlotFmt、Tag、Address 或 PID。接收方靠先前有效头、头顺序和剩余数据／trailer 计数解释它们。不能让 TX 在带外附上 txnId，然后让 RX 直接读取这个 txnId 来证明“能解码”；独立 RX 应只使用 wire-format 信息和链路解析状态。

对 RwD 而言，TRP 所标记的 trailer **跟在本消息四个 Data Slot 之后**。TRP 不是所有消息中固定等同“有 BE”；例如 DRS 的 trailer 可用于 EMD，其打包位置另有规则。

## 6. 必须实现的 packing 合法性约束

依据 §4.3.4，不能只检查“总字节是否放得下”。

### 6.1 组内 tightly packed

四个组为 A=Slots0–3、B=4–7、C=8–11、D=12–14。相同消息类型的有效消息要遵守组内最先可用位置规则，槽内多个头也按最前有效位置紧排。

特别是，不允许在同一组先以 `H14 Valid=0` 表示某 RwD 因高 CKID 放不下，再以 `G14 Valid=1` 发送同类消息。规范明确禁止类似的 H/HS 零扩展失败留洞做法。

此外，对 G/H/HS12–15 数据头格式，**第一个消息的 Valid 必须为 1**。因此空 H-slot 应选合法的非数据头空格式；本 RwD-only 子集中可选 `H4` 且无有效 Req，随后 G14 承载 RwD。不要用无效 H14 当 NOP。

### 6.2 Rolling 128B 头数上限

Standard 256B 必须逐个检查 AB、BC、CD、DA：

```text
AB = 本 FLIT Slots0..7
BC = 本 FLIT Slots4..11
CD = 本 FLIT Slots8..14
DA = 本 FLIT Slots12..14 + 下一 FLIT Slots0..3
```

Tables 4-18 的 THLink.mem 上限：

| 消息头类型 | 每个 rolling 128B group 的最大消息头数 |
| --- | --- |
| M2S Req | 4 |
| M2S RwD-DH | 2 |
| M2S BIRsp | 3 |
| S2M BISnp | 2 |
| S2M NDR | 6 |
| S2M DRS-DH | 3 |

计数的是有效消息／有效数据头数，不是槽格式数。一个 G15 中 3 个有效 DRS 头应计 3。

DA 跨 FLIT，不能在每个 FLIT 开始时把所有合法性计数清零。LOpt 对 Slot7 的组归属有专门修改，本微基准不采用它。

### 6.3 Rollover 与 H-slot 准入

- H/HS 永不承载数据；跨 FLIT 的旧数据在下一 FLIT 的 G-slot 中继续。
- Tx 仅在 remaining data slots ≤16 时，才可在 H/HS 注入新数据头。
- Rx 保存剩余数据和 trailer 队列。新 FLIT 的 H-slot 可引入新头，但新头不能抢走先前数据头已确定顺序的后续数据槽。
- 同一行的四个 16B 数据块按 cacheline 顺序发送。
- 首个子集采用头后尽早发送数据的简单策略，不实现任意交错。

## 7. 可以逐槽核对的纯 MemWr 构造

以下固定 TRP=0、不启用 EMD、所有数据已准备好、credit 充足、无 IDE/MAC 插入、无其他消息竞争。`D(Wn,k)` 是 Wn 的第 k 个 16B 数据块。

### 7.1 HBR 或 PBR zero-tail：每 FLIT 三个写回

```text
S0       H14(W0)
S1..4    D(W0,0..3)
S5       G14(W1)
S6..9    D(W1,0..3)
S10      G14(W2)
S11..14  D(W2,0..3)
```

下一 FLIT 重复同样布局。AB 与 BC 各有 2 个 RwD 头，CD 与 DA 各有 1 个；H-slot 注入时没有旧 rollover。这个构造每 FLIT 正好容纳 3×64B=192B 行数据，按 256B wire FLIT 计为 75%。这是受限纯流的合法构造，不包含完整请求完成或应用时延。

### 7.2 PBR 高 CKID：H-slot 不能承载本流的 RwD

每 FLIT S0 使用合法的非 RwD 空 H 格式；将 `[G14头 + 4个G数据槽]` 连续铺满所有 G-slot。五个 FLIT 的头位置为：

| FLIT | G14 头所在 Slot | 入口 rollover |
| --- | --- | --- |
| F0 | 1、6、11 | 无 |
| F1 | 2、7、12 | 前一消息最后 1 个数据槽占 S1 |
| F2 | 3、8、13 | 前一消息最后 2 个数据槽占 S1..2 |
| F3 | 4、9、14 | 前一消息最后 3 个数据槽占 S1..3 |
| F4 | 5、10 | 前一消息 4 个数据槽占 S1..4 |

F4 结束时没有 rollover，下一轮重复。每个 rolling group 都不超过 2 个 RwD 头，G-slot 全部占用。

这个构造在五个 FLIT 中完成 14 个 MemWr，即 2.8 写／FLIT、179.2B 行数据／FLIT、70% 行数据／wire byte。它由明确的合法 Slot 构造达到，也是“全靠 G-slot 且每消息占 5G”的计数上界。

对于有限条消息，应按实际 drain 后的完整 FLIT 数计算。不能把 2.8 直接套到 N=1、2 的突发；也不能把这两个端点连成任意混合流的线性性能曲线。

### 7.3 MemWrPtl：BE 有效字节少，也不会缩小 64B 负载

不启用 EMD 时，每个 partial write 需要四个 Data G-slot 加一个 BE G-slot。

一种 HBR / PBR zero-tail 的两 FLIT 周期：

```text
F0:
  S0       H14(W0)
  S1..4    W0 Data
  S5       W0 BE
  S6       G14(W1)
  S7..10   W1 Data
  S11      W1 BE
  S12      G14(W2)
  S13..14  W2 Data[0..1]

F1:
  S0       H14(W3)        # 旧消息仍有2个数据槽+1个BE，满足H-slot准入
  S1..2    W2 Data[2..3]
  S3       W2 BE
  S4..7    W3 Data
  S8       W3 BE
  S9       G14(W4)
  S10..13  W4 Data
  S14      W4 BE
```

它完成 5 次 partial write／2 FLIT。若每次 BE 只使能 8B，应用有效写入是 40B，而不是 5×64B；两种统计都要报告。

PBR 高 CKID 的全 G 序列每消息占 6G；可以用每三 FLIT 7 个消息的连续构造验证。对应头位置为 F0 `{1,7,13}`、F1 `{5,11}`、F2 `{3,9}`，数据与 BE 依次延续，S0 均使用合法空非 RwD 格式。不要省略该构造需要的跨 FLIT trailer 状态。

## 8. 若增加读响应，H15/G15 必须单独验证

最小 DRS 子集可令 MDH disabled，在 H15/G15 的第一个头 Valid=1、其余头 Valid=0，再接四个 G 数据槽。256B 中允许只启用一个头，不适用 68B 模式“MDH 格式必须多于一个有效头”的旧规则。

启用 MDH 后：

- HBR G15 最多 3 个头，H15 最多 2 个头；PBR G15/H15 最多 2 个头。
- 头数上限 3 / rolling 128B 仍适用，不能因为 G15 有三个头就任意在旁边再塞另一个有效 DRS 头。
- 无 trailer 的 HBR 示例：S0 为无有效消息的合法非数据头 H 格式，S1=G15(DRS0/1/2 三头全有效)，S2..5 为 DRS0 的 64B，S6..9 为 DRS1，S10..13 为 DRS2，S14 为合法空槽。所有相关 rolling groups 的 DRS 头计数最多 3。
- DRS 不是收到一个头就必然有 64B 正常数据；扩展到 NXM 等事务结果时必须依据相应 opcode 单独处理，不能沿用本正常 MemData 子集的固定数据长度假设。

DRS EMD trailer 必须单独实现。Figure 4-75 中 S1=三头 G15，头0和头2的 TRP=1，头1 TRP=0：数据顺序为 `D0四槽 → 一个合并trailer槽 → D1四槽 → D2四槽`。trailer 槽紧排存放头0、头2各自的 32bit EMD，而不是每个响应的四数据后都放一个 16B trailer。没有实现该规则时应明确禁用 EMD。

## 9. PBR 目的地混装：不能给整个 FLIT 假定唯一 DPID

PBR 路由身份编码在各消息头中，例如 G14 每个 RwD 自带 SPID/DPID，G15 的各 DRS 头有各自 DPID。FLIT 是一跳物理链路的封装，不是所有消息共享一个网络目的地址的 IP 包。

本次核查没有发现“一个 FLIT 的所有消息 DPID 必须相同”的一般规则，不能凭空加入这种全局限制。可实现的边界是：

- 同一发送 FLIT 上的消息都实际发送到**同一个物理下一跳**。
- 如果它们最终 DPID 不同但下一跳相同，可在该链路上携带，再由下游根据各头身份分流。
- 当交换机选择了不同输出物理端口，应将消息／数据关联到各自出口，再分别 packing；不能把同一个完整 FLIT 同时当作两条出口链路的一次发送。
- 纯数据槽没有 PID，只能在入口解析时绑定到头消息的内部描述符，然后随该描述符搬运；出口重建合法顺序。

首个单链路微基准固定一个目的地，避免把尚未实现的交换机路由、身份转换与多出口仲裁包装成已经验证的成果。若扩展多目的地实验，必须保存每出口独立 rollover、packing、credit 与发送占用状态。

## 10. Credit 与前进性不能用“一个 FLIT 一个 credit”代替

消息类资源按相应通道维护。Table 4-19 的 2B CRD 字段可分别返回请求、数据和响应相关 credit；256B 的 THLink.mem 相关映射包括 M2S Req / BISnp、M2S RwD / DRS、BIRsp / NDR。

一个完整数据消息的 header+data+BE/trailer 属于相应的一次数据通道资源占用；不能每个 16B data slot 消耗一个独立消息 credit，也不能无视同 FLIT 包含多个消息而只扣一次 FLIT credit。接收方释放的是实际预留的消息资源。

§4.3.7 还规定 credit return forcing：即使没有反向业务消息，也必须能够返回 credit，避免等待“正好有响应 FLIT 才顺便返还”造成停滞。

可分两阶段：

1. Packing reference 实验固定充足 credit，显式声明不研究流控瓶颈。
2. 流控实验加入每通道有限接收缓冲、credit 消耗/返回和 return forcing。参数改变必须真的影响模拟调度与可用资源，而不是只改变绘图标注。

完整共享系统还必须遵守 §3.3.3、§3.4：同地址 BI 活跃时阻塞相关新 M2S Req；M2S RwD 必须能在不依赖 Req / BISnp 完成的条件下排空。BI 所需写回、BIRsp、BIConflict 不能被统一 FIFO 挡在正等待 BI 的请求之后。

单链路 packing 子集不能证明多交换机 credit 依赖图无死锁，也不能证明主机/设备 BI 状态机正确。

## 11. 独立解码器和负例比“画出漂亮曲线”更有说服力

建议每次试验保存：原始合法消息序列、实际 256B FLIT 字节、逐 Slot 解析 trace、RX 重建结果、头数窗口检查、credit trace（若启用）、最终计数。

至少检查：

- `decode(encode(messages))` 保留每条消息字段、64B 数据、BE 与消息顺序。
- RX 不读取 TX 的带外 txnId / SlotKind；在预期 data/trailer 时必须将字节当作数据，而不能把其低 nibble 再解释成 SlotFmt。
- 用数据首 nibble 恰好等于 4/14/15 的样本，排除错误地重新解码 payload 的实现。
- 以最大 16bit Tag、最大合法 LD/PID/CKID 边界值覆盖字段移位与截断。
- 高 CKID PBR H14 编码拒绝，G14 往返保留高 CKID；HBR H14 仍保留完整 13bit CKID。
- 非零 reserved/TC、非法 H/HS 零扩展、数据头第一 Valid=0、rolling 128B 超限、缺数据/BE、错误 rollover 均触发明确失败。
- 覆盖 header 位于 G14，四数据全部跨入下一个 FLIT，以及 BE 单独跨界的样本。
- 覆盖跨 FLIT DA 组合超限，不能只用单 FLIT 校验器。
- 对有限 N 用实际 FLIT 数和结束 drain 计时，不使用稳态比例替代测量。

## 12. 可以比较什么，不能提前声称什么

可由准确 Slot 模型直接比较：

- HBR / PBR 合法头宽度造成的具体装槽差异。
- 合法零扩展字段分布与队头策略造成的 H-slot 使用率。
- MemWr / MemWrPtl、BE trailer、跨 FLIT 的实际 wire amplification。
- FIFO / 明确可重排策略在合法顺序与公平约束下的 FLIT 占用、等待时间。
- 有限 credit、返还延迟与发送流水资源形成的实际吞吐拐点。

不能凭空假设：

- PBR 总比 HBR 慢固定百分比，或高 CKID 比例与吞吐呈线性关系。
- 每个 Slot 是一个请求、每请求一个 FLIT、一个 FLIT 只能含一个最终 DPID。
- 8B partial write 只传 8B 数据；给 BE 开销附加一个任意固定百分比。
- 只因设置为 64B/周期，就声称采用了规范唯一规定的 cycle-accurate 控制器。
- 将规范某示例的约 1.5% packing 收益当作本系统实测值或普适收益。
- 单链路编码基准已经证明多主机硬件一致性、交换机 deadlock freedom、gem5 全系统正确性或完整协议合规。

本实验最有力的第一步是：给出合法可复算的逐 Slot 布局，并用独立 wire 解码器精确重建。应用收益和全系统时延需要在这些基础上由真实工作负载、路由、资源竞争、缓存和 BI 流程共同产生。
