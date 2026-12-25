# 分组共享：在 DCOH 中增加一层组权限

本实验检验一个具体问题：A、B、C、D 轮流写同一缓存行时，把相邻写者放在同一组，能否少访问全局目录？服务器上的四主机 gem5 仿真显示，轮转行的根目录访问由 71 次降为 35 次，但默认参数下整段程序的共享访问阶段反而慢了约 1%。减少全局仲裁次数和减少链路事务是两个不同目标。

## 设计与约束

```text
               共享设备中一条后端 64 B 缓存行
              根目录：哪些组为 S，哪一组有 X
                  /                      \
        G0：holders, writer       G1：holders, writer
             /      \                  /      \
           A/LD0    B/LD1            C/LD2     D/LD3
         Host Adapter 的 HPB → 主机内 Classic Cache 和 MSHR
```

这是逻辑权限层次，图中的分叉不是新建的物理链路。`GroupDirectoryLine` 在设备 DCOH 内维护每个非空组的成员及唯一可写者；`exclusiveGroup` 表示哪个组可在组内分配 X。根目录可以允许多个组只读，或只允许一个组持有 X。组拿到 X 时，组内可以有一名写者，也可以只有多名读者。每个主机的权限不得超过组权限。这里的 X 是可写上界，不区分 MESI 的 E/M；脏数据由缓存和写回路径处理。目录记录可能的持有者，不保证该成员一定还有缓存副本。

`share_group` 决定哪些 LD 允许映射同一份后端存储；新增的 `coherence_groups` 决定谁共同使用一个权限上界。两者相互独立。例如在 `mem2` 中指定 `"coherence_groups": [[0,1],[2,3]]`，四个 LD 必须都已配置为 coherent，不能重叠或遗漏。本例一个 LD 对应一台主机。省略该字段为平坦对照，每个 LD 独立，所有请求都查根。分组为静态配置，不限制其他组访问同一行。

| 请求 | 目录动作 |
|---|---|
| 组已有 S 或 X，成员读 | 组内处理。如有写者，先 BI 收回最新数据，再给读者 S；原组 X 上界可保留。 |
| 组已有 X，成员写 | 只撤销同组其他持有者，收齐响应后给该成员 X。 |
| 组没有权限，成员读 | 查根；若另一组有 X，保守地失效该组所有可能持有者，再授 S。其他 S 组可共存。 |
| 组没有 X，成员写 | 查根，撤销其他组和本组其他持有者。每个受影响的远端组收齐其成员 BIRsp 后，才计一次组确认。 |

按后端行而非 HPA 串行化，冲突的普通请求进入该行 FIFO，轮到时重新检查权限。撤权同时跟踪每个 BI Tag 和每个远端组剩余响应数，两者清空后才能授权。BI 引起的脏写回独立推进，避免排在等待该写回的请求之后。主机继续使用原 HPB、BIConflict 和缓存 snoop 路径。组确认是设备内事件，不是新增的 CXL 报文；每个成员仍实际收发 BI。平坦对照中每个目标 LD 计作一个单成员目标组。

## 一次可追踪的交接

以下来自 `pairs-0/mem2/fabric.jsonl`，只取设备事件中 `aux=0` 的轮转行。时间是仿真时刻，单位 ns，授权指设备记账，不等于 CPU 已写完。

| 时刻 | 事件 |
|---:|---|
| 89068 | A 请求 X，查根，向 B、C、D 分别发 BI。B 属于本组，C、D 属于另一组。 |
| 89207 | C、D 对应的一次组确认完成，其他条件也满足，设备授 A 写权。 |
| 90406 → 90729 | B 读，命中 G0 上界，BI 撤销 A 后授 B 读权。 |
| 91086 | B 写，复用 G0 的 X，不再查根。 |
| 92285 → 92608 | C 读，跨组查根，BI 撤销 B，收齐 G0 确认后授 C 读权。 |
| 92965 | C 写，G1 只有 S，仍需向根申请 X。 |

## 对照实验

代码版本 `e28fb72b53`，SimBricks `81ac152c278d2afbcda65d79295df1466cb041bc`，GCC 11.4。四台模拟主机各运行一个 X86 TimingSimpleCPU，带 Classic L1/L2，经过两台 Cell VOQ 交换机，使用 `shared-first`、深度 8、简单内存后端；B 的共享 HPA 与其他主机不同。先在一行并发修改四个独立字，再在另一行按 A→B→C→D 轮转 8 轮。每次写前检查整组字，末尾四台主机都检查最终结果。共享区不用 CLFLUSH，私有区单独检查隔离。

从最早的 workbegin 到最晚的 workend 计时，含屏障、并发写、轮转和校验，排除程序启动及协调停止等待。以下为每配置一次仿真，非真实硬件测量。`root_lookup_ps` 只给每次根访问附加固定控制延迟，0 是默认值；50 ns 是敏感性假设，既不是实测 RTT，也不模拟根端口排队。

| 布局 | 根附加延迟 | 轮转行查根 | 全部查根 / 请求 | 组内 BI / 跨组 BI | 设备发 + 收 FLIT | ROI (µs) |
|---|---:|---:|---:|---:|---:|---:|
| 平坦 | 0 | 71 | 193 / 193 | 0 / 117 | 381 + 423 | 65.500 |
| AB/CD | 0 | 35 | 101 / 193 | 59 / 64 | 388 + 435 | 66.151 |
| AC/BD | 0 | 67 | 168 / 194 | 6 / 112 | 385 + 429 | 66.179 |
| ABCD | 0 | 2 | 21 / 193 | 117 / 0 | 381 + 423 | 65.500 |
| 平坦 | 50 ns | 71 | 195 / 195 | 0 / 118 | 384 + 390 | 68.940 |
| AB/CD | 50 ns | 35 | 101 / 194 | 59 / 64 | 388 + 415 | 67.800 |
| AC/BD | 50 ns | 67 | 168 / 194 | 6 / 112 | 384 + 392 | 69.008 |
| ABCD | 50 ns | 2 | 21 / 193 | 117 / 0 | 381 + 423 | 65.948 |

八组均验证 32 次按序写授权、完整数据、BI 收支、组确认、信用回收和排空。全负载还包括同步标志和并发写行。默认 AB/CD 的 64 次跨组 BI 汇合为 60 次逻辑组确认；加上 59 次组内 BI，总共 123 次。相对平坦多出的 6 次中，1 次在轮转行、5 次在同步标志行。跨组读遇到保留 X 的组时，即使组内只剩读者，当前保守策略也会失效它们。额外失效和时序变化都可能影响 ROI，尚未独立量化各自贡献。

同为每组两台，AB/CD 的写者交接有约一半发生在组内，AC/BD 则每次跨组。附加 50 ns 时，AB/CD 相对平坦缩短 1.65%，AC/BD 没有改善。单组是取消组间竞争的边界对照，模型尚未对大组的目录容量、扇入和组内延迟收费，不能用它选出最优组规模。下一步可在交换机引入独立组代理，分别测量根链路与成员链路的实际流量，并对照保留干净读者的降级策略。现有结果不能证明任意负载下的性能收益或无死锁性。

## 复现

在仓库根目录运行，假设相邻目录 `../simbricks` 已准备好上述版本，系统支持静态编译 X86 程序。输出目录必须不存在。`--jobs` 为同时运行的实验数，每个实验启动八个模拟进程。

```bash
env JOBS=16 bash scripts/build_simbricks.sh --linker=gold
g++ -std=c++17 -Wall -Wextra -Werror -Isrc tests/simbricks/cxl_group_directory_test.cc -o /tmp/group-directory-test
/tmp/group-directory-test
python3 -m unittest discover -s tests/simbricks -p 'test_cxl*config.py'
python3 scripts/run_cxl_group_experiments.py --rounds 8 --jobs 3 --output output/groups-new
python3 tests/simbricks/cxl_shared_timing_runner.py --policy shared-first --queue-depth 4 --cell-voq --different-hpa --require-bi-conflicts --rounds 8 --output output/groups-two-host-new
```

[汇总 CSV](cxl-group-results.csv) 中 `ring_*` 只统计轮转行，`tx_flits` 和 `rx_flits` 是共享设备端口计数。每个子目录有 `summary.json`、`snapshot.json` 和各节点 `fabric.jsonl`。两主机回归另观察到 59 次 BI、22 次 BIConflict，最终没有在途 BI。

源码：[目录规则](../src/simbricks/cxl_group_directory.hh) · [设备状态机](../src/simbricks/cxl_pbr_device.cc) · [四主机拓扑](../tests/simbricks/cxl_group_topology.py) · [工作负载](../tests/cxl_tests/cxl_group_se.c) · [实验脚本](../scripts/run_cxl_group_experiments.py)。
