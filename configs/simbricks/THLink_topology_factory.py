"""Generate static four-table PBR graphs with independently checkable routes.

Physical cycles are supported. Routing is dimension ordered for meshes, or
U*D* using a BFS total rank for other graphs. Socket listeners are oriented
separately, by node index; socket startup order is not the routing algorithm.
"""
from collections import deque
from math import isqrt

G = 256 << 20
BASE = 1 << 32


def graph(kind, n):
    if n < 1:
        raise ValueError('positive switch count required')
    coords = {}
    if kind == 'mesh':
        side = isqrt(n)
        if side*side != n:
            raise ValueError('mesh requires a square switch count')
        coords = {i:(i%side,i//side) for i in range(n)}
        edges = [(i,j) for i in range(n) for j in range(i+1,n)
            if sum(abs(a-b) for a,b in zip(coords[i],coords[j])) == 1]
    elif kind == 'chain':
        edges = [(i,i+1) for i in range(n-1)]
    elif kind == 'ring':
        if n < 3:
            raise ValueError('ring requires at least three switches')
        edges = sorted({tuple(sorted((i,(i+1)%n))) for i in range(n)})
    elif kind == 'star':
        edges = [(0,i) for i in range(1,n)]
    elif kind == 'tree':
        edges = [((i-1)//2,i) for i in range(1,n)]
    elif kind == 'clique':
        edges = [(i,j) for i in range(n) for j in range(i+1,n)]
    else:
        raise ValueError('unknown graph kind')
    return edges, coords


def make_topology(kind, switches, hosts=None, devices=None, *, routing=None,
                  different_hpa=False, shared=False, clockwise=False):
    h = switches if hosts is None else hosts
    d = switches if devices is None else devices
    if not 1 <= h <= 16 or not 1 <= d <= 32:
        raise ValueError('current LD binding supports 1..16 hosts and 1..32 devices')
    if shared and (h != 2 or d != 2):
        raise ValueError('shared CPU fixture has two hosts and two devices')
    edges,coords = graph(kind,switches)
    adjacency = {i:[] for i in range(switches)}
    for u,v in edges:
        adjacency[u].append(v);adjacency[v].append(u)
    for ns in adjacency.values(): ns.sort()
    distance = {0:0};q=deque([0])
    while q:
        u=q.popleft()
        for v in adjacency[u]:
            if v not in distance:distance[v]=distance[u]+1;q.append(v)
    rank = {u:(distance[u],u) for u in adjacency}
    route_kind = routing or ('xy' if kind=='mesh' else 'updown')
    host_at = [0 if shared else i%switches for i in range(h)]
    if shared:host_at=[0,switches-1]
    device_at = [i%switches for i in range(d)]
    if shared:device_at=[0,switches-1]
    # All physical target PIDs, including FPorts, have unique global numbers.
    next_pid=256
    sws=[]
    for i in range(switches):
        ports=[]
        for j in adjacency[i]:
            ports.append(dict(name=f'f{j}',kind='fabric',pid=next_pid));next_pid+=1
        for k in range(h):
            if host_at[k]==i:ports.append(dict(name=f'h{k}',kind='host',pid=16+k))
        for k in range(d):
            if device_at[k]==i:ports.append(dict(name=f'd{k}',kind='mld',pid=64+k))
        sws.append(dict(id=f'sw{i}',kind='switch',ports=ports,decoders=[],bindings=[],ld_mappings=[],routes=[]))
    if next_pid >= 0xfff:raise ValueError('fabric PID space exceeded')
    def hpa(k,j):return BASE + j*G + (k*(64<<30) if different_hpa else 0)
    for k in range(h):
        for j in range(d):
            sws[host_at[k]]['decoders'].append(dict(host_pid=16+k,base=hpa(k,j),size=G,target_pid=64+j))
            sws[device_at[j]]['ld_mappings'].append(dict(port=f'd{j}',host_pid=16+k,ld_id=k))
    targets=[(16+k,host_at[k],f'h{k}') for k in range(h)] + [(64+j,device_at[j],f'd{j}') for j in range(d)]
    def next_hop(u,target,ingress):
        if clockwise:
            return (u+1)%switches
        if route_kind=='xy':
            x,y=coords[u];tx,ty=coords[target]
            return next(v for v in adjacency[u] if coords[v] ==
                ((x+(1 if tx>x else -1),y) if x!=tx else (x,y+(1 if ty>y else -1))))
        # Infer U/D phase from the incoming physical edge. Never transition
        # from D to U. BFS on this state graph chooses a shortest legal path.
        down=ingress.startswith('f') and rank[int(ingress[1:])] < rank[u]
        queue=deque([(u,down,None)]);seen={(u,down)}
        while queue:
            here,phase,first=queue.popleft()
            if here==target:return first
            for v in adjacency[here]:
                edge_down=rank[v]>rank[here]
                if phase and not edge_down:continue
                state=(v,phase or edge_down)
                if state not in seen:
                    seen.add(state);queue.append((v,state[1],v if first is None else first))
        return None
    for i,sw in enumerate(sws):
        for port in sw['ports']:
            ingress=port['name']
            for pid,target,edge_port in targets:
                if target==i:egress=edge_port
                else:
                    hop=next_hop(i,target,ingress)
                    if hop is None:continue
                    egress=f'f{hop}'
                if egress != ingress:
                    sw['routes'].append(dict(ingress=ingress,dpid=pid,egress=egress))
    nodes=[]
    for k in range(h):
        name=('hostA','hostB')[k] if shared else f'host{k}'
        windows=[dict(base=hpa(k,j),size=G,**({'coherent':True} if shared and j==1 else {})) for j in range(d)]
        nodes.append(dict(id=name,kind='host',pid=16+k,host_id=k,windows=windows))
    nodes+=sws
    for j in range(d):
        decoders=[]
        for k in range(h):
            coherent=shared and j==1
            decoders.append(dict(ld_id=k,base=hpa(k,j),size=G,dpa_skip=0,
                backing_base=0 if coherent else k*G,
                **(dict(coherent=True,share_group='common') if coherent else {})))
        name=f'mem{j+1}' if shared else f'mem{j}'
        nodes.append(dict(id=name,kind='device',capacity=G if shared and j==1 else (1<<(h-1).bit_length())*G,
            backend_base=0,ld_decoders=decoders))
    links=[]
    for u,v in edges:
        links.append(dict(a=f'sw{u}.f{v}',b=f'sw{v}.f{u}',listen=f'sw{max(u,v)}.f{min(u,v)}'))
    for k in range(h):
        name=('hostA','hostB')[k] if shared else f'host{k}'
        links.append(dict(a=f'{name}.link',b=f'sw{host_at[k]}.h{k}',listen=f'sw{host_at[k]}.h{k}'))
    for j in range(d):
        name=f'mem{j+1}' if shared else f'mem{j}'
        links.append(dict(a=f'sw{device_at[j]}.d{j}',b=f'{name}.link',listen=f'{name}.link'))
    topology=dict(schema_version=1,description=f'{kind}({switches}), {route_kind} routes, {h} hosts/{d} devices',
        features=dict(runtime_fm=False,sharing=shared,bi=shared,interleave_ways=1),
        transport=dict(link_latency_ps=10000,sync_interval_ps=10000,queue_depth=8,ring_entries=256,
            send_latency_ps=8000,route_latency_ps=10000,wall_timeout_ms=240000,
            slot_mode='packed',pack_timeout_ps=0,pack_policy='fifo',rx_dispatch='responses-first'),
        nodes=nodes,links=links)
    manifest=dict(kind=kind,switches=switches,hosts=h,devices=d,edges=edges,coordinates=coords,
        host_switch=host_at,device_switch=device_at,routing=route_kind,
        different_hpa=different_hpa,shared=shared)
    return topology,manifest
