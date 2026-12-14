# PBR 交换机：可配置的输入排队与交叉开关

在拓扑 JSON 的任意 `kind: switch` 节点上添加以下字段；不添加时保持原来的独立出口仲裁路径，允许一张拓扑内混用。参数默认值为 1000 ps、16 B、4 项，启用时 `mode` 必填。

```json
"crossbar": {"mode": "voq", "cycle_ps": 1000, "beat_bytes": 16, "depth": 2}
```

## 模型和边界

1. 沿用链路 FLIT 解包、路由和地址翻译。以 `ceil((到达时刻 + route_latency) / cycle)` 为最早可仲裁的内部时钟沿。`fifo` 按入口、原 RX 信用类排队；`voq` 再按目标出口分队，减少同类队首阻塞。分队不增加入口总信用。
2. 每拍先完成到期传输，再从旋转起点扫描一次队首，贪心匹配空闲输入、输出。下轮从本轮**首个**获准队列的下一项开始；无匹配则不旋转。不是最大权匹配，也不承诺有界等待。每个入口及出口一次只服务一条消息，互不冲突的传输并行。
3. 授权时按出口和 TX 信用类预留一个完整消息槽，`depth` 是每出口每类的槽数。内部占用 `ceil((16 + 有数据时的64 + 部分写时的8) / beat_bytes)` 拍。到最后一拍才释放原 RX 信用并交给出口仲裁；本地错误响应的 TX 类可能不同。出口取得下游信用后释放槽，下一沿才可重新分配。packed 模式仍由链路打包器和串行器计时，交叉开关不重复收取链路耗时。
4. 这是非抢占、整消息存储转发的**资源占用模型**。内部描述符和位宽是研究假设，不是实机标定；不模拟逐字节内容流动、cut-through 或某个厂商的 RTL。FM / DCD、主机、设备和链路协议没有在此更改。

`fabric.jsonl` 中 `xbar_start` / `xbar_finish` 的 `link` 表示出口，`aux` 表示入口。`result.json` 的 `model.crossbar` 给出授权、拍数、完成、等待总周期、峰值并行数及单出口单类峰值占用。`events` 是模拟器回调次数，三类冲突计数是检查队首时的失败次数，**不是**等待时长。`queued` 和端口 `peak_queued` 只描述出口侧；全路径排空看 `idle`。实际链路 FLIT 数看 transport，不用内部拍数或逐消息的 `ports.wire_bytes` 代替。

## 复现

在仓库根目录执行，实验目录必须尚不存在：

```bash
JOBS=3 bash scripts/build_simbricks.sh
c++ -std=c++17 -O2 -Wall -Wextra -Werror -Isrc tests/simbricks/cxl_crossbar_test.cc -o /tmp/cxl-xbar-test
/tmp/cxl-xbar-test
python3 -m unittest discover -s tests/simbricks -p 'test_cxl*.py'
python3 scripts/run_cxl_crossbar_experiments.py --output output/xbar
python3 tests/simbricks/cxl_pbr_runner.py --quick --output output/pbr-off
python3 tests/simbricks/cxl_pbr_runner.py --quick --output output/pbr-voq \
  --topology output/xbar/voq-g0-o0-alternating-immediate.json
```

`verified.json` 来自双主机、双交换机、双 Type-3 六进程实验，每主机每读写阶段 24 笔 64 B，固定发起且核对实际接受时间。除原有数据、信用和链路守恒检查外，还从轨迹重建两台交换机的端口互斥、时钟对齐、传输时长、出口占用、TX 释放与排空。以下是一次本地实测，时长为模拟时间，不是墙钟时间：

| 负载 | FIFO 写/读 ns | VOQ 写/读 ns | 全路径 hop-FLIT（FIFO / VOQ） |
|---|---:|---:|---:|
| alternating immediate | 361 / 355 | 356 / 359 | 278 / 276 |
| grouped wait8 | 485 / 396 | 402 / 386 | 234 / 218 |
| alternating legacy（750 ps、12 B、深度 1） | 455.5 / 455.25 | 455.5 / 455.25 | 488 / 488 |

前两组使用示例参数，第三组间隔 4 ns、主机错开 48 ns，实际触发了出口槽阻塞。VOQ 会改变排队和后续打包机会，不保证对所有流量都更快。以上不代表真实芯片性能。
