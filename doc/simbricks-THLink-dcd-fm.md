# 运行时容量分配：Linux + 独立 FM + gem5 / SimBricks

`--dcd` 在固定的两主机、两交换机、两 Type-3 拓扑上运行。启动时用户得到 **0 字节** 授权。申请与交还都发生在 Linux 切换到 TimingSimpleCPU 之后。控制面是独立 Python FM 进程；数据面是 6 个 gem5 进程、5 条双向 SimBricks 链路。

## 从工作区运行

```bash
cd /path/to/SimTHLink
# 按实际位置填写外部内核源码、基线产物和只读磁盘。外部文件不随仓库改名。
export LINUX_SOURCE=/path/to/linux-source
export KERNEL_BASELINE=/path/to/kernel-baseline
export GUEST_DISK_IMAGE=/path/to/guest.img
export DCD_ARTIFACT="$PWD/output/THLink-dcd-kernel"
# 已有产物时直接从 python3 开始。重建时使用两个脚本：
bash scripts/build_THLink_dcd_kernel.sh
JOBS=2 bash scripts/build_simbricks.sh

# 共享与池化，Linux WB 缓存，DDR，4 KiB DC 块，4 ns 合包窗
python3 scripts/run_simbricks_THLink_shared_fs.py --dcd --native-media ddr \
  --kernel "$DCD_ARTIFACT/boot/vmlinux" --disk-image "$GUEST_DISK_IMAGE" \
  --linux-source "$LINUX_SOURCE" \
  --rounds 8 --output output/validation/THLink-dcd-fs

# 将每台设备给 FM 使用的预算限制为 32 KiB。强制主机 B 向 A 交接私有容量
python3 scripts/run_simbricks_THLink_shared_fs.py --dcd --native-media ddr \
  --kernel "$DCD_ARTIFACT/boot/vmlinux" --disk-image "$GUEST_DISK_IMAGE" \
  --linux-source "$LINUX_SOURCE" \
  --rounds 4 --dc-budget-bytes 32768 --dc-limit 3 \
  --output output/validation/THLink-dcd-fs-pressure

# 验证不同块大小、更多合包以及真实跨 FLIT 负载
python3 scripts/run_simbricks_THLink_shared_fs.py --dcd --native-media simple \
  --kernel "$DCD_ARTIFACT/boot/vmlinux" --disk-image "$GUEST_DISK_IMAGE" \
  --linux-source "$LINUX_SOURCE" \
  --rounds 2 --dc-block 65536 --pack-timeout-ps 128000 \
  --output output/validation/THLink-dcd-fs-simple64k

# 静态旧路径回归：原内核，无 FM
python3 scripts/run_simbricks_THLink_shared_fs.py --native-media ddr \
  --kernel "$KERNEL_BASELINE/boot/vmlinux" --disk-image "$GUEST_DISK_IMAGE" \
  --linux-source "$LINUX_SOURCE" \
  --rounds 2 --output output/validation/THLink-dcd-static-regression
python3 -m unittest discover -s tests/simbricks -p 'test_THLink*.py'
```

使用 KVM 启动（需能访问 `/dev/kvm`），`--boot-cpu timing` 是较慢的备选路径。上述环境变量分别指定外部资源与新内核产物目录；若直接使用已有 DCD 内核，将 `--kernel` 改为其真实路径即可。`KERNEL_BASELINE` 需包含 `boot/config`；构建脚本默认复用其 `build` 目录，也可用 `KERNEL_BUILD` 指定空的绝对路径。输出的内核、配置、System.map、兼容 UAPI 和 SHA256SUMS 位于 `DCD_ARTIFACT` 中。每个 guest 使用独立 COW；测试 ELF 静态编译后由 readfile 注入。新运行请另选输出目录，以免覆盖同名测试结果。

[UAPI 导出器](../scripts/export_THLink_uapi.py) 通过外部头中的 `*_ABI_VERSION` 和 `*_IOCTL_MAGIC` 识别协议前缀，生成 THLink 命名的兼容头，保持常量、ioctl 编号与结构布局。构建脚本据此检查外部内核真实的 `CONFIG_<前缀>_OBJECTS=y`；可用 `LINUX_UAPI_HEADER`、`EXTERNAL_OBJECTS_CONFIG` 显式指定头文件和配置项。运行器的 `--linux-uapi-header` 可直接指定外部头文件，`--external-module-prefix` 可覆盖从 UAPI 推断的模块参数前缀。外部源码、镜像中的模块和设备节点保留自身名称，运行器不会将其改名。

## 如何跟踪一次申请

1. 入口 [run_simbricks_THLink_shared_fs.py](../scripts/run_simbricks_THLink_shared_fs.py) 先验证 [静态拓扑](../configs/simbricks/topologies/pbr_shared.json) 的路由、LD 和 BI 返程，随后根据 `--dcd` 在运行快照生成 `dc` 配置、开启 packed 模式、启动独立 FM。源拓扑保留静态模式，勿直接改源 JSON 的 `runtime_fm`。固定的是窗口、LD 绑定和四张表。`mem1` 具有两个独立的 256 MiB 池化窗口，`mem2` 给两个 LD 提供可共享的 256 MiB 窗口；每主机第一个窗口首个 DC 块预留，首 4 KiB 为 UC 邮箱。
2. 外部 Linux 驱动使用自身的模块参数与控制设备名称。[主机配置](../configs/simbricks/THLink_shared_fs_host.py) 根据外部前缀生成 `<前缀>.mode=reserved` 和 `<前缀>_objects.dc_base=<邮箱地址>` 启动参数；guest 在 `/dev/*simctl` 中查找并验证 ABI，也可用 `THLINK_CONTROL_DEVICE` 显式指定。运行时不允许静态 REGISTER 绕过授权。初始命名空间管理员用兼容头中的 `THLinkSIM_GET_CAPS` 检查 `THLinkSIM_CAP_DCD`，然后传入清零的 `struct THLinksim_dc`，填 16 字节非零 UUID、kind 和申请字节数，执行 `THLinkSIM_DC_REQUEST`。成功返回对齐后的 size、HPA 与租约代号 lease；失败时忽略输出。
3. [主机适配器](../src/simbricks/THLink_pbr_host.cc) 将管理页读写与缓存行流量分开。每台主机一个在途命令，轮询不阻塞 gem5 事件循环。[独立 FM](../scripts/THLink_fm.py) 从专属 Unix `SOCK_SEQPACKET` 通道确定发起者，`OFFER` 先占位。驱动检查 HPA、创建 pending 对象、回写用户参数；失败则 `CANCEL`。执行 `ACCEPT` 时设备安装映射并确认，随后驱动才允许枚举和映射。`adding` 和 `releasing` 期间都不允许重复分配该范围。
4. `POOL` 使用 `THLinkSIM_ALLOC` 从该授权中取出按页对齐的子对象，Linux 保证零初始化。`SHARED` 使用 `THLinkSIM_ATTACH`，两台主机分别申请相同 UUID 和相同对齐容量，才能各自获得对象 fd。二者都对该 fd 执行 `mmap(...,MAP_SHARED,fd,0)`。后续用普通 load/store；示例使用 release/acquire、分行的 sequence/ack 及 64 B payload。见[实际运行的用户程序](../tests/THLink_tests/THLink_shared_guest.c)；兼容 UAPI 保存在本次输出目录的 `headers/linux/THLinksim.h`。
5. [设备](../src/simbricks/THLink_pbr_device.cc) 由 LD-ID 选择 HPA 解码器，得到 LD 内 DPA；运行时再查该 LD 的有效 extent，缺失则拒绝，命中则 `media = backend_base + backing + DPA - extent.dpa`。DCOH 按最终介质行查目录；BI 按目标 LD 的 extent 反查目标主机 HPA。例：8 轮 DDR 记录中 A 的 LD0 / DPA 4096 和 B 的 LD1 / DPA 0 都映到 mem2 偏移 0，分别使用 HPA `0x110001000` 和 `0x110000000`。两主机用相同 UUID 申请私有池则映到不同后端。
6. `munmap` 和 `close` 都完成后再调用 `THLinkSIM_DC_RELEASE`，传回原 UUID 和 lease。仍有 fd 或 VMA 时 `EBUSY`，同名新授权拒绝过期 lease。最后一个对象引用释放时驱动刷新映射，主机等在途请求和 BI 排空，设备检查该范围的操作与 BI，再删映射和目录成员。最后一名已接受的成员退出才清除整段目录和字节有效掩码。后续新租约读未写字节返回零，仍访问原生后端；这是逻辑归零，不计物理擦除开销。只有预留、尚未接受的共享请求不能让旧内容继续存活。

## 可调参数与分配策略

| 参数 | 默认值 | 含义 |
|---|---:|---|
| `--dc-block` | 4096 B | 容量分配单位，至少 4 KiB、2 的幂。改变分配粒度不改变 64 B 缓存行。 |
| `--dc-limit` | 256 | 每台设备的授权跟踪项上限。共享成员各占一项，同一后端只计一次容量。本工作负载至少需要 3 项。 |
| `--dc-budget-bytes` | 0 | 每台设备可分配的介质字节数，0 用全部；非零须按块对齐且不超出物理容量。 |
| `--dc-latency-ps` | 500000 | ACCEPT / RELEASE 从主机发出到设备允许生效的最短模拟时间，默认 500 ns。 |
| `--pack-timeout-ps` | 4000 | 打包器等待窗口，默认 4 ns，与控制面延迟独立。 |

FM 先筛选主机可达且用途匹配的区域，再检查跟踪项、HPA 和后端空间。优先选择已预留字节数 / 设备预算最小的候选，平局依次按设备名、HPA 选择。加入已有共享对象时必须匹配设备与共享组。当前拓扑的池化和共享各有一台候选设备，因此本次实验没有检验多候选负载均衡。该指标衡量容量占用，不反映瞬时访存带宽、排队或链路冷热。

每次申请在 HPA 和后端各取一个连续区间，按地址从低到高首次适配。即使总空闲量足够，两个分离的 8 KiB 空洞也不能满足一次 16 KiB 申请。跟踪项不足、窗口不足或找不到连续后端都可能返回 `ENOSPC`。当 `--dc-budget-bytes` 等于 `2 * max(16384, dc_block)` 时，启动器自动启用额外的跨主机容量争夺用例。

## 已跑通的全系统验收

以下为[本次运行的结果摘录](simbricks-THLink-dcd-validation.json)，原始结果路径见各项的 `source`。每组 `summary.json` 均为 `passed: true`。三组动态测试每组 7 个进程，静态回归 6 个进程，全部退出码为 0。

| 场景 | 接受 / 释放 | 逐跳消息 / 发送 FLIT | 带续传状态的 FLIT | BISnp / BIRsp | BI 期间写回 |
|---|---:|---:|---:|---:|---:|
| DDR，8 轮，4 KiB 块 | 8 / 8 | 3981 / 2906 | 0 | 135 / 135 | 24 |
| DDR，4 轮，32 KiB 预算 | 9 / 9 | 3327 / 2660 | 0 | 67 / 67 | 15 |
| SimpleMemory，2 轮，64 KiB 块，128 ns 合包 | 8 / 8 | 1872 / 707 | 82 | 20 / 20 | 6 |
| 静态 DDR，2 轮，旧路径 | — | — | — | 19 / 19 | 6 |

- 压力组的 `fm.jsonl` 记录了主机 A 申请失败（相对时间 544252554 ps）、B 交还 mem1 偏移 0 的 16384 B（595600001 ps）、A 重试获得同一区间（646800001 ps）。A 随后写入、刷新并读回，验证真实访问。
- 每组动态测试都验证了用户参数回写失败后的两次 CANCEL、对象仍被占用时拒绝释放、过期租约拒绝，以及重新授权后共享对象读零。退出时 `fm-result.json` 的 `grants` 为空、`pending` 和各设备 `bytes_in_use` 为 0；设备的动态 extent、有效行和共享目录均已清空，BI、后端请求及传输信用均已排空。
- 各节点 `fabric.jsonl` 可追踪逐跳流量。消息和 FLIT 计数均为所有物理链路的发送总和，同一请求经不同链路会多次计数。`carry_flits` 统计[发送时 carriedOut 非零的 FLIT](../src/simbricks/THLink_transport.cc)，不等于跨界事务数。排队与竞争会改变合包和 BI 数量；上表用于功能验收，不能单独用于归因性能差异。

Python 测试 71 项通过，包括 [FM 的分配、回滚、共享、ACK 和资源耗尽测试](../tests/simbricks/test_THLink_fm.py)。另执行了以下 C++ 测试，覆盖布局、打包解包往返、跨 FLIT、滚动速率与非法输入拒绝：

```bash
g++ -std=c++17 -O2 -Wall -Wextra -Werror -I src tests/simbricks/THLink_flit_engine_test.cc -o /tmp/THLink-dcd-flit-engine-test
/tmp/THLink-dcd-flit-engine-test
```

## 建模边界

- 设备译码参照 THLink 4.0 Rev 4.0 Version 1.0 正文第 420 页、表 7-82 附近的 MLD 描述：每 LD 的 HPA → DPA，检查 DC 区域与块访问权，再映射到介质。当前实现模拟这条数据路径和动态容量生命周期的一个子集。固定 LD、静态路由与动态授权分离；申请不新增 LD，也不重新绑定端口。
- 控制面使用自定义 Linux ioctl、管理页与独立 Python 侧带进程。未实现标准 CCI/MCTP 消息、动态发现、System RAM 热插拔、强制撤销、崩溃恢复、部分交还、跨多个 extent 分配或在线整理。
- 数据面使用 SimBricks 同步。FM 未加入保守时间同步域，来自不同主机的请求顺序会受宿主机调度影响。设备每 200 ns 轮询管理通道，主机不早于设备 ACK 时间发布成功。最小延迟与轮询周期是模型参数，不能据此推断真实管理硬件的响应时间。
- 本轮验证范围是每主机单核 Classic、保守独占授权、设备 DCOH 及 [Standard 256 B FLIT 语义模型](THLink-flit-integrated-model.md)。没有验证 Ruby 多核路径，也没有模拟逐位 CRC/FEC 或完整物理层。
