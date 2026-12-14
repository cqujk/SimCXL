# THLink 大节点六项验收

本套测试按大节点项目的六项要求执行。原有 LSU、RAO、内存访问和指针追逐示例不能替代十种原子操作、两个 DMA 方向及两项并发一致性的逐值检查。

| 测试项 | guest 选项 | 检查内容 |
| --- | --- | --- |
| Load/Store | `--case load-store` | 输出 `numactl -H`；在设备 NUMA 节点分配变量，初值 10，CPU 读到 10、写 15、再读到 15 |
| 原子操作 | `--case atomics` | ADD、AND、OR、XOR、CSWAP，各 32/64 位；每次从 1 开始，核对返回旧值和最终值，CSWAP 同时检查比较成功和失败 |
| DMA read | `--case dma-read` | XPU 发起 DMA，将主机的 101 个元素（0 至 100）搬到设备内存，逐项比较 |
| DMA write | `--case dma-write` | XPU 发起 DMA，将设备的 101 个元素（100 至 200）搬到主机内存，逐项比较 |
| XPU 访问 CPU 内存一致性 | `--case coherence-host` | 主机变量从 0 开始，CPU 和 XPU 各执行 100 次原子加 1，最终为 200 |
| CPU 访问 XPU 内存一致性 | `--case coherence-device` | 设备变量从 0 开始，CPU 和 XPU 各执行 100 次原子加 2，最终为 400 |

执行 `--case all` 运行全部六项。测试从 PCI sysfs 映射 Type-2 的 BAR2 控制页（偏移 `0x1000`），不依赖磁盘镜像中的设备节点名称。物理内存位置通过 NUMA 信息及 pagemap 验证；缺少设备节点、页面位置不正确或无法读取 PFN 时测试失败。

设备执行原子操作时通过其一致性缓存端口发送 AMO；DMA 通过其 DMA 端口发起读事务，再发起写事务。CPU 初始化和逐项检查数组，搬运由设备执行。两个一致性用例由 CPU 与设备同时更新同一变量，并检查设备完成次数。

## 编译

在仓库根目录执行：

```bash
scons defconfig build/THLink build_opts/X86
scons setconfig build/THLink RUBY_PROTOCOL_THLink_MESI_TWO_LEVEL=y
scons build/THLink/gem5.opt --linker=lld -j4
make -C tests/THLink_tests THLink_acceptance
```

guest 程序需要静态链接，以便在现有镜像中运行。构建规则和可选编译参数见 [guest 测试说明](../tests/THLink_tests/README.md)。

## 运行

准备可启动的 `vmlinux` 和 `parsec.img`。镜像启动服务须执行 `m5 readfile` 中的 shell 脚本；内核须将设备内存加入独立的 NUMA 节点。默认主机节点 0、设备节点 1；可通过 `--host-node`、`--device-node` 调整。

```bash
python3 scripts/run_THLink_acceptance.py \
  --kernel /path/to/fs_image/vmlinux \
  --disk-image /path/to/fs_image/parsec.img
```

运行器先用 KVM 启动系统，在 guest 中解码、核对新测试程序并输出 `numactl -H`，随后通过第一次即时 MMIO 退出 切换到 TIMING CPU。六项检查在 TIMING CPU 下执行，第二次即时 MMIO 退出 结束模拟。测试程序的 `--m5-exit` 模式直接访问模拟器退出页，不依赖旧镜像内 m5 工具的退出 ABI。CPU 使用同一事件队列，退出不等待 KVM 同步量子。原始磁盘以只读方式打开，guest 写入进入本次模拟的 COW 层；新程序通过 readfile 注入到 guest 的 `/tmp`。

默认使用 1 个 CPU 核、2.4 GHz、3 GiB 主机内存和 2 GiB 设备内存。CPU 与 XPU 是独立请求方，单 CPU 核也可与 XPU 并发。若需更改配置，可用 `--cores`、`--clock`、`--host-memory`、`--device-memory` 和 `--test-cpu O3`。KVM 需要当前用户能够读写 `/dev/kvm`；无 KVM 环境可选 `--boot-cpu ATOMIC`，启动会慢很多。

单独重跑 DMA read 示例：

```bash
python3 scripts/run_THLink_acceptance.py \
  --kernel /path/to/vmlinux --disk-image /path/to/parsec.img \
  --case dma-read --boot-timeout 600 --test-timeout 1200
```

`--boot-timeout` 和 `--test-timeout` 分别限定启动、测试的实际秒数；`--max-ticks` 限定两次退出事件之间的模拟 tick 数。若镜像在执行 readfile 之前额外发出 `m5 exit`，用 `--boot-exits N` 指定次数，保持切换发生在测试脚本的 READY 标志之后。默认没有额外退出。

## 验收证据

每次运行创建独立输出目录，默认在 `output/validation/THLink-acceptance-*`。退出码为 0 才表示本次请求的测试全部通过。

- `result.json`：运行命令、资源路径和大小、guest 二进制 SHA-256、实际用时、模拟器退出码和总体结果。
- `acceptance-result.json`：模拟器核验的六项结果、十种原子操作结果、CPU 切换 tick 及 guest 日志路径。
- `host.log`：模拟器输出，编译协议不符、端口错误或退出异常等可从这里定位。
- `board.pc.com_1.device`：guest 串口，包含 NUMA 信息、逐项数据和失败原因。

全部通过时，guest 输出六个 `THLINK_CASE_PASS case=...`、十个 `THLINK_ATOMIC_PASS op=... width=...` 和 `THLINK_SUITE_PASS cases=6 atomic_variants=10`。运行器还要求 guest 返回值为 0、发生完整的启动/切换/结束流程。只有完成这些检查的实际运行可标记为验收通过；仅编译成功或生成脚本不代表六项验收通过。

缺少节点 1 时先检查内核是否识别设备内存以及启动服务是否加载内存驱动。请使用能提供所需 NUMA 节点的镜像，不要把设备测试改为分配到主机节点。

## 2026-12-14 本地实测

提供的 Linux 内核和原始 24 GiB 镜像已完成六项验收，全部通过；主机与设备一致性终值分别为 200、400，并记录到 CPU 更新期间设备完成计数继续推进。详见[验证记录](THLink-acceptance-validation.json)与[逐项结果](validation/THLink-big-node-local.log)。原镜像保持只读，测试通过 readfile 注入。
