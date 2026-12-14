# SimTHLink / SimBricks：gem5 23.1 适配

本分支保留 SimTHLink 的 gem5 **23.1.0.0**，移植对应版本的官方 SimBricks
Ethernet、PCIe 和 memory 适配器。没有将 SimTHLink 升级到 gem5 25.1。

## 来源和本地改动

适配器来自 [simbricks/gem5 的提交
2c500a6a7527a1305e1a8e03f53ea11e90b71b73](https://github.com/simbricks/gem5/tree/2c500a6a7527a1305e1a8e03f53ea11e90b71b73/src/simbricks)
（2024-06-12），该提交的 `src/base/version.cc` 是 23.1.0.0。
`src/simbricks/UPSTREAM.json` 记录上游文件的 Git blob SHA 和 SHA256；这些哈希
描述下载的原始版本，包含下述修改的本地文件不会再具有相同哈希。

除了新增 `src/simbricks/`，还需要：

- 在 `src/Kconfig` 注册构建选项。SCons 自动发现 `SConsopts` 和 `SConscript`。
- 给 `PioDevice` 增加可覆盖的 `getPioPort()`，使外部 PCI 设备可以异步响应
  PIO。默认实现仍返回原有 `pioPort`。
- 补齐旧版 PCI 配置空间对 MSI/MSI-X 的支持和 BAR/端口通知。
  保留 SimTHLink 自定义的 DMA 实现，没有覆盖 `dma_device.hh/.cc`。
- 修复上游初始化代码只扫描 `poll()` 返回的就绪数量而漏掉后续描述符的问题，
  并在 `EINTR` 后重试。
- 处理当前 SimBricks 库的 peer `TERMINATE` 消息，停止重新调度已终止的接口。
- 强制 1 ps/tick；同步模式收到早于当前模拟时间的消息时直接报错。
- 拒绝零同步/轮询间隔，修复 64 位 BAR 的高半部处理和 INTx 启用判断，
  初始化 BAR 状态，并检查 PCI 配置能力字段访问边界。
- 根据实际共享内存队列槽位容量检查 Ethernet 帧长度，防止复制超长负载
  越界。默认最大帧长度为 1536 字节；超长帧明确报错，未实现分片。

适配器编译、链接进每个 `gem5.opt`，由该 gem5 进程运行。SimBricks 库提供
共享内存消息队列、握手、时间戳和同步协议；不需要一个中央 SimBricks
进程执行这些 C++ 适配器。两个实例可以直接建立 Ethernet 接口，也可以
分别连接独立交换机/网卡/内存模拟器。

## 构建

需要独立的 SimBricks 源码树及 gem5 的构建依赖。本机使用相邻目录
`/home/jiake/project/simbricks`，其提交为
`81ac152c278d2afbcda65d79295df1466cb041bc`，版本 0.6.0。

```bash
cd /home/jiake/project/SimTHLink-main
SIMBRICKS_ROOT=/home/jiake/project/simbricks JOBS=2 bash scripts/build_simbricks.sh
```

脚本先生成 `lib/libsimbricks.a`，再编译 `build/X86/gem5.opt`，然后运行该
二进制，检查 `buildEnv["USE_SIMBRICKS"]` 并导入四种适配器/测试类型。默认使用 lld；需要
系统安装该链接器。构建日志在 `output/validation/simbricks-port/build.log`。
后续增量构建也使用此脚本，以保持头文件和库的搜索路径一致。

## 两个完整 Linux / SimTHLink 节点

```bash
python3 scripts/run_simbricks_fs.py --THLink-smoke --timeout 600
```

默认使用本目录的 `vmlinux` 和 `parsec.img`，启动两个独立 gem5 进程。
每个实例具有 512 MiB 本地 DRAM、128 MiB 本地 Type-3 THLink 内存和 e1000
网卡，分别使用 MAC `02:00:00:00:00:01/02` 和 IP `192.0.2.1/2`。
拓扑为：

```text
gem5 A: Linux — e1000 — SimBricksEthernet
                           ⇅ 共享内存队列 / Unix socket 握手
gem5 B: Linux — e1000 — SimBricksEthernet
```

脚本验证双方 NIC 枚举、THLink 驱动/NUMA 节点、ARP 对端 MAC 和 ICMP 回复。
`--THLink-smoke` 还在每个节点的 THLink NUMA 节点运行镜像中的
`/home/test_code/simple_test`，检查最终索引 36864。
两个实例分别使用独立的 COW 磁盘覆盖层，原始镜像只读。
输出目录的 `result.json` 是总结果；每个 `node*/` 中包含
`host.log`、串口日志、`config.ini`、`stats.txt` 和 `fs-result.json`。

示例还为小于 3 GiB 的本地 DRAM 配置调整 PCI MMIO 桥窗口，并显式设置
NIC 的 MP 表中断为 ActiveHigh / EdgeTrigger，以匹配当前 gem5 平台的
中断脉冲投递方式。该配置避开 Linux 6.12 电平中断路径读取未实现的
LAPIC TMR，不代表完整的真实 PCI 电平中断建模。guest 在退出前通过
`m5 writefile` 同步写入 `guest-report.log`，主机据此检查结果，避免异步
串口缓冲导致完成标记缺失。`--boot-exits` 是允许的无结果启动出口上限。
未同步模式先在双方都完成网络配置后释放就绪屏障，再开始 ping；较快
完成的节点继续服务 NIC，直到双方都通过。同步模式不使用会暂停模拟
的就绪屏障，以免阻塞对端的时间推进。

**默认 KVM 模式只验证功能，关闭 SimBricks 时间同步。** KVM 执行不会为
每条 guest 指令提供准确的模拟时间，因此不能把 ping 时延作为建模结果。
需要完整时序仿真时使用：

```bash
python3 scripts/run_simbricks_fs.py --cpu TIMING --sync --timeout 7200
```

该模式从启动 Linux 开始就是 timing CPU，会显著慢于 KVM。配置显式拒绝
KVM 与同步模式混用。本文测试记录会区分哪些模式实际运行过。

## 可复现的协议与回归验证

### Ethernet 的时间、数据和进程速度差异

```bash
python3 tests/simbricks/ethernet_runner.py --gem5 build/X86/gem5.opt
```

这会运行两组延迟（1 ns、500 ns），每组均测试正常启动、对端延迟启动
200 ms、对端中途暂停 200 ms。每个场景都是真实的两个 gem5 进程。
双方各发 7 帧，逐字节检查内容、帧长和顺序，要求每帧在
`发送 tick + 链路延迟` 到达，并比较三种墙钟速度下的完整模拟事件日志。
包含同一 tick 内 SYNC 先于数据发布、连续同刻数据、同步边界附近和空闲期。
其中两帧分别为 1514 和 1536 字节，覆盖标准帧和默认队列负载容量边界。
测试设备 `SimBricksEthernetTest` 只是确定性流量发生器，不替代实际适配器。

### 外部内存的 timing 读写

```bash
python3 tests/simbricks/memory_runner.py --gem5 build/X86/gem5.opt
```

启动独立的 SimBricks BasicMem 和 gem5 `MemTest`，用同步协议访问外部
16 MiB 内存两端的热点区域。10000 次读以及穿插写操作由 MemTest 的参考
字节数组校验；没有本地 `SimpleMemory` 代替被测地址范围。
使用 `--basicmem /path/to/simb_mem_basicmem` 可指定其他安装位置。

### 三个节点和多个接口

```bash
python3 tests/simbricks/multi_ethernet_runner.py --gem5 build/X86/gem5.opt
```

三个 gem5 进程形成三角形，每进程两个 Ethernet 适配器。除了上述数据与
准确 tick 检查，还覆盖多接口的并行握手、第三节点晚启动和运行中暂停。
每个场景的三条链路共发送并验证 42 帧；此拓扑验证多节点接口与同步，
不提供 IP 路由或多节点 Linux 配置。

### 原有 THLink 路径

```bash
build/X86/gem5.opt -d output/validation/simbricks-port/THLink-asic tests/THLink_tests/type3_smoke.py
build/X86/gem5.opt -d output/validation/simbricks-port/THLink-fpga tests/THLink_tests/type3_smoke.py --is-asic False
```

应与移植前二进制的相同测试比较退出 tick、读写数据检查和桥/控制器计数。
该回归不依赖 SimBricks peer，检测对原有 SimTHLink 路径的影响。

## 范围

通过 Ethernet 连接后的两个节点各自保有本地 THLink 设备。此移植没有定义
跨主机的 THLink.cache、一致性/目录协议或 SimTHLink 自定义 `THLink_cmd` 消息。
`SimBricksMem` 提供普通的远程内存请求/完成语义，不能直接等同于完整
THLink 协议。PCIe 适配器是否经过运行验证另见测试记录，不能仅凭编译通过
宣称 DMA、MSI 和 MSI-X 全部正确。checkpoint 恢复及三个或更多完整
Linux 节点尚未验证；三进程协议测试覆盖接口握手、时间和数据，不启动 Linux。

## Git 布局

以下为初始适配阶段的历史记录。当前 `origin` 已按后续要求更新为
`https://github.com/cqujk/SimCXL.git`；初版和原生 Type-3 迭代的分支状态见
[后续迭代说明](simbricks-THLink-native-type3.md)。上传按用户要求暂缓。

原本的 `SimTHLink-main` 是未初始化 Git 的本地源码目录。按要求添加了
`origin=https://github.com/cqujk/CXLSIM.git`；远程 `main` 实际是 SimBricks
源码，其树与本地 SimTHLink 不同。因此将本地源码保存为独立根提交
`c8f06eac`（`codex/simTHLink-local-baseline`），再从它创建
`codex/simbricks-gem5-23.1`。远程历史通过 `origin/main` 保留。
这两个历史没有共同祖先，合并/发 PR 前需要决定远程是否要以 SimTHLink
作为新的目录或新的基线。本次不执行 push 或覆盖远程分支。

## 本机验证记录

2026-11-25，GCC 13、Python 3.12，`build/X86/gem5.opt`，运行产物位于被
Git 忽略的 `output/`。验证记录另存于 `doc/simbricks-23.1-validation.json`。

| 验证 | 结果 |
| --- | --- |
| 完整 X86 opt 构建及二进制类型检查 | 通过；`USE_SIMBRICKS=True`，Ethernet/Mem/PCI/Test 类型均可导入 |
| 双进程同步 Ethernet | 6 个场景全部通过；共 84 帧，逐字节、顺序及准确到达 tick 检查通过 |
| 三进程、每进程双接口 | 6 个场景全部通过；共 252 帧，多接口初始化及同步通过 |
| 外部 BasicMem timing 数据检查 | 10000 次读、5502 次写，0 atomic；tick 775704000 通过 |
| 原 THLink ASIC 回归 | tick 154394000；10000 读、5422 写；tick 和全部桥/控制器计数与移植前相同 |
| 原 THLink FPGA 回归 | tick 156074000；10000 读、5581 写；tick 和全部桥/控制器计数与移植前相同 |
| 单节点 Linux THLink 回归 | KVM 启动后切换 Timing CPU；最终索引 36864；控制器请求/响应均为 174215 |
| 默认双节点 Linux 网络 | KVM、未同步；双方 ARP 与 3/3 ICMP 回复通过，退出码均为 0 |
| 双节点 Linux 网络及 THLink smoke | KVM、未同步；双方 3/3 ICMP 回复，THLink 最终索引均为 36864，退出码均为 0 |

Ethernet 两种链路延迟为 1 ns 和 500 ns；正常启动、对端晚启动及暂停
200 ms 的完整模拟事件日志相同。内存服务在验证结果产生后由 runner
发送 SIGINT 停止，退出码 0。

PCIe 的配置空间、DMA、MSI/MSI-X 尚未进行独立运行验证；完整同步
Linux 启动、checkpoint 恢复也未进行验证。完整结果和二进制哈希见
`doc/simbricks-23.1-validation.json`。
