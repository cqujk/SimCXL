"""Expand the two-switch sharing fixture without changing transport timing."""
from copy import deepcopy


LAYOUTS = {'flat': None, 'pairs': [[0, 1], [2, 3]],
           'striped': [[0, 2], [1, 3]], 'single': [[0, 1, 2, 3]]}


def four_hosts(source, layout, root_ps):
    nodes = {node['id']: node for node in source['nodes']}
    first, second = nodes['switch1'], nodes['switch2']
    private, shared = nodes['mem1'], nodes['mem2']
    private['capacity'] = 4 * private['ld_decoders'][0]['size']
    for ld, name in enumerate(('hostC', 'hostD'), start=2):
        host = deepcopy(nodes['hostA'])
        pid = host['pid'] + ld
        host.update(id=name, pid=pid, host_id=ld)
        source['nodes'].append(host)
        first['ports'].append(dict(name=name, kind='host', pid=pid))
        for decoder in list(first['decoders']):
            if decoder['host_pid'] == nodes['hostA']['pid']:
                first['decoders'].append(dict(decoder, host_pid=pid))
        source['links'].append(dict(a=name + '.link', b='switch1.' + name,
                                    listen='switch1.' + name))
        for switch, device in ((first, private), (second, shared)):
            switch['ld_mappings'].append(dict(port=device['id'], host_pid=pid, ld_id=ld))
            row = dict(device['ld_decoders'][0], ld_id=ld)
            if device is private:
                row['backing_base'] = ld * row['size']
            device['ld_decoders'].append(row)
        for port in first['ports']:
            if port['name'] == name:
                continue
            first['routes'].append(dict(ingress=port['name'], dpid=pid, egress=name))
            target = 64 if port['name'] == 'isl' else port['pid']
            first['routes'].append(dict(ingress=name, dpid=target, egress=port['name']))
        second['routes'].append(dict(ingress='mem2', dpid=pid, egress='isl'))
    shared['root_lookup_ps'] = root_ps
    if LAYOUTS[layout]:
        shared['coherence_groups'] = LAYOUTS[layout]
    else:
        shared.pop('coherence_groups', None)
    return source
