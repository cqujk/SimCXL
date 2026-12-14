# 静态共享拓扑：四张直接映射表

`configs/simbricks/topologies/pbr_shared.json` 声明两个主机、两个交换机、两个 MLD。
mem1 提供私有池化范围，mem2 通过不同 LD 提供同一个共享 backing。
所有地址、权限、连接和路由在启动前编译；没有运行时 FM、VCS 或 vPPB 对象。

交换机通过以下四个查找关系实现数据面；第一项可按来源 PID 分组保存范围表，
第二项为了显式控制无环路由还包含 ingress：

| 表 | 查找关系 | JSON 字段 |
| --- | --- | --- |
| 主机边缘地址表 | `(入口 USP 的 PID, HPA)` → 最终设备 DSP PID | `decoders` |
| Fabric 路由表 | `(入口端口, DPID)` → 下一跳物理端口 | `routes` |
| 设备边缘映射 | `(设备 DSP, SPID)` → LD-ID | `ld_mappings` |
| 返回绑定 | `(设备 DSP, LD-ID)` → 主机 USP PID | 由 `ld_mappings` 唯一反向生成 |

共享拓扑中 DPID 直接标识最终设备 DSP，交换机间 FPort 不重新按 HPA 解码，
也不改 SPID/DPID。`switch2` 因而没有地址 decoder 或 binding。
旧私有池化拓扑的可选 `bindings` 仅保留为已有回归的兼容入口；共享配置拒绝它。

## 一个远端共享读取

```text
hostA: HPA=0x110000000，Host 格式
  switch1.hostA：SPID=0x10，地址表得到 DPID=0x40
  switch1：DPID0x40 → isl，转换成 PBR
  switch2：DPID0x40 → mem2，SPID/DPID 不变
  switch2.mem2：SPID0x10 → LD0，转换成 HBR MLD
  mem2：LD0 的 HPA decoder → DPA → backing0
```

hostB 的同一共享范围通过 LD1 到达同一 backing0。LD0/LD1 保留接口身份，
共享归一到实际物理行以后才由设备 DCOH 统一仲裁。私有 mem1 的 LD0/LD1
分别映射不同 backing 范围。

## BI 不是普通读请求

设备侧 HBR MLD 的 BISnp/BIRsp 使用 `BI-ID[3:0]` 承载 LD，
`BI-ID[11:4]` 为零；它们不复用普通消息的 LD-ID 字段。

```text
设备 → switch2.mem2：BISnp，BI-ID=目标 LD
switch2：LD → 目标主机 PID；SPID=mem2 DSP PID
Fabric：BISnp 使用 SPID/DPID 转发
Host Edge：BI-ID=设备 DSP PID，转换为 Host 格式

Host → Host Edge：BIRsp，BI-ID=设备 DSP PID
Host Edge：DPID=BI-ID，SPID=主机 USP PID
Fabric：BIRsp 使用 SPID/DPID 转发
Device Edge：SPID → LD，BI-ID=该 LD，转换为 HBR MLD
```

BIRsp 没有用于地址路由的 HPA，因此 Host Edge 必须直接解释 BI-ID，
不能将它投入普通的 HPA decoder。BITag 在交换机中保持不变。

## 共享映射的显式授权

- 全局设置 `features.sharing=true`、`features.bi=true`。
- 主机 HPA window 与设备 LD decoder 必须同时设置 `coherent=true`。
- 允许重叠的 LD decoder 标注相同的 `share_group`。
- 当前实现仅允许完整、等大、相同起点的 LD backing 别名，且该 LD 的相关
  decoder 必须全部为 coherent；未声明、部分重叠、组名不同或模式不一致均拒绝。
- 这表示所选设备明确支持该共享映射，不意味着任意真实 MLD 均默认支持跨 LD 别名。

编译器将软件配置转换为：

```text
Host coherent_ranges：base,size
Device coherent_ranges：ld_id,base,size
Device shared_backing：true
```

普通 `ranges` / `ld_decoders` 继续保持原有格式，设备仍保留 LD 特定地址空间。
Tag 在不同 LD 上可以有相同数值，不能以 Tag 全局匹配事务。

配置测试：

```bash
python3 -m unittest discover -s tests/simbricks -p 'test_THLink*config.py' -v
```

该拓扑的硬件一致性共享需要支持 BI 的 256B 模式。当前传输仍是每消息一个
256B 语义 FLIT 的抽象，四表交换不是逐位 Slot 编解码或完整协议合规认证。

## 独立的真实 CPU/cache 回归

以下测试使用两个独立 gem5 SE 进程的 TimingSimpleCPU 和 Classic L1/L2，
不启动 Linux，不替代最终的 Linux 驱动全链路验收。CPU 使用 WB 普通访问，
通过 release/acquire 的序号与确认字传递一条 64B payload；共享区不调用 CLFLUSH，
不使用 UC 映射，也不使用跨主机 futex。私有池化区写入后和最终校验前使用
CLFLUSH / mfence，强制访问真实后端，避免仅凭本地缓存命中误判隔离。

```bash
python3 tests/simbricks/THLink_shared_timing_runner.py \
  --output output/validation/THLink-shared-se-depth1 \
  --queue-depth 1 --rounds 8 --trace

# Host B 使用不同 HPA，验证设备的 BI 反向地址映射。
python3 tests/simbricks/THLink_shared_timing_runner.py \
  --output output/validation/THLink-shared-se-different-hpa \
  --queue-depth 2 --rounds 8 --different-hpa --trace
```

测试编译 `tests/THLink_tests/THLink_shared_se.c`，实际启动六个模型进程并验证：
私有池化数据隔离、共享 payload 的逐字值、两个交换机的 BI 双向流量、
主机真实 cache snoop 产生的脏数据写回、设备 DCOH 的 BI 完成与写回前进，
以及六个 credit class 全部归还。`summary.json` 只在完整检查后标记 verified。
Early/Late 冲突分别记录实际计数；该程序不声称保证定向触发所有冲突。

实际 SE 验收摘要保存在 `doc/simbricks-THLink-shared-timing-validation.json`：

- depth=1、2轮：11次 BI 完成，6次真实主机脏 snoop 写回。
- depth=2、8轮、不同 HPA：47次 BI 完成，24次真实脏写回，16次同行排队。
- 两组均通过 payload、私有 backing 隔离、双向路由、credit、同步停止与后端排空检查。
- 两组的 Early/Late 冲突计数均为零，不能据此宣称已执行验证这两条冲突路径。
