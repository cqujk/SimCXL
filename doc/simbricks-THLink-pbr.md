# 静态池化 PBR Fabric：事务、交换与多 LD Type 3

> 当前源码已在下述私有池化基线之上加入协议 v3、六类消息、四张直接映射表和
> 显式 HDM-DB 共享。本文中“本版范围”和既有实测记录描述的是原私有基线，
> 新共享实现与验收请阅读 [四表交换机](simbricks-THLink-four-tables.md)、
> [主机一致性](simbricks-THLink-shared-host.md)、[设备 DCOH](simbricks-THLink-shared-device.md)
> 和 [双 Linux 全链路测试](simbricks-THLink-shared-fullsystem.md)。

这一版在原有 SimBricks 传输层和原生 SimTHLink Type-3 后端上新增模型，
保留原来的 `THLinkHostAdapter`、`THLinkSwitch`、`THLinkMemoryDevice` 及其回归路径。
目标是固定配置下的 THLink 3.x 数据面语义子集，便于后续逐步加入交换微架构、
共享一致性和动态管理；不是完整 PCIe/THLink 寄存器、物理层或一致性合规实现。

## 本版范围

- PBR 使用 12-bit 源/目的 PID，保留主机可见的 HDM 层级解码和远端绑定语义。
- 每个主机有独立 VH/解码上下文；每个物理 Type-3 设备通过 MLD 暴露独占 LD。
- 地址流为 `HPA -> 所属 LD 的 DPA -> 设备共享介质中的 backing 地址`。
- 所有连接、HDM 窗口、LD 分配、PID、DRT、vDSP/vUSP 等效绑定和权限在 t=0 前声明。
- 只有私有 HDM-H 池化，没有共享 backing、BI、跨主机硬件缓存一致性或内存交织。
- 四类消息/流控资源分别处理 Req、RwD、DRS、NDR；HDM-H 读返回数据，写返回 Cmp。
- 每个主机、交换机、Type-3 各占一个 gem5 进程，通过真实 SimBricks 共享内存环和
  保守时间同步联合运行。Python 启动器只负责启动和校验，不是一个定时的 FM 进程。

MLD 配置被视为初始化前已经由系统软件/FM 完成。仿真运行期间没有 FM 进程或
配置消息。不能将它称为规范中严格的 **Static Fabric Initialization** 部署模式：
该无 FM 模式排除了 MLD/G-FAM。这里直接载入的是已完成配置的稳态快照。

## 默认六进程拓扑

```text
hostA ----+                  +---- mem2 (LD0=A, LD1=B)
          |                  |
       switch1 ==== ISL ==== switch2
          |
hostB ----+---- mem1 (LD0=A, LD1=B)
```

实际声明在 [`configs/simbricks/topologies/pbr_pool.json`](../configs/simbricks/topologies/pbr_pool.json)。
节点数、名称、端口、连接、解码器、LD 和路由均来自 JSON，模型没有将六节点拓扑
写死。两个交换机之间的一条 PBR ISL 同时承载 A、B 两个 VH。

默认例子中每个主机有两个连续的 256 MiB HPA 窗口，共 512 MiB：

| HPA 窗口（两个主机中的数值相同） | Host A | Host B |
| --- | --- | --- |
| `[4GiB, 4GiB+256MiB)` | mem1.LD0 | mem1.LD1 |
| `[4GiB+256MiB, 4GiB+512MiB)` | mem2.LD0 | mem2.LD1 |

同数值 HPA 在不同主机中属于不同地址域，并不表示共享。边缘端口根据来源 PID
选择正确 LD，设备按 LD 区分 DPA；例如两个 LD 的 DPA=0 映射到不同 backing。
每个设备容量为 512 MiB，LD0 使用设备前 256 MiB，LD1 使用后 256 MiB。
两个 LD 共享同一个原生 Type-3 控制器和介质后端，不能各自获得一份完整物理带宽。

100 MB、60/40 MB 不是协议常量，本例没有硬编码这些容量。
普通 HDM Base/Size 的粒度为 256 MiB，窗口和 DPA Skip 均据此校验。
若应用需要连续的任意小容量地址空间，应在主机的页表或工作负载前端将其映射到
这些合法 HPA 窗口；本版确定性流量源直接发出 HPA。

## 事务与语义 Flit

`src/simbricks/THLink_pbr_protocol.hh` 定义版本化事务类型和 256B Flit 抽象，
`THLink_pbr_wire.hh` 负责与 SimBricks 信封之间转换。新模型使用独立的 v2 握手，
不能与旧 fabric v1 端点混接。

`THLink_transport_message.hh` 单独保存无 gem5 依赖的进程间 ABI；事务与编解码测试可以
直接使用普通 C++17 编译器。操作码数值、64-bit 模拟 Tag 和诊断 status 属于模拟 ABI，
不等于规范中的逐位字段编码。映射/权限错误会回传模拟诊断并使验证工作负载失败；
完整的 NXM/poison/RAS 行为不在本版范围内。

本版每条事务消息单独占一个 **未填满的 256B 语义 Flit**：
保留物理开销、credit 空间、消息头和 64B 数据预算，并按 256B 计算串行化时间。
SimBricks 中传输的是压缩后的 128B 模拟信封，空槽及 CRC/FEC 不逐位拷贝。
当前没有将多条消息合并到一个 Flit，也没有完整的 THLink slot packing、CRC/FEC、
重放/重训练或电气训练。因而吞吐结果对应这一明确的保守打包策略，不能直接当作
标准所有打包优化开启时的峰值带宽。未来可替换 Flit 打包/仲裁实现，保留事务接口。

默认序列化为 2ns/Flit，传播为 10ns，交换路由处理为 10ns；这些是实验参数，
不是规范对交换机延迟的承诺。`transport` 在当前实现中对所有链路使用共同参数，
以满足保守同步和握手约束。单位一律为 picosecond 或 byte。

“无内存交织”指 THLink HDM 不跨设备交织（IW 编码为 0，即 1-way）。原生 DDR 后端
自己的通道/Bank 组织仍予保留。现有原生 Type-3/PCI 后端要求设备总容量为二次幂，
这是后端限制，并非通用 THLink 容量限制；配置器会检查这个条件。

## 静态配置和校验

[`THLink_pbr_config.py`](../configs/simbricks/THLink_pbr_config.py) 是不依赖 gem5 的标准库模块：

```python
source = load_topology("configs/simbricks/topologies/pbr_pool.json")
snapshot = compile_topology(source, "/tmp/experiment-channels", queue_depth=2)
```

- `nodes[].kind` 是 `host`、`switch` 或 `device`。
- host 声明 PID、参考数据 pattern ID 和 HPA windows。
- switch 声明物理端口、按主机 PID 分组的 HDM decoder、远端 binding、
  `source PID -> LD-ID` 映射以及逐入口的 `DPID -> egress` 路由。
- device 声明设备容量和 per-LD decoder，包括 HPA、size、DPA Skip、backing base。
- `links` 逐条声明两个 `node.port` 端点以及唯一 listener。

编译器在启动任何模型前检查未知参数、PID 空间、端口连接、listener 依赖、
256MiB 对齐、地址溢出、解码重叠、设备容量和 LD backing 隔离。
还会沿每个主机窗口验证完整请求/返回路径、远端绑定、LD 归属和路由循环，
并分别检查请求/响应跨交换机的通道依赖图，拒绝静态路由产生的循环依赖。

listener 方向需要形成无环的启动依赖；这是当前 SimBricks Unix socket 建连要求，
不代表物理 PBR 拓扑必须是树。可以在含环物理拓扑中选择无环的 listener 方向，
再独立配置无死锁的数据路由。

```bash
# 只校验并输出快照，不需要 gem5 二进制。
python3 scripts/run_simbricks_THLink_pbr.py \
  --validate-only --output output/validation/THLink-pbr-config

# 模块也能独立编译 JSON。
python3 configs/simbricks/THLink_pbr_config.py \
  configs/simbricks/topologies/pbr_pool.json \
  --output /tmp/pbr-snapshot.json

python3 -m unittest discover -s tests/simbricks -p 'test_THLink_pbr_config.py' -v

# 无需链接 gem5 的事务/信封/Flit 单元测试。
mkdir -p output/validation/THLink-pbr
g++ -std=c++17 -Wall -Wextra -Werror -Isrc \
  tests/simbricks/THLink_pbr_protocol_test.cc \
  -o output/validation/THLink-pbr/protocol-test
output/validation/THLink-pbr/protocol-test
```

## 构建与六进程验证

从仓库根目录执行：

```bash
JOBS=1 bash scripts/build_simbricks.sh

# 使用原生 THLinkMemCtrl；只将介质换为确定延迟 SimpleMemory，便于调试。
python3 scripts/run_simbricks_THLink_pbr.py \
  --output output/validation/THLink-pbr-simple \
  --native-media simple --queue-depth 2

# 仍然使用原生 Type-3 控制器，并启用其 DDR5 / THLinkMemBar 路径。
python3 scripts/run_simbricks_THLink_pbr.py \
  --output output/validation/THLink-pbr-ddr \
  --native-media ddr --queue-depth 1

# 模拟器启动延迟和墙钟暂停不应改变虚拟时间和数据结果。
python3 scripts/run_simbricks_THLink_pbr.py \
  --output output/validation/THLink-pbr-delayed \
  --native-media simple --queue-depth 2 \
  --late-start-ms 200 --pause-wall-ms 200

# 小于一条 cacheline 的访问；也支持 1/2/4/16/32/64 字节。
python3 scripts/run_simbricks_THLink_pbr.py \
  --output output/validation/THLink-pbr-partial \
  --native-media simple --queue-depth 1 --access-size 8

# 地址转换、DPA Skip、原生 DDR/FPGA、确定性和运行时错误回程矩阵。
python3 tests/simbricks/THLink_pbr_runner.py \
  --output output/validation/THLink-pbr-matrix
```

测试 host 是独立 gem5 进程中的确定性 timing 流量源，不包含 Linux/CPU。
host adapter 提供标准 gem5 ResponsePort，可继续接入真实 CPU/cache/host 配置；
这组验证不声称已经验证完整双 Linux 主机的 PCIe 枚举或 OS 驱动。

原有 `configs/simbricks/THLink_fs_host.py` 还提供可选的真实 Linux Host 接线入口：
`--fabric-protocol pbr --host-pid 0x10 --THLink-size 512MiB --queue-depth 2
--ring-entries 128 --send-latency 2ns`（另需原有 socket、stop-file、内核和磁盘参数）。
它保留现有固定 PCI aperture 前端，使用新 PBR host adapter；旧入口默认仍为 legacy。
当前六进程启动器使用上面的 timing 流量源，没有替代成双 Linux 启动器，也没有声称
验证了完整的 MLD/PCIe 枚举。同步功能路径与 KVM 非同步功能路径不可混作时序结果。

每个 host 先读零值，再并发写入不同的参考数据并校验读回。
地址交替分布在 HPA 空间首尾；对两个连续窗口还轮换访问内部接缝两侧，
因此默认同时覆盖本地 mem1、远端 mem2 以及设备切换边界。
hostA/B 使用相同数值 HPA 和相同初始 Tag，检查不同 LD 的隔离；测试也故意
触发请求 retry 和主机返回端背压。两个设备复用原生 `configure_native_type3()`，
不会用另外实现的字节数组替代原有控制器/介质路径。

`--access-size` 是 gem5 主机访问的字节数。部分写采用 MemWrPtl/byte-enable 语义，
部分读是在模拟信封中提取主机所需字节的抽象；链路仍按一个 256B 语义 Flit 计费，
不是声称存在对应长度的逐位精确 THLink 小读包。`summary.json` 记录实际校验的访问大小。

验证器核对：

- 所有模型进程都存在、数据校验成功且在相同虚拟 Tick 停止；
- 请求/响应计数与配置路径吻合，ISL 和各设备链路双向得到真实流量；
- 每条链路数据/credit 收发平衡，四个通道池全部回满且无残留事务；
- 原生 THLinkMemCtrl 的收发统计与访问数一致，介质读写统计匹配；
- 设备停止后先 quiesce transport，再调用原生 `m5.drain()`，留存 drain 证据。

结果在指定输出目录的 `snapshot.json`、`commands.json`、`summary.json` 及各节点的
`process.log`、`fabric.jsonl`、`result.json`、gem5 stats 中。出错会终止所有子进程，
写入 `failure.json` 并显示日志尾部。`summary.json` 的 `verified` 只有全部检查成功
才会写为 true。

默认校验流量覆盖每个主机窗口跨度的首尾；恰有两个连续窗口时也覆盖内部接缝两侧。
编译器支持更大的静态网络，但扩展
到更多内存目标后需要提供覆盖相应窗口的工作负载；启动器会拒绝把未覆盖的主机 HDM 窗口或节点
宣称为已验证。

## 实测验收记录

本分支的实际检查摘要见 [`simbricks-THLink-pbr-validation.json`](simbricks-THLink-pbr-validation.json)：

- 普通 C++17 事务/信封/Flit 测试：65 项检查通过。
- 静态配置验证：36 个测试通过。
- 六进程矩阵：10 项通过，包含 ASIC/FPGA、原生 DDR、depth=1、后端重试、
  DPA Skip、墙钟扰动以及交换机/设备错误回程。
- 插入纯 Transit 交换机的七进程用例通过：32 个请求和 32 个响应逐字段验证，
  Transit 无 Decoder/Binding，单次处理为配置的 10ns 路由加 2ns 序列化。
- 8B 部分访问的独立六进程用例通过。
- 旧 v1 fabric 的两个深度基准和三个负例回归通过。

完整矩阵脚本现也包含 `transit` 用例；可使用 `--cases transit` 单独重现，
这会产生七个模型进程。新增中间交换机不引入 FM。

## CPU/缓存基准入口

`scripts/run_simbricks_THLink_bench.py` 提供真实 gem5 SE CPU/cache 执行的
STREAM-derived 四 kernel 和 lmbench-inspired 指针环，支持 local/near/far
地址放置、原生 SimpleMemory/DDR 后端及双主机独立 LD 并发。
单主机配置有五个模型进程，双主机有六个；连接和路由仍在启动前静态编译。
当前通过验证的 CPU 为 TimingSimpleCPU，O3 因 SE 退出后原生排空未完成而禁用。

方法、论文对照、复现命令与边界见
[`simbricks-THLink-benchmarks.md`](simbricks-THLink-benchmarks.md)，
实测汇总见 [`simbricks-THLink-benchmark-results.md`](simbricks-THLink-benchmark-results.md)。

## 后续扩展边界

1. **交换微架构**：在逻辑路由/边缘转换之后替换输出调度和 Flit 传输，加入
   crossbar、VC/VOQ、输入输出带宽约束和更精确打包，保持拓扑与事务接口稳定。
2. **共享与 BI**：新增显式共享区属性、设备目录/状态、BISnp/BIRsp、冲突与 ordering。
   不能直接解除 LD backing 互斥检查就声称共享一致性已实现。
3. **动态 FM**：增加一个管理模型进程、管理消息通道和带版本的配置更新/排空机制。
   当前 `ConfigCompiler -> snapshot` 的边界可复用为初始状态与更新校验入口；
   动态变化不应绕过在途事务、权限和路由前进检查。

对照依据为用户提供的 THLink 4.0 文档中沿用的 THLink 3.x 数据面机制：
§2.3/2.4（Type 3/MLD）、§3.3/3.6（THLink.mem/HDM-H）、§7.7.5/7.7.6（PBR）、
§7.7.12.1（初始化限制）和 §8.2.4.20（HDM 解码）。本版不引入 4.0 的 Bundled Ports。
