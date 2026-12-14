# 静态 PBR 模拟器的 CPU/缓存基准测试方法

本文记录基准选择、与同类论文的对应关系以及结果解释边界。测试是否运行成功、
结果数值和最终参数，以基准运行器生成的命令、日志和报告为准。

## 当前测量对象

本轮基准入口采用 gem5 SE 模式：静态 C 程序的指令由模拟 CPU 执行，并经过
模拟缓存层次。工作负载的指定虚拟地址映射到配置好的 HPA，分别访问：

- **local**：主机本地内存。
- **near**：同一台 THLink 交换机下的 Type-3 内存。
- **far**：经过交换机间链路到达的 Type-3 内存。

这里的地址放置是实验配置，不是 Linux 的 NUMA 页分配结果。SE 测试不包含完整
客体内核、NUMA 策略、设备驱动、内存热插拔或 OS 调度；不得把它描述为双 Linux
主机上执行 `numactl` 的全系统结果。它也不同于此前直接产生 gem5 Packet 的
timing tester：本轮程序端到端指标包含所选模拟 CPU 和缓存的影响。

当前正式入口只支持已通过完整收尾校验的 `--cpu timing`。O3 尝试在原生 SE
程序退出后出现 Fetch/IEW 无法完成 drain 的问题，失败日志仍保留，但不能把
其中的部分程序/ROI 输出作为成绩。Timing 的有界排空及近端短回归已经通过。

## 同类论文采用的方法

### THLink-DMSim：应用程序的延迟与带宽

使用固定版本 [THLink-DMSim v7](https://arxiv.org/pdf/2411.02282v7)，不要混用
2024 年的 v1 HTML。v7 PDF 标注 2026 年 1 月 11 日；其评估方法见
§IV-B、PDF 第 7–8 页，延迟与带宽结果分别在图 9 和图 10。

作者用 LMbench `lat_mem_rd` 扫描缓存和内存层级；最终工作集为 2048 MB、
stride 为 64B，硬件测试关闭预取。STREAM 测 Copy、Scale、Add、Triad，
数据大小为 1024 MB，并将带宽归一化到本地 DDR。论文只称该值为 data size，
这里不推断它是每数组容量还是三数组总量。

本项目借鉴的是“同一主机模型下，对照本地与 THLink 内存”的方法，而不是将论文
硬件的绝对延迟、带宽或模拟误差作为本模型已经达到的校准目标。

### Xerxes：合成网络负载与应用执行分开验证

使用 [Xerxes，FAST '26 官方论文](https://www.usenix.org/system/files/fast26-an.pdf)。
§4、PDF 第 8–10 页的验证包括空载延迟、不同读写比的峰值带宽，以及不同请求
强度下的负载延迟；图 6–8、表 3 分别呈现相关基准与应用比较。应用验证使用
SPEC CPU2017 的 gcc/mcf：standalone 模式先用 Intel PIN 收集访存 trace，
gem5 集成模式执行应用；硬件测试用 numactl 指定 socket 和内存。

§5.1、PDF 第 10 页起进一步改变 PBR 网络拓扑和规模。因此，本项目应把
“程序经 CPU/cache 执行的端到端结果”和“请求注入强度、跳数、队列等网络扫描”
分别报告，不能将流量源吞吐冒充应用 STREAM 带宽。

### THLinkRAMSim：缓存工作集和 CPU 模型敏感性

使用 [THLinkRAMSim v1](https://arxiv.org/pdf/2603.29483v1)，§IV、PDF 第 4 页、
图 5。该预印本比较 Timing/O3 CPU，并改变相对于 L2 容量的工作集，观察
缓存未命中和本地/THLink 页面位置。其名为“Stream”的测试引文实际指向 Intel 的
memory-bandwidth-benchmarks，不应自动等同于 McCalpin 的官方 STREAM。

本项目借鉴其缓存容量敏感性检查；本版不实现跨设备交织，不复现其交织实验。

## 基准名称与实现边界

### STREAM-derived 四个 kernel

本轮程序使用以下四种典型访问模式：

| Kernel | 计算 | 常用的源级有效流量计数，double 元素 |
| --- | --- | --- |
| Copy | `c[i] = a[i]` | 16B/元素 |
| Scale | `b[i] = scalar * c[i]` | 16B/元素 |
| Add | `c[i] = a[i] + b[i]` | 24B/元素 |
| Triad | `a[i] = b[i] + scalar * c[i]` | 24B/元素 |

这里的有效流量不是 THLink 线路传输量：write allocation、cacheline 回写、协议头和
空槽会使二者不同。报告应同时保留源级有效带宽和模型实际链路/设备计数，不能
用两种口径互相替换。

本程序称为 **STREAM-derived** 或 **STREAM variant**。它有 SE 地址映射、ROI
及可缩短实验规模等研究用途设置，不声称输出未经修改的官方标准 STREAM 分数。
官方基准和结果规则见 [STREAM 官方说明](https://www.cs.virginia.edu/stream/ref.html)。

对于正式的内存带宽比较，数组需要明显超过 LLC。官方规则要求每个数组至少达到
所用 LLC 总量的四倍，且至少一百万元素。例如 LLC 为 2MiB、元素为 double 时，
每个数组宜至少约 8MiB，三个数组约 24MiB。实际报告必须列出数组元素数、每数组
字节数、三个数组总量、迭代次数、编译优化和重复统计方法。

小于该规模的运行可以验证程序、地址路径和计数，也能研究缓存行为，但应标记为
smoke/variant 或 cache-resident 测试，不能把其高带宽当作 THLink 内存峰值。

### lmbench-inspired 指针环

本轮指针追逐应明确区分两种访问序列：

- **stride ring**：按固定 stride 构造环，测量相关 load 的串行访问成本。
- **random ring**：用固定随机种子置换访问顺序，形成覆盖工作集的相关指针环。

每次 load 必须依赖上一次读出的指针，使访问不退化为多个独立 load；还需要保留
结果依赖，防止编译器消除循环。随机种子、节点间距、有效节点数和追逐次数应
写入报告。

[LMbench 官方 `lat_mem_rd` 手册](https://lmbench.sourceforge.net/man/lat_mem_rd.8.html)
描述的是固定反向 stride 指针环，并提醒 stride prefetcher 可能影响结果。因此，
固定 stride 环和随机排列环不能仅以“random latency”这一名称混为一项。
本轮自有程序称为 **lmbench-inspired**，不能冒充原版 `lat_mem_rd` 二进制结果。

## 缓存、预热和 CPU 设置

每组 local/near/far 对照应保持以下条件一致，并记录实际配置：

- CPU 类型、时钟、核心数，以及 CPU 支持的并行未完成请求数。
- L1/L2/LLC 容量、关联度、line size 和预取器设置。
- 工作集、随机种子、stride、循环次数、编译器与优化参数。
- 初始化/首次触页、预热和计时 ROI 的分界。
- Type-3 后端模式、介质、队列、链路与交换处理参数。

可以扫描缓存内、接近 LLC 和充分超过 LLC 的工作集，检查层级行为；只有同时
确认设备侧实际发生访问，才能将相应点解释为远端内存访问。对较小工作集，
程序的计时部分可能大部分命中缓存，即使初始 HPA 位于 THLink 窗口也不例外。

不要默认预取已关闭，也不要默默改变 local/near/far 的预取设置。应使用实际
配置值解释 stride 和 random 的差异。多次运行时还应区分重新初始化、保留缓存
状态以及改变随机序列；它们测量的是不同条件。

## 时间与带宽口径

时序结果以模拟 ROI 的虚拟时间为准：

```text
ROI_seconds = ROI_ticks / ticks_per_second
有效 GB/s   = 源级有效访问字节数 / ROI_seconds / 10^9
ns/load     = ROI_seconds * 10^9 / 计时区间内的相关 load 次数
```

指针环结果包含所选 CPU、缓存、翻译与循环执行成本，应称为该程序和配置下的
相关访问成本，而不是无条件等同于器件引脚到引脚延迟。若程序内部使用计时
syscall，其来源必须先验证；运行器的 gem5 ROI ticks 应保留作为独立依据。

本 checkout 已核对计时调用：x86-64 `clock_gettime` 在
[`syscall_tbl64.cc`](../src/arch/x86/linux/syscall_tbl64.cc) 绑定到
`clock_gettimeFunc`；[`syscall_emul.hh`](../src/sim/syscall_emul.hh) 中该函数
调用 `getElapsedTimeNano`，由 `curTick() / sim_clock::as_int::ns` 取得模拟
纳秒数，再加固定 epoch。两次时间差不会包含该 epoch，也不读取宿主墙钟。
本轮主测的 chase 程序 elapsed 与包围 m5 ROI 固定相差 490ns，STREAM
相差 420ns；这两种边界的额外指令成本分别列在结果中，不被悄悄扣除。

宿主机墙钟用于描述模拟速度和资源开销，不能代入上述公式。KVM/no-sync 可以
做功能性检查，但不能用于声明本模型的模拟 THLink 延迟或带宽。对相互独立的
模拟进程，也不能用各自启动后的宿主墙钟差推断网络延迟。

建议每项保留 CPU/缓存统计、Host 请求数、每 LD 访问数和每物理链路计数。
这样可以区分“程序没有访问预期内存”“CPU/缓存限制吞吐”和“链路或设备饱和”。

## 当前 PBR 模型对结论的限制

当前模型在 SimBricks 环中传输完整的 128B 模拟消息信封，并按每条消息一个
256B Flit 的占用假设计时；没有真实 slot packing、跨 Flit 数据重组、CRC/FEC
或重放。`send_latency` 是配置参数，不能把它误解为已经按完整协议效率自动
计算的线路利用率。

因此，带宽结果对应本版明确的保守打包策略。它适合比较同一模型中的 local、
near、far、请求并发和参数变化；还不能声称复现了真实 THLink 设备的峰值带宽或
达到某篇论文的硅片校准误差。后续加入精确 Flit 或交换微架构后，应重新建立
带宽基线。

本版没有跨设备 HDM 交织、共享 backing、BI 或运行时 FM。原生 DDR 后端内部
的通道/Bank 组织仍然保留。不同 LD 的地址和权限隔离，也不意味着获得独立的
完整物理链路或设备带宽。

## 推荐的实验顺序与记录

1. 先做小规模功能检查：验证计算结果，确认 local/near/far 的请求到达预期路径。
2. 再做单请求器、充分超过 LLC 的延迟与四 kernel 对照；固定所有非目标参数。
3. 改变链路传播、交换处理时延和队列深度，检查可解释的趋势。
4. 在有并发请求器的入口中比较 A 单独、B 单独和 A+B，观察共享 ISL/设备竞争。
5. 将程序端到端结果与请求级网络扫描分开，保留两类报告及其各自的时间口径。

结果目录应记录完整命令、Git revision、二进制/源文件标识、CPU/cache 参数、
VA→HPA 映射、拓扑快照、工作集和迭代参数、模拟 ROI 时间、宿主耗时、程序
校验结果，以及各层流量与缓存统计。只有这些条件对应时，归一化比较才有意义。

## 构建与运行

以下命令从仓库根目录执行；SimBricks 源码默认位于相邻的 `../simbricks`，
也可通过 `SIMBRICKS_ROOT` 指定。构建需要项目已有的 gem5/SCons、C++、lld
及静态 C 编译环境。基准二进制记录完整 gcc 命令与源文件/二进制 SHA256。

```bash
JOBS=2 bash scripts/build_simbricks.sh
python3 tests/THLink_tests/benchmarks/build.py --output output/benchmarks/bin
python3 tests/THLink_tests/benchmarks/test_native.py \
  --binary output/benchmarks/bin/THLink_mem_bench_native
```

执行一组 DDR far 指针环和一组 STREAM-derived：

```bash
python3 scripts/run_simbricks_THLink_bench.py \
  --benchmark chase --placement far --cpu timing --native-media ddr \
  --bytes 262144 --steps 4096 --pattern random --stride 64 \
  --max-ticks 300000000000 --timeout 180 \
  --output output/benchmarks/chase-far-ddr-256k-new

python3 scripts/run_simbricks_THLink_bench.py \
  --benchmark stream --placement far --cpu timing --native-media ddr \
  --bytes 786432 --iterations 3 \
  --max-ticks 300000000000 --timeout 180 \
  --output output/benchmarks/stream-far-ddr-768k-new
```

将 `--placement` 分别改为 `local`/`near`/`far` 即得到放置对照。
`--hosts 2` 启动六个联合仿真进程，两主机访问不同的 LD 池化切片；单主机
实验移除不用的 host，为五个进程。`--native-media simple` 是 30ns
SimpleMemory 参数对照，必须与 DDR 结果分组。输出目录中保留命令、编译
provenance、每进程日志、配置快照、程序校验、ROI 和共同停止/排空证据。

汇总现有结果：

```bash
python3 scripts/summarize_simbricks_THLink_bench.py \
  --input-root output/benchmarks \
  --output-json doc/simbricks-THLink-benchmark-results.json \
  --output-markdown doc/simbricks-THLink-benchmark-results.md
```

只有 `verified` 严格为 JSON `true` 的运行才能贡献性能值；失败或预算耗尽的
尝试单列。程序还有单独的 `validation` 检查。短回归和 pilot 单列 smoke，
不与正式工作集合并。后续运行可以再生成报告；旧 summary 缺少的 provenance
不会由当前仓库状态补造。

## 实测结果

完整数值与源记录见 [实测结果](simbricks-THLink-benchmark-results.md)，可复查的
结构化版本见 [JSON 报告](simbricks-THLink-benchmark-results.json)。本轮扫描
27 组尝试，18 组通过完整校验（16 组正式对照、2 组 pilot/短回归），对应
20 条逐主机程序结果；另有 9 组未通过尝试。

DDR 主对照中，local/near/far 的随机指针环为 111.595/352.756/388.639
ns/access；STREAM-derived Triad 为 327.097/148.233/135.880 MB/s。
far 比 near 的相关访问多 35.883ns，反映本模型中额外路径与设备时序的组合。
这些是 TimingCPU 下端到端程序分数，不是器件物理延迟或链路峰值。

双主机 far SimpleMemory STREAM 的模拟 ROI 交叠 52,062,245ns，两个独立
LD 均完成校验，各主机 kernel 带宽与单主机相近。目前的负载强度尚未显示
明显吞吐下降，不能据此认定共享链路/设备无竞争或达到系统饱和上限。
