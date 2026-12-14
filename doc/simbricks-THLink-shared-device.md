# 静态共享 Type 3：设备 DCOH 实现

`THLinkPooledMemoryDevice` 复用原有 SimBricks 链路和原生 `THLinkMemCtrl` 后端，
支持私有 HDM-H 窗口与显式 HDM-DB 共享窗口。此处是可执行的数据面子集，
不是逐位 FLIT 编码器、完整 THLink 产品模型或全部合法字段组合的合规实现。

## 地址与身份

单条 HBR MLD 设备链路通过 LD-ID 选择逻辑接口；每 LD 的 HDM decoder 把
HPA 转换为 per-LD DPA，再加设备内部 backing 映射生成后端物理地址。
DCOH 目录以最终后端地址的 64B 对齐值为 key，以相关 LD/interface 为持有者。
因此不同主机的 HPA 可以不同，但共享相同后端行；设备无需影子 SPID 字段。

配置 `coherent_ranges` 使用 `ld_id,hpa_base,size` 行，并完整选中一个已配置
HDM decoder。`shared_backing=true` 只允许完全一致、全部 coherent 的 LD
backing span 重叠；拓扑编译器还要求显式相同 `share_group`。未声明的重叠、
部分重叠和私有区别名拒绝。当前映射是一个受限的设备实现选择，不表示任意
商业 MLD 都支持任意跨 LD 别名，也不实现标准 Dynamic Capacity 管理命令。

## 每行目录与事务

`DirectoryEntry` 包含保守 holders、可能独占接口、当前普通请求和等待队列。
设备不知道主机内部 E→M 的每次本地变化；独占项意味着后端数据可能过旧。
目录为无容量限制的稀疏参考目录，当前不模拟有限 SF 的容量替换或其时延。

同一物理行的普通 Req 串行化，不同行可并行。`Operation` 保存来源 LD/Tag、
HPA/DPA/后端行、待完成 BI 集合、后端状态及尚未发送的响应数。必要 RwD
不排在被 BI 阻塞的普通 Req 后面；BIConflict 保留零载荷不写入后端。

当前主机策略为可缓存共享读都请求独占，设备对其他候选持有者发单行
BISnpInv，等 BIRspI 和规定的脏数据写回流程结束后，产生 MemData/Cmp-E。
MemInv 只申请权限时不访问后端。非缓存 current read 不安装新的缓存权限。
该保守策略正确保留 Classic 本地升级的安全性，但会比保留多主机 S 副本产生
更多 BI，因此不能用来代表优化后的共享读取性能。

BITracker 使用独立 12-bit BITag；HBR MLD BISnp/BIRsp 中的 LD 在 BI-ID 低
4 bit 中，其余位清零。发 BI 前按目标 LD 反向解码物理行得到目标 HPA。
脏数据由 MemWr 单独写回，BIRsp 不携带数据。BIConflictAck 与既有完成共享
NDR FIFO，不允许越过已排入的较早完成。普通请求的目录记录在授权响应可见
前建立，以覆盖响应仍在链路上的 late conflict。

## 后端与收发

后端保持原有 timing RequestPort/retry/Packet SenderState 路径。每个数据
响应及权限完成分别进入对应发送队列，各自受 credit、序列化和传播约束。
最后一条响应发出后才释放原请求占用及操作上下文。

`result().dcoh` 输出 coherent_requests、exclusive_grants、bisnp_sent、
birsp_received、bi_inflight、conflicts、line_waits、writebacks_during_bi、
directory_entries，供集成测试检查真实 BI 与脏数据交接，不能只看程序打印 PASS。

尚未覆盖 Block BI、保留 S 的 BISnpData 优化、有限 SF、完整 metadata/EMD、
TEE/RAS、设备原子运算、标准管理命令和 Ruby 主机接入。发送采用每消息一个
256B 语义 FLIT 的既有抽象；未新增多消息 slot packing 或跨 FLIT 逐槽编解码。
