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

## 服务器一键运行

服务器入口是仓库根目录的 [run_THLink_tests.sh](../run_THLink_tests.sh)。在服务器的任意目录执行：

```bash
/home/jk/SimTHLink/run_THLink_tests.sh
```

脚本默认使用 `/home/jk/THLink-inputs/vmlinux` 和 `/home/jk/THLink-inputs/THLink-acceptance.img`；存在 `manifest.json` 时先校验内核和磁盘的 SHA-256。随后增量构建 `build/THLink/gem5.opt`，强制静态编译当前源码中的 guest 程序，将 strip 后的快照保存在本次输出目录并注入运行。它不使用输入目录中保留的旧 guest 程序。

默认执行全部六项，采用已验证的 ATOMIC→TIMING、单核 2.4 GHz、1 GiB 主机内存和 1 GiB 设备内存。无需 KVM 权限或手动拼接参数。Linux 启动和程序装载约需 20 分钟，启动超时默认 2400 秒，测试超时默认 1200 秒。命令在前台运行，完成后输出 PASS 或失败原因；只有六项及十种原子操作完整通过且报告中的二进制校验值一致才返回 0。同一 checkout 已有一键测试运行时，新调用会直接报错。

并发用例先准备命令并预热 CPU 循环，再在循环中启动设备的单个 100 次原子命令。验收配置将重复设备原子操作的发起间隔设为 10000 个设备周期（2.4 GHz 下约 4.17 微秒），为不同编译器生成的 CPU 程序提供可观测的交错窗口；设备模型其他配置默认仍为 1 个周期。CPU 和设备各 100 次、终值 200/400、旧值单调和操作交错的检查保持启用。

每次运行创建 `output/validation/THLink-server-时间-随机值/`，保留 `build.log`、`guest-build.log`、`runner.log`、`metadata.json` 和本次 guest 快照。测试结果位于其 `simulation/result.json`，逐项串口日志位于 `simulation/board.pc.com_1.device`。失败也保留日志，已有运行目录不会被覆盖。

只检查环境与输入文件，不编译或模拟：

```bash
/home/jk/SimTHLink/run_THLink_tests.sh --check
```

`--help` 列出可选环境变量。搬迁资源时可设置 `THLINK_INPUT_DIR`；`THLINK_JOBS` 调整编译并行数（默认 4），`THLINK_BOOT_TIMEOUT`、`THLINK_TEST_TIMEOUT` 调整超时。脚本不自动拉取 Git 或安装依赖；现有服务器已备好所需工具与镜像。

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

## 独立的小型 Linux 验收载体

服务器传输完整 Ubuntu 磁盘较慢时，可以额外创建一份 64 MiB 的 ext4 验收磁盘。它保留同一个提供的 Linux 内核和同一套 guest 测试；内核中的设备驱动、NUMA 节点、页表、PCI、DMA 和一致性通路仍实际执行。小磁盘替换的是用户空间启动环境，不改变六项测试条件。完整 Ubuntu 镜像的本地验证仍需单独保留。

构建只使用主机的 `cc`、静态 C 运行库、`mke2fs`、`debugfs`、`ldd`、`bash`、`numactl` 和所需命令，不需要 root、不安装系统包，也不读取或修改原磁盘。主机用户空间工具及其 ELF 依赖会复制到新磁盘；`manifest.json` 记录每个文件及内核的 SHA-256。PID 1 挂载 proc、sysfs、devtmpfs 和临时目录，再通过即时 MMIO `readfile` 读取原运行器的注入脚本并执行。

```bash
python3 scripts/build_THLink_acceptance_image.py \
  --kernel /path/to/vmlinux \
  --outdir output/validation/THLink-minimal-image

python3 scripts/run_THLink_acceptance.py \
  --kernel /path/to/vmlinux \
  --disk-image output/validation/THLink-minimal-image/THLink-acceptance.img \
  --kernel-arg init=/init --kernel-arg rootfstype=ext4
```

`--outdir` 必须是新目录。镜像包含 MBR，分区 1 从 1 MiB 开始，符合板子的 `/dev/sda1` 启动路径。生成器同时输出 `.img.gz`，传输后解压为 `.img` 再运行，并核对 manifest 中的 SHA-256。构建产物位于忽略的 `output/` 目录中，不提交二进制资源。

无 `/dev/kvm` 权限的服务器可在相同命令后增加 `--boot-cpu ATOMIC`。小镜像省去完整系统的服务启动，但仍须完成真实 Linux 引导；原子启动 CPU 的运行速度比 KVM 慢，可以增大 `--boot-timeout`。测试阶段仍切换至 TIMING CPU。所有设备内存放置和六项结果检查保持启用。

本机已在默认 3 GiB 主机内存、2 GiB 设备内存、2.4 GHz、单核配置下，用同一内核和 guest 程序完成这份小磁盘的六项实际验证。详细结果见 [小磁盘本地验证记录](THLink-minimal-image-validation.json)。这份记录描述本机 KVM→TIMING 的运行，服务器运行须另保留其实际结果。

本机还完成了相同 3 GiB / 2 GiB 配置的 ATOMIC→TIMING 全系统验证，六项及十种原子操作全部通过，实际用时 916.516 秒。采用标准 C++17 `std::destroy_at` 的最终 guest 版本也完成 KVM→TIMING 验证，六项全部通过。两次运行的二进制 SHA-256、CPU 切换时刻、DMA 与并发交错证据见[启动与编译兼容性验证](THLink-portability-validation.json)及[最终 guest 逐项日志](validation/THLink-big-node-portability.log)。

## 2026-12-14 服务器实测

服务器从远程分支 `codex/thlink-big-node` 获取源码，在 `/home/jk/SimTHLink` 完成 gem5 构建、GCC 11 静态 guest 构建和 Python 3.10 下的 71 项配置回归。服务器运行的 guest 是本地 GCC 13 构建并核对 SHA-256 的静态程序；服务器 GCC 11 构建产物与实际执行产物的校验值分别记录，二者来自同一份 guest 源码。

六项全系统验收全部通过。服务器无 KVM 访问权限，使用 ATOMIC→TIMING、单核 2.4 GHz、1 GiB 主机内存和 1 GiB 设备内存，实际用时 1171.809 秒。两个 DMA 方向各搬运 101 个元素、404 字节；两项一致性测试的最终值为 200、400，且 CPU 更新期间设备完成次数分别从 23 推进到 79、从 7 推进到 63。该配置保留要求的全部操作次数，只调整内存容量。详见[服务器验证记录](THLink-server-validation.json)和[逐项通过日志](validation/THLink-big-node-server.log)。

复用服务器现有资源运行同一套测试，运行器会自动创建新的输出目录：

```bash
cd /home/jk/SimTHLink
python3 scripts/run_THLink_acceptance.py \
  --kernel /home/jk/THLink-inputs/vmlinux \
  --disk-image /home/jk/THLink-inputs/THLink-acceptance.img \
  --guest-binary /home/jk/THLink-inputs/THLink_acceptance \
  --boot-cpu ATOMIC --host-memory 1GiB --device-memory 1GiB \
  --kernel-arg init=/init --kernel-arg rootfstype=ext4 \
  --kernel-arg quiet --kernel-arg loglevel=3 \
  --boot-timeout 1800 --test-timeout 1200
```

上述命令复用已验证的静态 guest。要运行服务器新编译的 guest，可去掉 `--guest-binary` 参数；默认使用 `tests/THLink_tests/THLink_acceptance`，其实际运行结果须保留为新的报告。
