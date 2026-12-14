# 静态池化／硬件一致性共享：Linux 全链路验收

运行时申请、共享和交还容量的 `--dcd` 路径，见[独立 FM 与动态容量全链路验收](simbricks-THLink-dcd-fm.md)。

入口：`scripts/run_simbricks_THLink_shared_fs.py`。实际测试结果写入所选输出目录的
`summary.json`；只有真实执行、消息和数据检查全部满足时，`passed` 才为 true。
`--validate-only` 的 scope 为 configuration-only，不是全链路通过。

## 使用已有 Linux 产物

指定现有外部 Linux 产物的实际位置：

- `--kernel`：包含模拟器对象驱动的 Linux 内核。
- `--disk-image`：可启动且执行 readfile 脚本的只读原始磁盘。
- `--linux-source`：外部 Linux 源码；或用 `--linux-uapi-header` 直接指定其模拟器 UAPI 头文件。

启动器只读取这些产物，guest 各使用独立的 `disk.cow`。它会编译一个静态 x86-64
测试程序，再通过 gem5 readfile 脚本的 base64 数据注入 guest，不依赖磁盘中工具的
安装路径。[UAPI 导出器](../scripts/export_THLink_uapi.py) 自动识别外部头中的
`*_ABI_VERSION` 与 `*_IOCTL_MAGIC` 前缀，生成本次输出目录下的
`headers/linux/THLinksim.h`；仅转换公开名称，保持数值 ABI 和结构布局。其余 userspace
类型使用主机已安装的标准 Linux UAPI 头，避免直接把内核整个 include/uapi 当作用户头目录。
运行器默认使用 UAPI 结构前缀生成实际内核模块参数，必要时通过
`--external-module-prefix` 显式指定。仓库改名不修改外部 Linux 源码、二进制或设备节点名称。

```bash
cd /path/to/SimTHLink
export GUEST_KERNEL=/path/to/vmlinux
export GUEST_DISK_IMAGE=/path/to/guest.img
export LINUX_SOURCE=/path/to/linux-source
# 先编译支持 shared/BI 的 gem5。
JOBS=1 bash scripts/build_simbricks.sh

# 两 Linux 主机、两四表交换机、两 Type-3；SimpleMemory 便于首先验收协议。
python3 scripts/run_simbricks_THLink_shared_fs.py \
  --kernel "$GUEST_KERNEL" --disk-image "$GUEST_DISK_IMAGE" \
  --linux-source "$LINUX_SOURCE" \
  --output output/validation/THLink-shared-fs-simple \
  --rounds 8 --native-media simple --timeout 1800

# 使用原生 Type-3 的 DDR 介质路径。
python3 scripts/run_simbricks_THLink_shared_fs.py \
  --kernel "$GUEST_KERNEL" --disk-image "$GUEST_DISK_IMAGE" \
  --linux-source "$LINUX_SOURCE" \
  --output output/validation/THLink-shared-fs-ddr \
  --rounds 8 --native-media ddr --timeout 1800
```

## 启动与时钟边界

默认 KVM 仅用于 OS fast-forward，不访问待测 THLink 数据：

1. 固定拓扑已配置，SimBricks 链路完成握手。
2. 每台主机把 E820 type-20 aperture 通过外部模块的 `<前缀>.mode=reserved` 参数留出。
3. host adapter 延后启动传输调度；OS 在 KVM 上启动并安装测试程序。
4. guest 写出 ROI 标记；注入程序通过明确的 MMIO m5op 执行即时 exit，
   位于任何 THLinkSIM ioctl 和远端数据访问之前。
5. Python 断言 host adapter 在启动阶段 `accepted == 0`。
6. 切换到 TimingSimpleCPU，激活 THLink transport 的相对时间零点。
   启动配置显式使用单 event queue 与 `sim_quantum=0`，避免标准 KVM
   Simulator 的默认 1ms quantum 把 exit 推迟并让 KVM 越过 ROI 边界。
7. 后续 ioctl、mmap、普通共享读写与 BI 都在保守同步的 timing ROI 中执行。

每台主机的 OS 启动绝对 tick 可以不同。链路时间为
`relative_tick = absolute_tick - origin_tick`，端点从相对零点开始。
共同停止文件中的数值也是相对 tick；禁止将不同进程的绝对 tick 直接比较或称为
“同一绝对时刻停止”。日志同时保留两个时间域。

可使用 `--boot-cpu timing` 从一开始运行 TimingSimpleCPU，但数据路径仍在明确
ROI 激活后开始。此模式的 Linux 启动墙钟时间明显更长。

## 数据与一致性接线

共享测试的直接启动固件通过 `X86FsLinux.wb_mtrr_ranges` 为本地 RAM 和
reserved THLink 窗口配置明确的 WB MTRR；其余地址保持默认 UC。没有该配置时，Linux
可能把非 System RAM 的 WB PFN 映射降为 UC，驱动的 WB 标志本身不足以改变该结果。
KVM 的 MSR migration 索引列表在部分宿主上不包含 MTRR；适配器显式同步变量
MTRR 与 default-type 寄存器，既用于启动，也用于 KVM→Timing 状态交接。
guest ready 报告保留 `/proc/mtrr`，HostAdapter 继续拒绝把 UC/direct store 冒充
共享缓存写回。

共享测试使用 Classic 缓存层次。adapter 直接连接 coherent membus 的 mem-side
端口；THLink aperture 不经过非一致性的 IOXBar / THLinkBridge。普通 PCI 和其他 I/O
仍经原桥路径。主机没有 THLink aperture 的本地 AbstractMemory 数据备份。

测试采用 `configs/simbricks/topologies/pbr_shared.json`：

- 两主机首 256MiB HPA 窗口映射到 mem1 的独立 LD/backing，作私有池化。
- 第二 256MiB 窗口映射到 mem2 的两个 LD，但显式共享同一 backing。
- mem2 的 LD0/LD1、两个主机的共享窗口都声明 coherent。
- PBR FPort 路由到最终设备 PID；设备边缘转换为 LD-ID。无 VCS/vPPB 对象。

## Guest 测试实际做什么

`tests/THLink_tests/THLink_shared_guest.c` 直接使用现有 Linux ioctl ABI：

1. 在 `/dev/*simctl` 中发现并验证控制设备及 ABI 版本；也可通过 `THLINK_CONTROL_DEVICE` 显式指定节点。
2. 注册私有 pool 和 WB + COHERENT shared extent。
3. 分配私有页、检查零值、写入各主机不同的数据。
4. attach 共享页，两主机使用不同控制缓存行上的 release/acquire 序列号和应答。
5. A 写入完整 64B payload，B 校验后应答，循环多轮。
6. 再检查私有页未被另一主机破坏。
7. 成功后程序直接执行 m5 exit，并保留 fd/mmap，不退回 shell，不触发驱动
   close/unregister 的缓存维护来替代测试过程中的一致性。

共享通信没有 UC、CLFLUSH、跨内核 futex 或共享 locked RMW。私有 pool 的独立
backing 检查在写入后与最终重读前，仅对私有页执行 CLFLUSH，以防各主机缓存遮蔽
错误的介质别名；这些指令不作用于共享页。声明 COHERENT 只用于
驱动映射授权，真正一致性必须由模拟器 BI + dirty writeback 路径提供。

## 验收证据

启动器除检查两个 guest 的数据成功标记，还检查：

- 各节点使用同一相对停止 tick，业务事务与 transport idle。
- 两主机有真实远端访问，设备有共享 backing。
- 设备 DCOH `bisnp_sent` 和 `birsp_received` 非零。
- 设备 `writebacks_during_bi` 非零。
- 主机 `bi_dirty_writebacks` 非零，证明真实缓存 snoop 找到脏数据。
- 原生内存后端在停止后按既有 quiesce + m5.drain 路径排空。

失败／超时也保留 `summary.json`、逐进程 `process.log`、guest console、snapshot、
commands、trace 和部分 guest 结果，不能把“内核启动成功”视为共享全链路成功。

初版验收范围是每主机单核、保守独占 cache fill、一消息一 256B 语义 FLIT。
它不表示已验证多核 Ruby、所有合法事务编码、全部 BI block/race/RAS、逐 Slot
多消息 packing 或物理层 CRC/FEC。

## 已执行结果（2026-12-10）

实际记录：[`simbricks-THLink-shared-fs-validation.json`](simbricks-THLink-shared-fs-validation.json)。

| 全链路用例 | 轮数／queue depth | 设备共享 BI／BIRsp | 真实脏数据 BI 写回 | 结果 |
| --- | --- | --- | --- | --- |
| SimpleMemory | 2／1 | 18／18 | 6 | PASS |
| 原生 DDR | 2／1 | 18／18 | 6 | PASS |
| 原生 DDR | 8／1 | 116／116 | 24 | PASS |

计数以各目录 `summary.json` 为准；不同合法运行的等待竞争会改变保守独占策略产生的
BI 数量。三次均使用两个真实 Linux 6.12 guest，全部六进程返回 0，六类 credit
归还、所有链路双向计数平衡、同相对时刻停止和原生后端排空检查通过。
内核 SHA256 与报告一致，磁盘原始文件的大小和 mtime 在运行前后保持不变。

验收目录：

- `output/validation/THLink-shared-fs-simple-pass`
- `output/validation/THLink-shared-fs-ddr-pass`
- `output/validation/THLink-shared-fs-ddr-rounds8`

DDR8 轮的两主机分别产生 16 和 8 次 dirty BI writeback；设备 DCOH 观察到 24 次
BI 期间写回。guest 保持共享映射与文件描述符存活到 CPU 停止，共享通信不依赖
退出／解除注册时的驱动缓存维护。

这些运行的 BIConflict 计数为 0，因此不把它们当成 Early/Late Conflict 覆盖。
首版既有失败目录也保留了诊断：KVM exit quantum、固件 MTRR、KVM MTRR 同步和
停止文件发布竞争都已经修正；失败运行没有被计入上表。

默认参数并发回归也已通过：

```bash
python3 scripts/run_simbricks_THLink_shared_fs.py \
  --output output/validation/THLink-shared-fs-default-ddr-fixed \
  --rounds 8 --native-media ddr
```

这次采用默认 `queue_depth=8`、`ring_entries=256`，不是通过缩小队列规避竞争。
两主机分别观察到 6、7 次 `host_bi_reprobe`：BI 与已有 postInvalidate 瞬态重叠时，
先等原 MSHR 目标完成，再重新发起真实缓存 snoop。设备共完成 290 次 BI/BIRsp，
26 次 BI 期间脏写回，全部 guest、信用、链路、停止与后端排空检查通过。
该用例验证了原默认深度失败分支的修复；其 BIConflict 计数仍为 0，与这项本地
MSHR 重探测竞争覆盖分开记录。
