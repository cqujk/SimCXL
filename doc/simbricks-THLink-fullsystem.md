# 两台 Linux 主机接入独立 THLink 交换机和内存设备

本示例的四个节点均由各自的 `gem5.opt` 进程实现：

```text
Host 0: Linux / CPU / caches / local DRAM / THLinkBridge / THLinkHostAdapter
                                                              \
                                                               THLinkSwitch ─ THLinkMemoryDevice ─ SimpleMemory
                                                              /
Host 1: Linux / CPU / caches / local DRAM / THLinkBridge / THLinkHostAdapter
```

交换机和内存设备进程不创建 CPU。交换机包含两个独立上游端口和一个下游端口；内存设备包含一个上游端口和 gem5 本地内存后端。两台主机各自有 512 MiB 本地 DRAM，默认各自获得设备后端的一个 32 MiB 私有分区。主机 HPA 均从 `0x100000000` 开始，设备依据消息中的 `host` 字段选择分区；这不代表两个独立 OS 共享同一可缓存内存区。

## 文件职责

- `configs/simbricks/THLink_fs_board.py`：独立主机 Board，保留原有 THLinkBridge、PCI/PIO/APIC 和固件表，把远端 HPA 的唯一数据响应者接为 THLinkHostAdapter。
- `src/simbricks/THLinkFabricFrontend.py`、`THLink_frontend.hh/.cc`：PCI 配置兼容前端，提供已有内核驱动识别的 `8086:7890`，没有本地内存后端。
- `configs/simbricks/THLink_fs_host.py`：启动一台 Linux、运行 NUMA1 指针追踪、记录测试前后的实际远端请求计数，完成后停止 CPU 并持续服务 fabric 事件。
- `configs/simbricks/THLink_fs_endpoint.py`：独立交换机/内存设备进程，输出运行状态并等待共同停止时刻。
- `scripts/run_simbricks_THLink_fs.py`：创建短路径 Unix sockets，启动四个进程，检查结果和计数，协调停止，失败时清理所有进程组。
- `tests/THLink_tests/THLink_fabric_guest_probe.c`：可选的 64 KiB 小型客体探针，严格绑定 node 1，验证实际 NUMA 放置和主机特定的数据模式。

原始 X86Board、THLinkMemCtrl、CPU、ISA 和 DMA 实现均不为此示例修改。

## 主机为什么没有本地 THLink 内存

普通 SimTHLink X86Board 会创建本地 THLink DRAM，并把这些 AbstractMemory 添加到 `System.memories`。本示例覆盖 THLink 相关的构造路径，不创建 THLinkMemCtrl 或本地 THLink DRAM。`System.memories` 中只保留本地 DRAM，避免 KVM 把远端 HPA 当作一个本地 RAM slot 直接访问。

主机仍向自定义 Linux 提供原项目使用的 E820 type 20 区间。随项目提供的自定义内核把它提升为 System RAM，并分配给 NUMA node 1。CPU 访问这些地址时，经缓存、THLinkBridge、IOXBar 到 THLinkHostAdapter，再经过共享内存消息到交换机和独立设备。

PCI 前端仅用于兼容现有驱动的配置发现。它的 `getAddrRanges()` 返回空集合，不会再创建一个与 HostAdapter 重叠的本地数据响应者。本示例测试的是 `numactl -N 0 -m 1` 分配的 NUMA System RAM；**不支持、也不声称验证了现有 `/dev/THLink_mem0` 的 mmap 数据路径**。原驱动 BAR 的分配地址可能在 THLink System RAM 之后，与 NUMA HPA 不是同一窗口。

## 启动

准确时序模式从启动开始使用 Timing CPU 和保守同步：

```bash
python3 scripts/run_simbricks_THLink_fs.py \
  --cpu TIMING --timeout 600 \
  --outdir output/validation/THLink-fs-timing
```

可额外尝试 KVM 的无同步功能模式：

```bash
python3 scripts/run_simbricks_THLink_fs.py \
  --cpu KVM --no-sync --timeout 600 \
  --outdir output/validation/THLink-fs-functional
```

后者使用适配器的同步阻塞 atomic/functional 数据通路，不能用来测量链路或内存访问时延，也不能替代同步时序验证。脚本拒绝 `KVM + sync` 的组合。

此例只有每主机单 CPU 与静态隔离分区。KVM 的 MMIO 转发不保留所有客体原子指令语义，不能据此声称验证了跨主机原子操作；准确时序模式对尚不支持的原子/locked RMW 请求明确报错。

为缩短远端 RAM 的启动初始化，可使用小型探针和较小的 NUMA 节点：

```bash
python3 scripts/run_simbricks_THLink_fs.py \
  --cpu KVM --no-sync --sync-interval 1us \
  --small-probe --THLink-size 4MiB --no-trace --timeout 300 \
  --outdir output/validation/THLink-fs-functional-small
```

`--small-probe` 会在输出目录中用本机 `cc -static` 编译探针，再将 ELF 作为 base64 放进已有的客体 readfile 脚本；不修改原始磁盘。可以用 `--cc` 指定编译器，或用 `--probe-binary` 指定已静态编译的 x86-64 ELF。默认仍运行原来的 8 MiB 指针追踪程序，其 THLink 区间至少需要 16 MiB。

小探针仅把一个 64 KiB 映射通过 `mbind` 绑定到 node 1。程序本身、栈、libc 和用于逐出缓存的 8 MiB 缓冲区放在本地 node 0。它写入两轮包含 host ID、轮次和字偏移的数据模式，经本地缓存逐出后逐字回读；通过 `move_pages` 查询实际物理页所在节点，若内核限制该查询，则读取 `/proc/self/numa_maps`，要求所有映射页均在 node 1。主机配置还要求 ROI 内远端读、写和完成计数都有正增量。

传输 trace 默认逐事件写入并刷新，完整 Linux 启动可能产生许多 GiB 的日志。`--no-trace` 关闭这些 JSONL 明细以降低开销；状态快照、请求/响应计数和客体检查仍保留。无同步功能模式默认每 10 ms 虚拟时间更新一次端点状态，同步模式默认为 100 us。

自定义内核的直接 THLink NUMA 注册路径没有使用 `numa=fake` 的 32 MiB 下限；实测 4 MiB 区间可以完成 node 1 注册。启动元数据、页分配水位和测试缓冲区仍会占用该节点容量，因此这不保证任意小容量都能完成客体测试。无同步功能模式中的 `--sync-interval 1us` 仅降低空闲轮询事件频率；blocking atomic 等待仍主动检查消息，不能把它解释为准确的链路时序。

默认资源为仓库根目录的 `vmlinux` 和 `parsec.img`。原始磁盘只读，每台主机使用各自输出目录中的 `disk.cow`。内存设备为 SimpleMemory 后端；交换机和链路延迟由参数指定。

## 验收与停止流程

1. Linux 枚举 NUMA node 1 和兼容驱动。
2. 客体通过 `m5 writefile` 写出 ROI 标记，然后 `m5 exit`。配置立即保存适配器快照后恢复模拟，不在两个同步主机之间设置暂停屏障。
3. 客体默认执行 `numactl -N 0 -m 1 /home/test_code/simple_test` 并检查最终索引 `36864`；小型模式运行注入的探针并检查模式/NUMA 放置成功。随后通过 `m5 writefile` 输出完整报告并退出。
4. 配置要求 ROI 内的适配器 `accepted`、`completed`、`reads`、`writes` 均有正增量，防止只凭启动阶段流量宣称测试成功。
5. 配置调用 `m5.drain()`，随后调用已排空 CPU 的 `switchOut()`，再 `THLinkHostAdapter.freeze()`。后续 `m5.simulate()` 保持设备和同步事件运行，CPU 不继续发出请求。
6. runner 等两台主机成功且已冻结，四个组件均报告 `idle`。同步模式基于最新状态采样，写入至少 10 ms 之后的共同绝对 Tick；无同步功能模式写入 `0`，要求尽快安全退出。这是有界采样协调，传输层仍严格拒绝已经落后于本地时刻的同步停止请求；严格无截止时刻依赖的两阶段停机协议留待后续。
7. 四个进程均需以 `THLink fabric coordinated stop` 退出。最终检查主机接受/完成数量、交换机请求/响应数量、设备接受/完成数量一致，两个设备分区都有读写活动。

输出根目录中的 `summary.json` 是总结果；各角色子目录包含 `host.log`、`fabric.jsonl`、`status.json`、`result.json`。主机还输出 `guest-report.log`、`guest-result.json`、`roi-start.json` 和串口日志。超时、引导未完成和中途错误均写成失败，保留部分证据。

## 运行时间限制

自定义 Linux 在启动阶段可能初始化或清零远端 NUMA RAM。即使使用 KVM，这些远端 MMIO 仍必须跨进程往返；因此功能模式也可能需要很长时间。Timing CPU 从启动开始运行会更慢。应优先以确定性请求源验证交换机/设备时序和数据正确性，再根据机器资源增加完整 Linux 测试的预算。不能把超时当成完整 Linux 拓扑已经通过。

本文件中的命令和验收逻辑已实现；实际运行结果应以对应输出目录的 `summary.json` 为准。

## 2026-11-26 的实际有界验证

完整 Linux 客体测试**尚未通过**。以下实验全部保留了 `passed=false`，没有把引导流量、驱动发现或超时替代为客体成功。

| 输出目录（均位于 `output/validation/`） | 模式与参数 | 实际结果 |
| --- | --- | --- |
| `THLink-fs-timing-smallprobe2` | Timing，同步，L=I=10 ns，4 MiB，90 s 预算 | 注册远端 NUMA1 并出现真实设备读写；在内核引导阶段超时，没有 ROI |
| `THLink-fs-functional-smallprobe1` | KVM，无同步，I=1 us，4 MiB，180 s 预算 | 持续初始化远端内存，在引导阶段超时，没有 ROI |
| `THLink-fs-functional-smallprobe2` | KVM，无同步，I=1 us，4 MiB，300 s 预算，10 ms 状态采样 | 约 123 s 时两个 KVM 主机发生 `KVM: Internal error (suberror: 1)`；设备已完成 3,411,702 个普通读写请求，没有 ROI |
| `THLink-fs-timing-longlink-smallprobe1` | Timing，同步，L=I=1 us，4 MiB，600 s 预算，关闭 trace | 约 217 s / 虚拟 393.5 ms 触发旧版原子保护条件，随后已修复其对缓存 ReadExReq 历史标志的误拦截 |
| `THLink-fs-timing-longlink-smallprobe2` | Timing，同步，L=I=1 us，4 MiB，600 s 预算，关闭 trace，修复后版本 | 约 603.02 s（含清理）超时，最后虚拟时刻 859.3 ms；已成功加载 THLink 驱动并创建 `/dev/THLink_mem0`，仍未运行 guest ROI |

最后两次实验采用 **1 us 长链路参数**，不能冒充 10 ns 配置的全系统结果。KVM 两次实验是功能路径；其内部错误的具体客体指令没有被日志证明，因此这里只记录错误现象，不把它归因为已定位的某一条原子指令。

最新 Timing 实验的二进制日志为 `gem5 compiled Nov 26 2026 00:47:06`。它越过了旧保护条件的 393.5 ms 失败位置，并继续完成 PCI/THLink 驱动发现，验证了对经典缓存 `ReadExReq` 历史 Request 标志的修复。旧 Timing 保护条件实验的编译时间为 `00:39:39`；前面的 KVM/初始 Timing 实验使用 `00:29:42` 版本。修复保留真实内存侧 atomics/LLSC/locked RMW 的明确拒绝，没有将它们默默降级。

最新实验最后一个端点状态快照如下：

| 节点 | 最后观察到的业务计数 |
| --- | --- |
| Host 0 | 交换机上游链路收到 99,843 个请求，已向该主机发回 99,843 个响应 |
| Host 1 | 交换机上游链路收到 99,858 个请求，已向该主机发回 99,858 个响应 |
| THLinkSwitch | 请求 199,701，响应 199,701，outstanding=0，queued=0，idle=true |
| THLinkMemoryDevice | accepted=completed=backend_requests=backend_responses=199,701，inflight=0，idle=true |

两个设备分区分别有 `reads=[50441,50431]`、`writes=[49402,49427]`。主机一行是**对端链路观察值**，不是尚未生成的 HostAdapter ROI/最终结果快照；两台主机均没有 `guest-ready.log` 或 `guest-report.log`。因此尚未验证小探针在客体中的模式/NUMA 放置检查，也没有运行到完整的 CPU drain/switchOut/freeze 和共同停止验收。

实际配置文件确认两台主机 `System.memories` 只有两个交错本地 DRAM 范围 `0..512 MiB`，远端 HostAdapter 的范围为 `0x100000000 + 4 MiB`，没有用本地 THLink AbstractMemory 绕过网络路径。PCI 兼容前端会出现原有 INT A 路由警告，但内核仍完成配置发现和驱动加载；本例没有使用该前端的中断或 BAR mmap 数据通路。

所有实验结束后的模拟进程均已清理。逐次机器可读证据见 `doc/simbricks-THLink-fs-validation.json`；它包含各实验命令、编译时间、退出码、端点快照、客体阶段和实际内存范围。四进程确定性请求源测试应独立验收；此处这些 Linux 引导实验不取代它，也不构成完整 Linux 应用已运行成功的证据。
