#!/usr/bin/env python3
"""Validate two real Linux guests, four-table switches and DCOH devices.

The OS can fast-forward with KVM while remote apertures remain reserved and
untouched. Each host then switches to TimingSimpleCPU and activates relative
fabric time zero. Only that synchronized ROI is a THLink timing experiment.
The original kernel and raw disk stay read-only; each guest has its own COW.
External kernel sources and binary images retain their own filenames. Supply
their paths explicitly. The UAPI exporter preserves numeric ioctl/layout ABI,
and --external-module-prefix overrides the detected kernel parameter prefix.
"""
import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import time

REPO=Path(__file__).resolve().parents[1]
PROJECT=REPO.parent
sys.path.insert(0,str(REPO/'configs/simbricks'))
from THLink_pbr_config import compile_topology,load_topology
import THLink_fm
from export_THLink_uapi import discover_uapi, export_uapi


def write_json(path,value):
    temporary=path.with_suffix(path.suffix+'.tmp')
    temporary.write_text(json.dumps(value,indent=2,sort_keys=True)+'\n')
    temporary.replace(path)


def load_json(path):
    try: return json.loads(path.read_text())
    except (FileNotFoundError,json.JSONDecodeError): return None


def terminate(processes):
    for process in processes.values():
        if process.poll() is None:
            try: os.killpg(process.pid,signal.SIGKILL)
            except ProcessLookupError: pass
    for process in processes.values(): process.wait()


def wait_for(predicate,processes,deadline,label):
    while not predicate():
        failed={n:p.returncode for n,p in processes.items() if p.poll() is not None}
        if failed: raise RuntimeError(f'model exited waiting for {label}: {failed}')
        if time.monotonic()>=deadline: raise TimeoutError('waiting for '+label)
        time.sleep(.025)


def require(value,message):
    if not value: raise RuntimeError(message)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--gem5',type=Path,default=REPO/'build/X86/gem5.opt')
    parser.add_argument('--kernel',type=Path,default=None)
    parser.add_argument('--disk-image',type=Path,default=PROJECT/'artifacts/THLink-linux-v1/parsec-THLinksim.img')
    parser.add_argument('--linux-source',type=Path,default=PROJECT/'linux-6.12')
    parser.add_argument('--linux-uapi-header',type=Path,default=None,
        help='external kernel UAPI header; otherwise discover its ABI signature')
    parser.add_argument('--external-module-prefix',default=None,
        help='external guest kernel module prefix; default follows its UAPI structure prefix')
    parser.add_argument('--topology',type=Path,default=REPO/'configs/simbricks/topologies/pbr_shared.json')
    parser.add_argument('--output',type=Path,default=None)
    parser.add_argument('--boot-cpu',choices=('kvm','timing'),default='kvm')
    parser.add_argument('--native-media',choices=('simple','ddr'),default='simple')
    parser.add_argument('--rounds',type=int,default=8)
    parser.add_argument('--queue-depth',type=int,default=8)
    parser.add_argument('--ring-entries',type=int,default=256)
    parser.add_argument('--timeout',type=float,default=1800)
    parser.add_argument('--max-roi-ticks',type=int,default=1000000000000)
    parser.add_argument('--status-interval-ticks',type=int,default=100000000)
    parser.add_argument('--cc',default='cc')
    parser.add_argument('--no-trace',action='store_true')
    parser.add_argument('--validate-only',action='store_true')
    parser.add_argument('--dcd',action='store_true',help='independent FM, Linux DC grants and packed FLITs')
    parser.add_argument('--dc-block',type=int,default=4096)
    parser.add_argument('--dc-limit',type=int,default=256)
    parser.add_argument('--dc-budget-bytes',type=int,default=0,
        help='allocatable media per device; 0 = all; exactly two initial pools enables contention test')
    parser.add_argument('--dc-latency-ps',type=int,default=500000)
    parser.add_argument('--pack-timeout-ps',type=int,default=4000)
    args=parser.parse_args()
    if args.external_module_prefix is not None and not re.fullmatch(
            r'[A-Za-z_][A-Za-z0-9_]*',args.external_module_prefix):
        parser.error('--external-module-prefix must be a kernel identifier')
    pressure = args.dcd and args.dc_budget_bytes == 2*max(16384,args.dc_block)
    if args.dcd:
        if args.dc_block < 4096 or args.dc_block & (args.dc_block - 1):
            parser.error('DC block must be a power of two >= 4096')
        if args.dc_limit < 3 or args.dc_block > 128 << 20:
            parser.error('this two-guest workload needs three simultaneous shared entries and two blocks')
        if 0 < args.dc_budget_bytes < 2*max(16384,args.dc_block) or (pressure and args.dc_block > 64 << 20):
            parser.error('need room for both pools and one more HPA block during contention')
        if args.kernel is None: args.kernel=PROJECT/'artifacts/THLink-dcd/boot/vmlinux'
        if args.output is None: args.output=REPO/'output/validation/THLink-dcd-fs'
    if args.kernel is None: args.kernel=PROJECT/'artifacts/THLink-linux-v1/boot/vmlinux'
    if args.output is None: args.output=REPO/'output/validation/THLink-shared-fs'
    if args.pack_timeout_ps<0: parser.error('pack timeout must be nonnegative')
    if not math.isfinite(args.timeout) or args.timeout<=0 or not 1<=args.rounds<=10000:
        parser.error('positive timeout and rounds in [1,10000] required')
    for path in (args.gem5,args.kernel,args.disk_image,args.topology):
        if not path.is_file(): parser.error('missing '+str(path))
    if args.boot_cpu=='kvm' and not os.access('/dev/kvm',os.R_OK|os.W_OK):
        parser.error('/dev/kvm is inaccessible; use --boot-cpu timing')
    output=args.output.resolve()
    output.mkdir(parents=True,exist_ok=True)
    for file in ('summary.json','failure.json','stop.tick'):
        (output/file).unlink(missing_ok=True)
    start=time.monotonic()
    deadline=start+args.timeout
    processes,logs,commands={},{},{}
    fm={}
    report={'passed':False,'scope':'static-pool-and-hardware-coherent-shared-fullsystem',
        'boot_cpu':args.boot_cpu,'roi_cpu':'TimingSimpleCPU','synchronized_roi':True,
        'rounds':args.rounds,'kernel':str(args.kernel.resolve()),
        'disk_image':str(args.disk_image.resolve()),
        'kernel_sha256':hashlib.sha256(args.kernel.read_bytes()).hexdigest(),
        'disk_stat':{'size':args.disk_image.stat().st_size,'mtime_ns':args.disk_image.stat().st_mtime_ns},
        'limitations':['one CPU core per host','conservative exclusive fills',
            'semantic one-message 256B FLIT policy; no multi-message packing']}
    try:
        if args.dcd:
            report['scope']='dcd-fm-packed-flit-linux-pool-shared'
            report['limitations'][-1]='simulator management mailbox; whole-grant release, logical zero on reuse'
        headers=output/'headers/linux'
        headers.mkdir(parents=True,exist_ok=True)
        external_uapi=args.linux_uapi_header or discover_uapi(args.linux_source)
        external_abi=export_uapi(external_uapi,headers/'THLinksim.h')
        if args.external_module_prefix is None:
            args.external_module_prefix=external_abi['module_prefix']
        report['external_abi']=external_abi
        report['external_module_prefix']=args.external_module_prefix
        guest=output/'THLink-shared-guest'
        command=[args.cc,'-O2','-static','-std=c11','-Wall','-Wextra','-Werror','-s',
            '-I'+str(headers.parent),str(REPO/'tests/THLink_tests/THLink_shared_guest.c'),'-o',str(guest)]
        if args.dcd: command.insert(1,'-DTHLinkSIM_TEST_DC')
        if pressure: command.insert(1,f'-DTHLinkSIM_PRESSURE={args.dc_budget_bytes}ULL')
        subprocess.run(command,check=True,cwd=REPO)
        report['guest_compile_command']=command
        report['guest_sha256']=hashlib.sha256(guest.read_bytes()).hexdigest()
        with tempfile.TemporaryDirectory(prefix='THLink-shared-fs-') as channel_dir:
            snapshot=compile_topology(load_topology(args.topology),channel_dir,
                queue_depth=args.queue_depth,ring_entries=args.ring_entries)
            snapshot['transport']['wall_timeout_ms']=max(30000,int(args.timeout*1000))
            if args.dcd:
                THLink_fm.configure(snapshot,channel_dir,args.dc_block,args.dc_limit,args.dc_latency_ps,args.dc_budget_bytes)
                snapshot['transport']['pack_timeout_ps']=args.pack_timeout_ps
            snapshot_path=output/'snapshot.json'
            write_json(snapshot_path,snapshot)
            if args.validate_only:
                report['configuration_passed']=True
                report['execution_skipped']=True
                report['scope']='configuration-only; no execution'
                print('THLinkSIM SHARED FS CONFIG PASS '+str(snapshot_path)); return 0
            if args.dcd:
                for stale in ('fm.ready','fm-result.json','fm.jsonl'):
                    (output/stale).unlink(missing_ok=True)
                commands['fm']=[sys.executable,str(REPO/'scripts/THLink_fm.py'),str(snapshot_path)]
                logs['fm']=(output/'fm.log').open('w')
                fm['fm']=subprocess.Popen(commands['fm'],cwd=REPO,stdout=logs['fm'],
                    stderr=subprocess.STDOUT,start_new_session=True)
                wait_for(lambda:(output/'fm.ready').exists(),fm,deadline,'FM listeners')
            stop_file=output/'stop.tick'
            for name in snapshot['launch_order']:
                node=snapshot['nodes'][name]
                connectors=[Path(l['socket']) for l in snapshot['links']
                    if name in (l['a'].split('.')[0],l['b'].split('.')[0])
                    and l['listen'].split('.')[0]!=name]
                wait_for(lambda:all(p.exists() for p in connectors),{**processes,**fm},deadline,name+' listeners')
                directory=output/name
                directory.mkdir(exist_ok=True)
                for stale in ('guest-result.json','guest-ready.log','guest-report.log','roi-start.json','status.json','result.json','fabric.jsonl','disk.cow'):
                    (directory/stale).unlink(missing_ok=True)
                command=[str(args.gem5.resolve()),'--listener-mode=off','--outdir',str(directory)]
                if node['kind']=='host':
                    command+=[str(REPO/'configs/simbricks/THLink_shared_fs_host.py'),
                        '--kernel',str(args.kernel.resolve()),'--disk-image',str(args.disk_image.resolve()),
                        '--guest-binary',str(guest),'--boot-cpu',args.boot_cpu,
                        '--rounds',str(args.rounds),'--max-roi-ticks',str(args.max_roi_ticks),
                        '--external-module-prefix',args.external_module_prefix]
                else:
                    command+=[str(REPO/'configs/simbricks/THLink_shared_fs_endpoint.py'),
                        '--native-media',args.native_media]
                command+=['--snapshot',str(snapshot_path),'--node',name,
                    '--stop-file',str(stop_file),'--status-interval-ticks',str(args.status_interval_ticks)]
                if args.no_trace: command+=['--no-trace']
                commands[name]=command
                logs[name]=(directory/'process.log').open('w')
                processes[name]=subprocess.Popen(command,cwd=REPO,stdout=logs[name],
                    stderr=subprocess.STDOUT,start_new_session=True)
            write_json(output/'commands.json',commands)
            hosts=[n for n,v in snapshot['nodes'].items() if v['kind']=='host']
            def sources_done():
                return all((load_json(output/n/'guest-result.json') or {}).get('frozen') for n in hosts)
            wait_for(sources_done,{**processes,**fm},deadline,'both Linux guests finish')
            source_end=max(load_json(output/n/'guest-result.json')['model']['transport']['relative_tick'] for n in hosts)
            def drained():
                statuses=[load_json(output/n/'status.json') for n in processes]
                return all(s and s.get('relative_tick',-1)>=source_end and s.get('model',{}).get('idle') for s in statuses)
            wait_for(drained,{**processes,**fm},deadline,'fabric drain')
            statuses={n:load_json(output/n/'status.json') for n in processes}
            stop=max(s['relative_tick'] for s in statuses.values())+max(10000000,10*args.status_interval_ticks)
            temporary_stop=stop_file.with_suffix('.tmp')
            temporary_stop.write_text(str(stop)+'\n')
            temporary_stop.replace(stop_file)
            report['coordinated_relative_stop_tick']=stop
            report['pre_stop_status']=statuses
            while any(p.poll() is None for p in processes.values()):
                failed={n:p.returncode for n,p in processes.items() if p.poll() not in (None,0)}
                if failed: raise RuntimeError('process failed '+str(failed))
                if time.monotonic()>=deadline: raise TimeoutError('waiting for coordinated stop')
                time.sleep(.025)
            results={n:load_json(output/n/'result.json') for n in processes}
            require(all(results.values()),'missing final results')
            for name,result in results.items():
                model=result.get('model',{})
                require(result.get('stop_cause')=='THLink fabric coordinated stop',name+' wrong stop')
                require(model.get('idle'),name+' not idle')
                require(model['transport'].get('relative_tick')==stop,name+' relative stop mismatch')
                transport_state=model['transport']
                require(transport_state.get('sync') is True,name+' transport not synchronized')
                require(transport_state.get('credit_channels')==6,name+' missing six message-class credit pools')
                for link in transport_state.get('links',[]):
                    require(link.get('rx_used')==0 and link.get('reserved')==0,name+' retained link resources')
                    require(link.get('tx_credits')==6*args.queue_depth,name+' credits did not return')
                    channels=link.get('channels',[])
                    require(len(channels)==6,name+' missing per-class credit evidence')
                    require(all(c.get('tx_credits')==args.queue_depth and c.get('rx_used')==0 and c.get('reserved')==0 for c in channels),name+' per-class resources did not drain')
                if result['kind']=='host':
                    require(result.get('passed') and result.get('frozen'),name+' guest incomplete')
                    require(not result.get('local_THLink_backing'),name+' has local THLink backing')
                    require(model.get('accepted',0)>0,name+' no fabric accesses')
                if result['kind']=='device':
                    native=result.get('native_backend',{})
                    require(native.get('native_drain_complete') is True and native.get('transport_quiesced') is True and native.get('native_drain_method')=='m5.drain',name+' native backend did not drain')
                    require(model.get('backend_requests')==model.get('backend_responses'),name+' backend requests remain')
                    require(model.get('backend_requests',0)>0,name+' backend was not exercised')
            def link_state(endpoint):
                node_name,port_name=endpoint.split('.')
                node=snapshot['nodes'][node_name]
                index=next(i for i,p in enumerate(node['ports']) if p['name']==port_name) if node['kind']=='switch' else 0
                return results[node_name]['model']['transport']['links'][index]
            for link in snapshot['links']:
                left,right=link_state(link['a']),link_state(link['b'])
                for source,destination in ((left,right),(right,left)):
                    require(source.get('sent',0)>0,'link direction was not exercised '+link['a']+' ↔ '+link['b'])
                    require(source.get('sent')==destination.get('received'),'data accounting mismatch '+link['a']+' ↔ '+link['b'])
                    require(source.get('credit_sent')==destination.get('credit_received'),'credit accounting mismatch '+link['a']+' ↔ '+link['b'])
            # Never accept a WB test that happened to pass by bypassing BI.
            shared_devices=[r['model'] for r in results.values() if r['kind']=='device' and r['model'].get('shared_backing')]
            require(shared_devices,'no coherent shared device in results')
            require(sum(m.get('dcoh',{}).get('bisnp_sent',0) for m in shared_devices)>0,'no device BI observed')
            require(sum(m.get('dcoh',{}).get('birsp_received',0) for m in shared_devices)>0,'no BI responses observed')
            require(sum(m.get('dcoh',{}).get('writebacks_during_bi',0) for m in shared_devices)>0,'no DCOH dirty-data handoff observed')
            require(sum(r['model'].get('bi_dirty_writebacks',0) for r in results.values() if r['kind']=='host')>0,'no real Classic dirty snoop writeback observed')
            if args.dcd:
                require(fm['fm'].wait(timeout=max(1,deadline-time.monotonic()))==0,'FM failed: see fm.log')
                dc=load_json(output/'fm-result.json')
                report['fm']=dc
                require(dc and not dc['grants'] and not dc['pending'] and not any(dc['bytes_in_use'].values()),
                        'FM did not return all capacity')
                events=[json.loads(line) for line in (output/'fm.jsonl').read_text().splitlines()]
                shared=[e for e in events if e['event']=='accept' and e['uuid'].startswith('2222')]
                require(len(shared)==2 and len({e['dpa'] for e in shared})==2 and
                        len({(e['device'],e['backing']) for e in shared})==1,'shared alias not exercised')
                require(any(e['event']=='release' and e['retained'] for e in events),'no retained shared backing')
                reused=[e for e in events if e['event']=='accept' and e['uuid'].startswith('33')]
                require(len(reused)==2 and reused[0]['lease']!=reused[1]['lease'] and
                        len({(e['device'],e['backing'],e['hpa']) for e in reused})==1,
                        'reallocation did not reuse exact backing')
                report['reuse_checked']=True
                require(dc['counts'].get('cancel')==2,'missing rollback after failed user copyout')
                if pressure:
                    retry=[e for e in events if e['event']=='accept' and e['uuid'].startswith('44')]
                    donor=[e for e in events if e['event']=='release' and e['host']=='hostB'
                           and e['uuid'].startswith('1111')]
                    require(len(retry)==1 and donor and retry[0]['backing']==donor[0]['backing'] and
                            retry[0]['device']==donor[0]['device'] and retry[0]['tick']>donor[0]['tick'] and
                            dc['counts']['reject']==3 and
                            dc['peak_reserved_bytes'][retry[0]['device']]==args.dc_budget_bytes,
                            'capacity contention/reuse was not exercised')
                    report['pressure_checked']=True
                devices=[r['model'] for r in results.values() if r['kind']=='device']
                require(dc['counts']['accept']==dc['counts']['release']==sum(m['dc_adds'] for m in devices),
                        'grant accounting mismatch')
                for m in devices:
                    require(m['dc_adds']==m['dc_releases'] and m['dc_hits']>0 and
                            not (m['dc_extents'] or m['dc_valid_lines'] or m['access_errors'] or
                                 m['decode_errors'] or m['dcoh']['directory_entries']), 'device DC leak or error')
                for name in hosts:
                    r=results[name]
                    require('THLinkSIM_DC_PASS' in r['guest_report'] and r['model']['dc_commands']>0 and
                            not r['model']['errors'],name+' failed DC lifecycle')
                require(all(r['model']['transport']['flit_mode']=='packed' for r in results.values()),'legacy FLIT')
                links=[l for r in results.values() for l in r['model']['transport']['links']]
                report['packing']={key:sum(l[key] for l in links) for key in
                    ('actual_flits_sent','actual_flits_received','packed_messages','slot_data','slot_occupied','carry_flits')}
                require(report['packing']['slot_data']>0,'missing FLIT data slots')
                report['packing']['multi_message_evidence']=any(
                    l['packed_messages']>l['actual_flits_sent'] for l in links)
                if args.pack_timeout_ps==4000 and args.queue_depth==8:
                    require(report['packing']['multi_message_evidence'],'no evidence of multi-message packing')
                for link in snapshot['links']:
                    a,b=link_state(link['a']),link_state(link['b'])
                    require(a['actual_flits_sent']==b['actual_flits_received'] and
                            b['actual_flits_sent']==a['actual_flits_received'],'FLIT imbalance')
            report['results']=results
            report['passed']=True
    except (Exception,KeyboardInterrupt) as error:
        report['error']=type(error).__name__+': '+str(error)
        for name in {**processes,**fm}:
            path=output/'fm.log' if name=='fm' else output/name/'process.log'
            print(name+':\n'+'\n'.join(path.read_text(errors='replace').splitlines()[-12:]),file=sys.stderr)
    finally:
        terminate({**processes,**fm})
        for log in logs.values(): log.close()
        report['elapsed_seconds']=time.monotonic()-start
        report['returncodes']={n:p.returncode for n,p in {**processes,**fm}.items()}
        report['commands']=commands
        report['partial_guests']={n:load_json(output/n/'guest-result.json') for n in processes if snapshot['nodes'][n]['kind']=='host'} if 'snapshot' in locals() else {}
        write_json(output/'summary.json',report)
    print('THLinkSIM SHARED FS RESULT '+json.dumps({'passed':report['passed'],'output':str(output),'error':report.get('error'),'elapsed_seconds':report['elapsed_seconds']},sort_keys=True))
    return 0 if report['passed'] else 1

if __name__=='__main__': sys.exit(main())
