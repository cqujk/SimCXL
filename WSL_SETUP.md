# SimTHLink WSL 测试环境

以下命令在实际的 Git 仓库根目录执行；将示例 `/path/to/SimTHLink` 替换为本地 checkout 路径。

本次配置使用 Ubuntu 24.04 / WSL2、GCC 13、Python 3.12、SCons 和 lld。
下文保留原有 WSL 环境的构建和验证记录。大节点六项验收使用独立的[运行说明](doc/THLink-big-node-acceptance.md)。

## 安装与构建

```bash
cd /path/to/SimTHLink
bash scripts/setup_wsl.sh     # 依赖已安装时无需重复执行
bash scripts/build_wsl.sh
```

构建脚本生成 `build/X86/gem5.opt`，使用 lld 链接器，默认 3 个编译任务。
当前 WSL 约有 7.6 GiB 内存，不建议直接使用 `-j$(nproc)`。
可以通过 `JOBS=2 bash scripts/build_wsl.sh` 降低内存占用。
构建日志为 `output/validation/build.log`。
构建脚本会恢复 ZIP 解压时丢失的构建辅助脚本执行权限，避免 Kconfig/libelf
辅助脚本报 `Permission denied`；不改变这些脚本的内容。

依赖通过 apt 管理，不需要对系统 Python 使用 `pip --break-system-packages`。
原仓库 `requirements.txt` 中的 mypy/pre-commit 是开发工具，不是运行本次样例的必需项。

## 无镜像测试

```bash
cd /path/to/SimTHLink
bash scripts/test_wsl.sh
```

脚本依次执行仓库原有的 Hello 样例、THLink Type 3 ASIC/FPGA 参数两种模式和
Python 单元测试。输出保存在 `output/validation/`。
脚本使用原始 Python 单元测试运行器，不跳过测试。3 个缺失的资源测试数据由
`scripts/prepare_pyunit_resources.py` 预先准备，下载量合计约 31 KB，逐项校验
哈希后缓存到 `tests/gem5/resources/`。这些文件只是 CSV/JSON/SimPoint 数据，
不含 guest 内核或磁盘镜像。缓存有效时不再下载。

C++ 单元测试可另外执行（会构建并运行 X86 配置启用的测试）：

```bash
bash scripts/test_cpp_wsl.sh
```

GoogleTest XML 报告保存在 `build/X86/unittests.opt/`，汇总为
`output/validation/cpp-units.json`。统计区分已通过、已跳过和原本禁用的案例。

也可以单独执行：

```bash
build/X86/gem5.opt -d output/hello configs/learning_gem5/part1/simple.py
build/X86/gem5.opt -d output/THLink-asic tests/THLink_tests/type3_smoke.py
build/X86/gem5.opt -d output/THLink-fpga tests/THLink_tests/type3_smoke.py --is-asic False
```

THLink 测试的数据通路为 `MemTest → THLinkBridge → THLinkMemCtrl → SimpleMemory`。
MemTest 按自身写入参考值校验读取数据，默认要求完成 10,000 次读取，并检查桥和
控制器的请求、响应成功计数均大于零。它验证 THLink.mem 时序通路和数据一致性。
此测试使用 SimpleMemory 作为后端，不等同于完整 DRAM 模型的性能标定。

## 无镜像测试边界

以上测试不需要内核、磁盘镜像、sudo 或 KVM；首次准备小型单测数据时需要联网。
这些测试不验证 guest 驱动、NUMA 内存分配、
THLink Type 1/2 加速器或 Ruby 一致性协议。

仓库原有 `configs/example/gem5_library/x86-THLink-type3-with-classic.py` 仍指向
作者机器的 `/home/xxx/code/fs_image/`。该配置中 `--test_cmd` 对应的执行行被注释，
实际 guest 命令为 `/home/test_code/simple_test`。本机新增独立全系统测试入口，
自动使用项目根目录的 `vmlinux` 和 `parsec.img`，见下节。

Type 1/2 的 Ruby 协议构建命令（本轮无镜像测试不使用）：

```bash
scons defconfig build/X86_THLink_MESI build_opts/X86
scons setconfig build/X86_THLink_MESI RUBY_PROTOCOL_THLink_MESI_TWO_LEVEL=y
scons build/X86_THLink_MESI/gem5.opt --linker=lld -j3
```

`/dev/kvm` 已确认可用，用户 `jiake` 已加入 `kvm` 组。
已有终端若仍显示权限不足，重新进入 WSL 终端后再检查 `id`。

## 有镜像的全系统测试

本机现已提供：

- `vmlinux`：x86-64 Linux 6.12.0+ 内核，包含本项目定制的 THLink/NUMA 支持。
- `parsec.img`：24 GiB 原始磁盘镜像，MBR 第 1 分区为 ext4，包含 Ubuntu
  18.04.2 用户空间、numactl、m5、编译器和基准程序。文件名不代表自动运行
  全部 PARSEC；实际执行的程序由 readfile 脚本选择。

```bash
cd /path/to/SimTHLink
bash scripts/test_fs_wsl.sh asic
bash scripts/test_fs_wsl.sh fpga
```

默认使用 1 个 CPU、3 GiB 普通内存、1 GiB THLink 内存。以 KVM 快速启动，guest
第一次 `m5 exit` 后切换到 Timing CPU 并清零统计，再运行：

```bash
numactl -N 0 -m 1 /home/test_code/simple_test
```

该程序从磁盘镜像加载，在 guest Linux 中分配 8 MiB 数组，构造指针链并执行
1,000,000 次依赖读取。测试要求最终索引为 36864、THLink 驱动加载、节点 1 存在、
guest 报告成功、THLink 控制器 Timing 请求/响应均大于零，并按预期退出。

模拟磁盘使用 `RawDiskImage(read_only=True)` 外加 `CowDiskImage`，guest 的文件系统
写入留在写时复制层中，不修改原始 `parsec.img`。本分支板级代码已把磁盘设备设为
`/dev/sda1`，因此配置中不再附加 `root_partition='1'`，避免生成 `/dev/sda11`。

每次结果写入独立的 `output/validation/fs-THLink-asic-<时间>-<PID>/` 或 FPGA 目录：

- `host.log`：宿主 gem5 日志。
- `board.pc.com_1.device`：guest 串口、启动、NUMA 和应用输出。
- `fs-result.json`：退出、CPU 切换、指针链结果与 THLink 请求/响应检查。
- `stats.txt`、`config.ini`、`config.json`：统计和实际模型配置。

默认宿主超时为 600 秒，超时视为失败，不当作成功退出。可通过
`TIMEOUT_SECONDS=1200 bash scripts/test_fs_wsl.sh asic` 调整；无需 sudo。
没有 KVM 时可显式加 `--boot-cpu ATOMIC`，但本轮未验证该慢速启动路径。
`THLink_SIZE=8GiB` 可扩大容量；当前短测默认 1 GiB 以控制 WSL 内存压力。

本轮已在 2026-11-19 通过 ASIC 与 FPGA 两种全系统模式，使用 `parsec.img` 和
`vmlinux`，配置 KVM 启动后切换 Timing CPU，THLink 容量为 1 GiB：

| 模式 | `simple_test` 结果 | THLink 控制器请求/响应 |
| --- | --- | --- |
| ASIC | PASS，最终索引 36864 | 174,433 / 174,433 |
| FPGA | PASS，最终索引 36864 | 174,500 / 174,500 |

guest 报告 Linux 6.12.0+、NUMA node 0/1，node 1 识别容量约 1007 MiB；设备驱动加载并
创建由外部内核命名的设备节点。仓库改名不修改既有内核或镜像；大节点新测试通过 PCI sysfs 发现控制页。
结果日志位于各自的 `output/validation/fs-THLink-*/` 目录。

本测试覆盖实际 guest 启动、镜像根文件系统、定制驱动探测、NUMA 绑定及 THLink.mem
通路。没有运行完整 lmbench/STREAM/PARSEC 套件，不验证 Type 1/2 或 Ruby。
8 MiB 指针链可能大量命中 96 MiB L3，不能把程序的 cycles/access 直接视为
纯 THLink 延迟。缩小容量的 DRAM 模板可能输出容量不匹配警告，本轮用于功能短测，
不能据此做未经校准的硬件性能结论。串口还报告 THLink PCI INT A 未找到；当前 guest
内存测试通过且请求/响应已完成，但本轮不覆盖依赖该设备中断的场景。

## 镜像的作用及与无镜像测试的区别

`vmlinux` 提供内核：启动、驱动、页表、内存管理、NUMA 和系统调用。
`parsec.img` 提供虚拟硬盘中的根文件系统：init/systemd、shell、动态库、程序及数据。
本启动流程由 gem5 直接加载内核，再让内核挂载磁盘中的根分区。
CPU、缓存、THLink 链路和内存时序仍由 SimTHLink 的配置和模型决定，不由磁盘镜像决定。

| 对比 | 无镜像测试 | 有镜像的全系统测试 |
| --- | --- | --- |
| 是否启动 guest Linux | 不启动；MemTest 直接发流量，Hello 用 SE 模式 | 启动内核并挂载根文件系统 |
| 程序/流量来源 | 测试器、宿主单测或直接加载的 SE 可执行文件 | 镜像内真实 Linux 用户程序 |
| 覆盖重点 | 组件逻辑、协议通路、MemTest 返回数据一致性 | 内核/驱动/NUMA/应用与硬件模型的联通 |
| 操作系统行为 | 不覆盖完整 guest OS | 包含页分配、系统调用、调度和中断等行为 |
| 运行开销 | 较小，适合快速回归 | 更大，需要启动和模拟操作系统 |
| 结果关系 | 便于隔离组件问题 | 增加软件栈集成验证；不能替代前者的细粒度检查 |

完整系统并不自动保证硬件性能精确；还需要合适的 CPU 模式、统计区间、缓存、
工作集、内存几何参数及硬件校准。本轮 KVM 只用于启动，不用于报告性能。

## 本机无镜像验证结果

验证日期：2026-11-19（Asia/Shanghai），实际使用 `build/X86/gem5.opt`，版本
23.1.0.0。无镜像组合脚本已返回退出码 0。

| 测试 | 实际结果 | 日志 |
| --- | --- | --- |
| Hello 原有 SE 样例 | 输出 `Hello world!` 并正常退出 | `output/validation/hello.log` |
| THLink Type 3 ASIC 参数 | 10,000 次读、5,422 次写，PASS | `output/validation/THLink-asic.log` |
| THLink Type 3 FPGA 参数 | 10,000 次读、5,581 次写，PASS | `output/validation/THLink-fpga.log` |
| 完整 Python 单元测试 | 100 项，全部通过，无跳过 | `output/validation/pyunit.log` |
| X86 C++ 单元测试 | 888 通过、1 跳过、11 原有禁用；0 失败、0 错误 | `output/validation/cpp-units.json` |

C++ 共登记 900 项，889 项进入执行（其中 1 项运行时跳过）。未启用原有的禁用
案例，也未把跳过或禁用案例记为通过。THLink 测试在第 10,000 次读取完成时结束，
可能仍有在途事务，因此请求/响应累计数不要求相等；读取内容由 MemTest 逐项比对。

### 本地兼容性修复

- 恢复 ZIP 解压丢失的构建脚本执行权限。
- `src/systemc/core/SConscript`：可选链接标志探测期间临时隔离 `LIBS`，避免
  SCons 配置探测递归构建 libelf 后静默遗漏最终链接；探测后恢复原库列表。
- 两个 Python 测试 fixture：把 6 个旧式字符串资源引用更新为当前接口要求的
  `id/resource_version` 对象。
- suite 测试：验证延迟解析对象的公开 workload 接口、资源 ID/版本、函数和参数，
  替换对立即创建 `WorkloadResource` 实例的过时假设；未改动运行时资源接口。

与原始 ZIP 对比的修改记录：`output/validation/local-compatibility.patch`。
Python 修复前文件备份在 `output/validation/before-pyunit-fix/`，初次失败日志保留为
`output/validation/pyunit-before-fix.log`。新增配置脚本及 THLink 测试本身位于
`scripts/` 和 `tests/THLink_tests/`，不包含在该兼容性补丁中。
