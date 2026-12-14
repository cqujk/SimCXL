# 静态共享：Classic 主机适配器实现边界

`THLinkPbrHostAdapter.coherent_ranges` 标记经过预配置的 HDM-DB 共享 HPA 窗口。
范围之外仍使用原有私有 HDM-H 路径。此处是模拟器事务 ABI，不是逐位 THLink
FLIT/Slot 编解码，也不提供标准 FM、PCIe 枚举或全部 THLink 功能的合规保证。

## 对外权限策略

共享范围的普通可缓存读一律请求独占（内部 `needExclusive`、SnpInv、Meta=A），
设备返回 `MemData` 与 `Cmp-E`。这是一种保守的合法授权策略：Classic 缓存
可能在本机完成静默 E→M 或 S→M 升级，而主机整体始终已经取得对外写权限。
实际到达适配器的 UpgradeReq / InvalidateReq 则通过 MemInv + Cmp-E 获取权限，
不把无数据权限请求误解为后端 DRAM 写入。
它不会同时保持多个主机的共享只读缓存副本，因此会增加 BI 和数据交接，
不适合用来评估最大化共享读并行度的策略。

主机分别等待 DRS/NDR，不依赖两者到达顺序。每接口在途 Tag 从 16-bit 空闲
集合分配；内部 BI 脏写回也有独立 Pending 存储。普通 CPU stores 必须通过
WB 缓存取得所有权后执行，再按写回流程交付设备。共享 UC/direct writes
在主机入口明确拒绝；不能绕过所有权直接发 MemWr。非缓存 current reads
可用 SnpCur 取得数据与完成，不安装缓存副本。

## 真正探测 Classic 缓存

BISnpInv 到达后，适配器在其 coherent ResponsePort 上发送 express timing
ReadEx snoop，而不是直接修改一张影子缓存状态表，也不是使用 atomic snoop
替代 timing 状态。Classic cache 的稳定 tag、MSHR 与 writeback buffer 都参与
实际探测，脏 snoop response 由 `recvTimingSnoopResp` 接收。

脏数据通过独立 MemWr 写回，等待设备 Cmp 后才产生 BIRspI。BIRsp 不携带
64B 数据。缓存已发出、尚未完成的同地址写回也会阻止 BI 提前完成。新的普通
同地址请求在 BI 期间背压，必要写回与 BIConflict 使用可独立推进的资源。
freeze 停止新需求请求，仍允许完成 BI 必需的写回和响应推进。

## 瞬态和冲突

同地址 pending Req 与 BI 交叉时发送 BIConflict（使用原 Req Tag），根据
Cmp 与 BIConflictAck 在 NDR 中的相对先后区分 early/late。

Early 时，设备确认普通 Req 尚未授予且被 BI 阻塞。内部专用
`Request::THLink_BI_EARLY` 使 MSHR 不把此次探测排在该被阻塞 fill 后面；它仍
探测稳定缓存与写回缓冲。这个 flag 不影响普通 gem5 请求。

Late 时，普通 timing snoop 按 Classic MSHR 规则排在既有 fill 后面。清洁
延迟探测不一定返回数据响应，因此新增 `THLinkSnoopTracking` Request extension，
跨 Request/Packet 副本共享计数，记录 MSHR 保存和完成的延迟探测。主机等待
所有延迟探测完成、需要的脏数据响应到达及相关写回完成后，才回答 BI。
不能仅凭最初 `cacheResponding=false` 判断 BI 已完成。

目前每行一个在途需求 miss 是 Classic 合并后的接入假设；若多个不同 THLink
Req 同时冲突同一个 BI，入口会明确报错，不宣称覆盖该组合。
BI 与已经存在的本地 postInvalidate/cache-maintenance 瞬态重叠时，
`THLinkSnoopWaiters` 在既有 MSHR target 的 Request 上附加完成观察者。缓存
完成该 target 后通知共享进度，主机在所有延迟探测及写回结束后重新发起真实
探测，确认稳定 tag、上层缓存和写回缓冲。不能直接沿用 Classic 原本的
“前次失效已处理”分支而吞掉新 BI。`host_bi_reprobe` trace 标识此路径。
基础 BI 采用
BISnpInv/BIRspI 单行回收，未实现 Block BI、BISnpData 保留 S 优化、TEE、
完整 RAS 或 Ruby 控制器接入。模拟测试必须注明这些边界。

## 端口与时间

协议 v3 有六个独立逻辑 credit pools：Req、RwD、DRS、NDR、BISnp、BIRsp。
每消息仍占一个有完整序列化预算的 256B 语义 FLIT。`defer_start=true` 可让
全系统主机在 KVM 启动且不访问 reserved THLink 窗口后，切换 Timing CPU，再
调用 `activateTransport()` 从相对 tick=0 启动同步链路。KVM 部分不是 THLink
时序结果。

## 验证声明

`THLink_shared_protocol_test.cc` 验证新增字段与六类通道的信封往返，不能替代
缓存瞬态验证。SE/全系统生产消费测试验证实际执行到的 BI、脏写回及数据结果。
Early/Late 需要分别检查运行结果中的 `early_conflicts` / `late_conflicts`；
计数为零的运行不算覆盖该分支。当前没有添加生产适配器请求注入旁路，
没有确定性命中的冲突组合仍属于后续定向验证工作。

## Linux WB 映射的固件前提

`X86FsLinux.wb_mtrr_ranges` 可选地模拟固件设置：每个范围使用一个自然对齐、
大小为二次幂的 variable MTRR，类型 WB，其他物理地址默认 UC，fixed MTRRs
不启用。默认空列表保留原来的启动行为。共享全系统测试配置本地 RAM 和 THLink
保留窗口为 WB，避免 Linux PAT 因 BIOS 未启用 MTRR 而把驱动请求的 WB 映射
降级为 UC。这不会把 THLink 范围交给 buddy，也不会在 HostAdapter 中擦掉 CPU
发出的 UNCACHEABLE 标志。

部分 nested KVM 不在 KVM_GET_MSR_INDEX_LIST 列出 MTRR，但仍支持 GET/SET。
仅在启动状态已启用 MTRR 时，KVM 适配器显式同步变量 base/mask 与 DefType，
并核对 MSR ioctl 的完整返回数量及 DefType readback。只读 MTRRcap 不写入。
验证需保留 guest `/proc/mtrr` 输出，并观察实际 cacheline fill 和脏 BI 写回。

默认固件空列表的独立 Linux/KVM 启动回归已通过：
`output/validation/THLink-kvm-default-mtrr-regression/summary.json`。
它保留原来 `MTRRs disabled by BIOS` 行为，检查驱动 caps 与
`THLinkSIM_BOOT_PROBE_PASS`，未触发新增 MSR 完整性断言。共享 FS 的
KVM/TIMING CPU 交接和单事件队列／zero quantum 设置由测试配置负责，
不包含在协议本身的时序或硬件延迟中。

重叠失效的实际回归证据：
`output/validation/THLink-shared-fs-default-ddr-fixed/summary.json` 已通过默认
queue-depth=8、DDR、8 轮双 Linux 测试。`host_bi_reprobe` 分别在 A/B
命中 6/7 次，证明等待既有 MSHR 失效并重新探测的路径实际执行；这不等同于
BIConflict early/late 分支覆盖（该次运行计数仍为零）。
