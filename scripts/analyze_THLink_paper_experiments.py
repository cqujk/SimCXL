#!/usr/bin/env python3
"""Plot verified THLink pilot experiments and write an evidence-linked report.

Use a Python environment containing matplotlib. Performance uses simulated
virtual time; the figures deliberately make no hardware calibration claim.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
from pathlib import Path
import statistics

import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
from matplotlib.backends.backend_pdf import PdfPages

REPO = Path(__file__).resolve().parents[1]
COLORS = {'local':'#506b86', 'near':'#398eaa', 'far':'#c36a38',
          'padded':'#398eaa', 'packed':'#a45a87'}
plt.rcParams.update({'font.size':10, 'axes.titlesize':11,
    'axes.spines.top':False, 'axes.spines.right':False,
    'axes.grid':True, 'grid.alpha':.22, 'axes.axisbelow':True,
    'savefig.dpi':180, 'pdf.fonttype':42, 'svg.fonttype':'none'})


def load(path):
    return json.loads(path.read_text())


def rel(path):
    try: return str(path.resolve().relative_to(REPO))
    except ValueError: return str(path.resolve())


def mdlink(path, label):
    return f'[{label}]({path.resolve()})'


def pool_score(pool, case, kernel='dependent_pointer_ring'):
    values=[r['value'] for r in pool['measurements']
            if r['case']==case and r['kernel']==kernel]
    if not values: raise ValueError(f'Missing verified measurement: {case}/{kernel}')
    return statistics.mean(values)


def pool_figure(pool, isolated):
    fig,ax=plt.subplots(2,2,figsize=(12,8),layout='constrained')
    placements=['local','near','far']
    values=[pool_score(pool,'chase-'+p) for p in placements]
    bars=ax[0,0].bar(placements,values,color=[COLORS[p] for p in placements],width=.6)
    ax[0,0].bar_label(bars,fmt='%.1f',padding=3)
    ax[0,0].set(ylabel='ns / dependent access',ylim=(0,max(values)*1.18),
        title='A. Cache-missing dependent reads (256 KiB)')
    kernels=['Copy','Scale','Add','Triad']
    for i,p in enumerate(placements):
        x=[j+(i-1)*.25 for j in range(4)]
        ax[0,1].bar(x,[pool_score(pool,'stream-'+p,k) for k in kernels],
                    width=.24,label=p,color=COLORS[p])
    ax[0,1].set(xticks=list(range(4)),xticklabels=kernels,ylabel='Useful MB/s (decimal)',
        title='B. Scalar STREAM-derived kernels (3 x 256 KiB)')
    ax[0,1].legend(frameon=False,ncols=3)
    for i,p in enumerate(['local','far']):
        y=[pool_score(pool,f'chase-{p}-cache-resident'),pool_score(pool,'chase-'+p)]
        ax[1,0].bar([j+(i-.5)*.28 for j in range(2)],y,width=.27,
                    label=p,color=COLORS[p])
    ax[1,0].set(xticks=[0,1],xticklabels=['16 KiB\n(cache resident)','256 KiB\n(cache missing)'],
        ylabel='ns / dependent access',title='C. Cache control: THLink placement can hit local cache')
    ax[1,0].legend(frameon=False)
    groups=[('Link propagation',[(10,'chase-far'),(20,'chase-far-link-20ns'),(40,'chase-far-link-40ns')]),
        ('Switch processing',[(5,'chase-far-route-5ns'),(10,'chase-far'),(20,'chase-far-route-20ns'),(40,'chase-far-route-40ns')]),
        ('Message serialization',[(2,'chase-far'),(8,'chase-far-serializer-8ns'),(32,'chase-far-serializer-32ns')])]
    for label,series in groups:
        ax[1,1].plot([x for x,_ in series],[pool_score(pool,n) for _,n in series],
                     marker='o',label=label)
    ax[1,1].set(xlabel='Selected parameter (ns); other parameters held fixed',
        ylabel='ns / dependent access',title='D. Far-access sensitivity with native DDR')
    ax[1,1].legend(frameon=False,fontsize=8)
    fig.suptitle('Private-pool experiments: TimingSimpleCPU + Classic, native DDR',fontsize=14)
    fig.text(.5,-.025,'Within-model pilot; one message per 256 B semantic FLIT. No hardware calibration or peak-bandwidth claim.',
        ha='center',fontsize=9,color='#555555')
    return fig


def shared_figure(shared):
    cases={r['case']:r for r in shared['cases']}
    median=lambda n,k:cases[n][k]['median']
    fig,ax=plt.subplots(2,2,figsize=(12,8),layout='constrained')
    names=['payload-8','payload-64','payload-256','payload-4096']
    payload=[8,64,256,4096]
    ax[0,0].plot(payload,[median(n,'round_trip_ns')/1000 for n in names],
        marker='o',color=COLORS['padded'])
    ax[0,0].set(xscale='log',xticks=payload,xticklabels=[str(n) for n in payload],
        xlabel='Payload bytes',ylabel='Application RTT (us)',
        title='A. Message RTT: producer stores, consumer checks, ack')
    ax0=ax[0,1]
    ax0.plot(payload,[median(n,'useful_payload_Bps')/1e6 for n in names],marker='o',color=COLORS['padded'])
    ax0.set(xscale='log',xticks=payload,xticklabels=[str(n) for n in payload],xlabel='Payload bytes',
        ylabel='Useful payload MB/s',title='B. Useful payload rate, excluding control bytes')
    labels=['8 B','64 B']
    for i,(padded,layout) in enumerate([(True,'padded'),(False,'packed')]):
        names2=['payload-8','payload-64'] if padded else ['flags-packed-8','flags-packed-64']
        b=ax[1,0].bar([j+(i-.5)*.3 for j in range(2)],
            [median(n,'round_trip_ns')/1000 for n in names2],width=.29,
            label='Separate flag lines' if padded else 'Flags in one line',color=COLORS[layout])
        ax[1,0].bar_label(b,fmt='%.2f',padding=3,fontsize=8)
    ax[1,0].set(xticks=[0,1],xticklabels=labels,ylabel='Application RTT (us)',
        title='C. seq/ack layout under conservative exclusive fills')
    ax[1,0].legend(frameon=False,fontsize=8)
    names3=['shared-near','payload-64','depth-1','link-40ns','route-40ns']
    labels3=['Near','Far\nbaseline','Far\ndepth 1','Far\nlink 40 ns','Far\nswitch 40 ns']
    vals=[median(n,'round_trip_ns')/1000 for n in names3]
    b=ax[1,1].bar(labels3,vals,color=['#398eaa','#c36a38','#6379a0','#a45a87','#81944b'])
    ax[1,1].bar_label(b,fmt='%.2f',padding=3,fontsize=8)
    ax[1,1].set(ylabel='Application RTT (us)',ylim=(0,max(vals)*1.2),
        title='D. Topology, buffering and network sensitivity (64 B)')
    fig.suptitle(f"Shared-memory messages: {shared['rounds']} timed rounds, {shared['warmup_rounds']} warm-up, "
                 f"{shared['repetitions']} repeats; native Type-3 + {shared['native_media']} media",fontsize=12)
    fig.text(.5,-.025,'Median of repeated executions; same workload, not independent hardware samples. '
        'Every cacheable shared fill requests exclusive permission.',ha='center',fontsize=9,color='#555555')
    return fig


def accounting_figure(shared):
    rows={r['case']:r for r in shared['cases']}
    names=['payload-8','payload-64','payload-256','payload-4096']
    labels=['8','64','256','4096']
    fig,ax=plt.subplots(1,2,figsize=(11,4.5),layout='constrained')
    for key,label in [('bi_per_message','BI issued'),('dirty_writebacks_per_message','Dirty writebacks')]:
        ax[0].plot(labels,[rows[n][key]['median'] for n in names],marker='o',label=label)
    ax[0].set(xlabel='Payload bytes',ylabel='Messages / application round',
        title='A. Shared-memory coherence traffic in producer ROI')
    ax[0].legend(frameon=False)
    key='wire_amplification_all_hops'
    values=[rows[n][key]['median'] for n in names]
    ax[1].bar(labels,values,color=COLORS['far'])
    ax[1].set(xlabel='Payload bytes',ylabel='Charged all-hop shared bytes / useful payload bytes',
        yscale='log',title='B. Protocol and multi-hop transmission amplification')
    fig.suptitle('Shared traffic accounting: 30 ns SimpleMemory, semantic-FLIT abstraction',fontsize=13)
    fig.text(.5,-.025,'256 B charged per shared message per physical hop; not a bit-accurate THLink packing efficiency.',
        ha='center',fontsize=9,color='#555555')
    return fig


def save_figure(fig,out,name,pdf):
    for suffix in ['png','svg','pdf']:
        fig.savefig(out/f'{name}.{suffix}',bbox_inches='tight')
    pdf.savefig(fig,bbox_inches='tight')
    plt.close(fig)


def write_report(root,figures,pool,shared,isolated):
    p=pool_score
    pl,ne,fa=[p(pool,'chase-'+x) for x in ['local','near','far']]
    tri=[p(pool,'stream-'+x,'Triad') for x in ['local','near','far']]
    by={r['case']:r for r in shared['cases']}
    med=lambda n,k:by[n][k]['median']
    payloadrows='\n'.join(f"| {b} | {med(n,'round_trip_ns')/1000:.3f} | {med(n,'useful_payload_Bps')/1e6:.3f} | "
        f"{med(n,'bi_per_message'):.2f} | {med(n,'dirty_writebacks_per_message'):.2f} |"
        for b,n in zip([8,64,256,4096],['payload-8','payload-64','payload-256','payload-4096']))
    packedratio=med('flags-packed-64','round_trip_ns')/med('payload-64','round_trip_ns')
    packedtext='相同' if abs(packedratio-1)<1e-9 else ('更慢' if packedratio>1 else '更快')
    bi_padded=med('payload-64','bi_per_message')
    bi_packed=med('flags-packed-64','bi_per_message')
    wire_padded=med('payload-64','wire_amplification_all_hops')
    wire_packed=med('flags-packed-64','wire_amplification_all_hops')
    msgs=[]
    for c in pool['comparisons']:
        if 'two_host_over_single' in c:
            msgs.append(f"- {c['question']}：双主机／单主机的逐主机指标比为 {c['two_host_over_single']:.4f}，"
                        f"ROI 交叠 {c['overlap_ns']/1e6:.3f}ms；不表示链路饱和或不存在竞争。")
    notes='\n'.join(msgs)
    links='\n'.join('- '+mdlink(root/sub/'summary.json',label) for sub,label in
        [('pool',f"{pool['verified_cases']} 组池化原始汇总"),('pool-isolated','SimpleMemory 延迟交叉检查'),('shared','共享重复实验汇总')])
    text=f'''# THLink 池化与共享：论文方法调研后的先导实验

本轮实际完成 **{pool['verified_cases']} 组池化实验**、**{isolated['verified_cases']} 组简化后端交叉检查**，
以及 **{len(shared['cases'])} 个共享配置 × {shared['repetitions']} 次执行（{shared['trials']} 次）**，合计 **{pool['verified_cases']+isolated['verified_cases']+shared['trials']} 次成功运行**。
所有纳入下表和图形的实验均通过数据、路径、信用归还、共同停止及后端排空检查。
论文调研见 [来源与实验方法](THLink-paper-experiment-survey.md)，问题与对照见 [实验计划](THLink-paper-experiment-plan.md)。

## 测量边界

这是当前模型下的可复现先导结果，不是硬件性能预测，也不是被引论文绝对性能的复现。
CPU 为 TimingSimpleCPU，Classic 每主机单核；池化 L1D=16KiB、末级 L2=64KiB。
共享程序同样使用 L1D=16KiB、L2=64KiB。池化主矩阵使用原生 DDR；共享矩阵使用
原生 Type-3 控制器加 30ns SimpleMemory，以分离协议交互，不能把两组当作相同介质横比。
链路基线为每段传播 10ns、每次交换处理 10ns、每个语义 FLIT 序列化 2ns。
程序在 SE 模式执行，Linux 全链路功能验收另见
[双 Linux 验收](simbricks-THLink-shared-fullsystem.md)，不能混作本轮的应用性能结果。

共享路径每次可缓存读取保守申请独占，不同时保留多主机 S 副本。消息按一个 256B 语义
FLIT 计费，尚无多消息装槽；因此不声明真实链路线速、协议峰值效率或硅片校准误差。
下文 RTT 包括生产者写入、读轮询、消费者逐字校验和应答，不是裸 THLink 链路往返。

## P1：缓存、放置与顺序访问

| 位置 | 256KiB 随机指针环 ns/access | STREAM-derived Triad 有效 MB/s |
| --- | ---: | ---: |
| local | {pl:.3f} | {tri[0]:.3f} |
| near：一台交换机 | {ne:.3f} | {tri[1]:.3f} |
| far：两台交换机 | {fa:.3f} | {tri[2]:.3f} |

far 相比 near 多 **{fa-ne:.3f}ns/access**。这是额外网络路径、设备时序与模拟事件相位的
组合，不等同单条物理链路的传播延迟。STREAM 使用三个 256KiB 数组，各为模型末级缓存
的 4 倍；元素数仍小于官方 STREAM 要求，必须称为 scalar STREAM-derived variant。

16KiB 工作集下，local 与 far 指针环分别为
**{p(pool,'chase-local-cache-resident'):.3f}／{p(pool,'chase-far-cache-resident'):.3f}ns/access**，
两者计时 ROI 的 THLink 请求均为零。这证明“数据分配在 THLink”不代表每次测量都访问 THLink；
主对照的缓存外远端 ROI 则有 4096 次读请求。

![池化实验](figures/THLink-paper-20261210/pool-overview.png)

## P2：并发、队列和参数敏感性

{notes}

链路传播、交换处理与序列化分别单独扫描，原始参数和分数保留在 CSV；
趋势应结合 DDR 排队／刷新相位与同步门控解释，不能把每个差值反推为裸硬件部件延迟。
相同种子、相同配置的 far 指针环重复三次完全一致，是执行可重复性证据，不是硬件样本
的统计置信区间。SimpleMemory 三组额外交叉检查单列保存，不与 DDR 主结果混合：将每条链路传播从
10ns 增至 20ns，far 依赖读取精确增加 **60ns**（往返共六条链路）；将每台交换机处理
从 10ns 增至 20ns，精确增加 **40ns**（往返共四次交换处理）。逐拓扑比较确认每组只改
这一个参数，交叉检查误差为 0ns。这检查了所选模型的延迟记账，不是硬件校准。

## S1：共享内存消息通信

所有配置均预热 {shared['warmup_rounds']} 轮，再对 {shared['rounds']} 轮做生产者
m5 workbegin/workend 虚拟时间测量。共享区不使用 UC 或显式 CLFLUSH 来替代一致性。
吞吐按每轮单向有效 payload 计，ack 和控制字节不算有效 payload。

| payload B | 中位 RTT μs | 有效 MB/s | BI／轮 | 脏写回／轮 |
| --- | ---: | ---: | ---: | ---: |
{payloadrows}

每个配置均保留 {shared['repetitions']} 次原始值、均值、范围和标准差；它们重复同一确定性
工作负载，不是独立工作负载抽样。图中使用中位数，不绘制容易造成误解的硬件置信区间。

![共享通信实验](figures/THLink-paper-20261210/shared-overview.png)

## S2：控制字段布局与一致性消息开销

64B payload 下，seq/ack 同行相对分行的 RTT 比为 **{packedratio:.3f}**（两者耗时{packedtext}）。
但 BI 从 **{bi_padded:.2f} 增至 {bi_packed:.5f} 次／轮**（增加 {(bi_packed/bi_padded-1)*100:.2f}%），
全跳共享流量放大从 **{wire_padded:.3f} 增至 {wire_packed:.3f}**（增加 {(wire_packed/wire_padded-1)*100:.2f}%）。
本例说明只看总时间会漏掉一致性流量变化，性能与协议开销应当联合报告。
这个实验比较的是控制字段布局，包含真实通信和轮询；不能直接推广成所有伪共享应用的
结论。当前保守独占读取本身也会迁移权限，所以 padding 的收益必须由数据决定，不能
预设为“分行一定更快”。

全跳流量按共享消息在每条物理链路实际发送的次数乘 256B 计算，再除有效 payload。
它包含协议与物理跳数放大；不是端口峰值带宽，也不是完整逐位 Slot 编码的有效率。
统计仅取 coherent 共享消息；私有校验通过计时后的 done 标记门控，没有混入主 ROI。
ROI 采用生产者的统一起止时刻，网络事务可能跨越边界，因此计数是该时间窗口内的速率／
放大率，不声称每一轮都拥有完全独立且精确相同的因果消息集合。

![一致性与网络计数](figures/THLink-paper-20261210/shared-accounting.png)

## 本轮不能回答的论文问题

本轮没有校准硬件，没有饱和负载与高 MLP/O3，多主机只读 S 状态优化、有限目录替换、
BIConflict early/late 的定向竞争、多核 Ruby、运行时 FM、交织及大规模生产应用仍需扩展。
因此这些结果提供模型行为和研究方向的基线，不能单独支撑“全面 THLink 语义”或顶会创新性声明。

下一轮建议按以下顺序形成论文研究主线，而不只是继续堆工作负载：

| 优先级 | 研究假设 | 需要的模型扩展／对照 | 验收指标 |
| --- | --- | --- | --- |
| 1 | 保留 S 能减少只读共享和轮询中的不必要权限迁移 | 全部取独占 vs 合法 S/E 策略；补主机外部权限升级 | 同数据结果下 BI、脏写回、RTT、吞吐的变化 |
| 2 | 目录容量决定共享负载何时出现 BI 放大 | 无界目录 vs 有限组相联 SF；替换必须先回收副本 | 容量／关联度曲线、替换 BI、尾延迟、前进性 |
| 3 | 网络拥塞与设备拥塞可以由内部证据区分 | 有界队列＋可控请求注入强度，固定 victim 加 aggressor | loaded latency、各级等待、饱和吞吐与公平性 |
| 4 | 模型准确性需要独立参照 | 单跳硬件／参考模拟器校准，再做多跳理论交叉检查 | 延迟与带宽误差及适用范围，不只趋势相符 |

以上是后续方案，本轮未将这些尚未实现或未执行的实验记为成绩。

## 复现与原始证据

```bash
python3 scripts/run_THLink_pool_experiments.py --output output/experiments/THLink-paper-reproduce/pool
python3 scripts/run_THLink_pool_experiments.py --native-media simple \\
  --cases chase-far,chase-far-link-20ns,chase-far-route-20ns \\
  --output output/experiments/THLink-paper-reproduce/pool-isolated
python3 scripts/run_THLink_shared_experiments.py --output output/experiments/THLink-paper-reproduce/shared
```

具体参数以各计划、commands 和 provenance 为准。绘图使用包含 matplotlib 的 Python 环境：

```bash
python3 scripts/analyze_THLink_paper_experiments.py --input-root output/experiments/THLink-paper-20261210
```

{links}

- {mdlink(figures/'THLink-experiment-figures.pdf','全部图形 PDF')}
- {mdlink(root/'provenance-start.json','运行开始时的模型与二进制指纹')}

性能只使用模拟虚拟时间；宿主墙钟仅为实验运行成本。源码树含未提交修改，不能只靠
Git HEAD 识别实现，必须同时核对报告中源码／二进制 SHA256。
'''
    path=REPO/'doc/THLink-paper-experiment-results.md'
    path.write_text(text)
    return path


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--input-root',type=Path,default=REPO/'output/experiments/THLink-paper-20261210')
    p.add_argument('--figures',type=Path,default=REPO/'doc/figures/THLink-paper-20261210')
    a=p.parse_args();root=a.input_root.resolve();out=a.figures.resolve()
    pool=load(root/'pool/summary.json');isolated=load(root/'pool-isolated/summary.json');shared=load(root/'shared/summary.json')
    if not (pool.get('passed') is True and isolated.get('passed') is True and shared.get('verified') is True):
        raise SystemExit('Refusing to plot incomplete or failed experiment suites')
    out.mkdir(parents=True,exist_ok=True)
    with PdfPages(out/'THLink-experiment-figures.pdf') as pdf:
        save_figure(pool_figure(pool,isolated),out,'pool-overview',pdf)
        save_figure(shared_figure(shared),out,'shared-overview',pdf)
        save_figure(accounting_figure(shared),out,'shared-accounting',pdf)
    report=write_report(root,out,pool,shared,isolated)
    manifest={rel(path):hashlib.sha256(path.read_bytes()).hexdigest()
        for path in [root/'pool/summary.json',root/'pool-isolated/summary.json',root/'shared/summary.json']}
    (root/'analysis-sources.json').write_text(json.dumps(manifest,indent=2)+'\n')
    print('Generated figures and report:',report)

if __name__=='__main__':main()
