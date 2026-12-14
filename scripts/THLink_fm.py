#!/usr/bin/env python3
"""Independent FM for fixed-route LD-FAM. Simulator control ABI, not CCI.

Host frame: op, kind, uuid_lo, uuid_hi, bytes, HPA, lease, request_tick.
Device frame: op, LD, DPA, bytes, backing, lease, kind, earliest_tick.
Replies echo the request with errno in word 7 and device tick in word 6
(device replies only). For host ACCEPT/RELEASE completions, word 5 carries
that tick instead of the unused HPA. Identity comes from the per-node socket.
"""
import argparse
from collections import Counter
from dataclasses import asdict, dataclass
import errno
import json
from pathlib import Path
import selectors
import socket
import struct

FRAME = struct.Struct('<8Q')
OFFER, ACCEPT, CANCEL, RELEASE = range(1, 5)
POOL, SHARED = 1, 2


def configure(snapshot, directory, block=4096, limit=256, latency=500000, budget=0):
    if block < 4096 or block & (block - 1) or limit < 1 or latency < 0:
        raise ValueError('DC block must be power-of-two >=4096; positive extent limit required')
    if budget < 0 or budget % block:
        raise ValueError('DC budget must be a nonnegative multiple of block size')
    cfg = {'block': block, 'limit': limit, 'latency_ps': latency, 'sockets': {},
           'mailboxes': {}, 'regions': [], 'devices': {}}
    for name, node in snapshot['nodes'].items():
        if node['kind'] == 'switch':
            continue
        cfg['sockets'][name] = str(Path(directory) / f'fm{len(cfg["sockets"])}.sock')
        if node['kind'] == 'device':
            capacity = node['backend']['capacity_bytes']
            if budget > capacity:
                raise ValueError(f'DC budget exceeds {name} media capacity')
            cfg['devices'][name] = budget or capacity
        else:
            cfg['mailboxes'][name] = min(w['base'] for w in node['windows'])
    for path in snapshot['paths']:
        dev, host, ld = path['device'], path['host'], path['ld_id']
        decoders = sorted((d for d in snapshot['nodes'][dev]['ld_decoders']
                           if d['ld_id'] == ld), key=lambda d: d['base'])
        dpa = 0
        for d in decoders:
            dpa += d['dpa_skip']
            if d['base'] <= path['base'] and path['base'] + path['size'] <= d['base'] + d['size']:
                dpa += path['base'] - d['base']
                break
            dpa += d['size']
        else:
            raise ValueError('no DC decoder')
        if path['size'] % block or dpa % block or path['base'] % block:
            raise ValueError('unaligned DC window')
        cfg['regions'].append(dict(host=host, device=dev, ld=ld, dpa=dpa,
                                   base=path['base'], size=path['size'],
                                   kind=SHARED if path.get('coherent') else POOL,
                                   group=d.get('share_group')))
    snapshot['dc'] = cfg
    snapshot['features'] = dict(snapshot['features'], runtime_fm=True)
    snapshot['transport']['slot_mode'] = 'packed'
    return cfg


def first_fit(start, end, size, occupied):
    for base, length in sorted(occupied):
        if start + size <= base:
            break
        start = max(start, base + length)
    return start if start + size <= end else None


@dataclass
class Grant:
    host: str
    uuid: str
    kind: int
    size: int
    device: str
    ld: int
    hpa: int
    dpa: int
    backing: int
    lease: int
    group: str | None
    state: str = 'offered'


class Manager:
    def __init__(self, cfg, log):
        self.cfg, self.log = cfg, log
        self.grants = {}
        self.next_lease = 1
        self.busy = {}
        self.counts = Counter()
        self.peak = Counter()

    def record(self, event, **fields):
        self.counts[event] += 1
        self.log.write(json.dumps(dict(event=event, **fields)) + '\n')
        self.log.flush()

    def usage(self, device):
        ranges = {(g.backing, g.size) for g in self.grants.values() if g.device == device}
        return sum(n for _, n in ranges)

    def offer(self, host, uuid, kind, requested):
        block = self.cfg['block']
        size = (requested + block - 1) // block * block
        if not requested or kind not in (POOL, SHARED) or int(uuid, 16) == 0:
            return errno.EINVAL
        grants = list(self.grants.values())
        if any(g.host == host and g.uuid == uuid for g in grants):
            return errno.EEXIST
        peer = next((g for g in grants if kind == g.kind == SHARED and g.uuid == uuid), None)
        if peer and peer.size != size:
            return errno.EINVAL
        choices = []
        for region in self.cfg['regions']:
            if region['host'] != host or region['kind'] != kind:
                continue
            dev, base = region['device'], region['base']
            if peer and (peer.device != dev or not peer.group or peer.group != region['group']):
                continue
            local = [g for g in grants if g.device == dev]
            if len(local) >= self.cfg['limit']:
                continue
            skip = block if base == self.cfg['mailboxes'][host] else 0
            hpa = first_fit(base + skip, base + region['size'], size,
                            [(g.hpa, g.size) for g in grants if g.host == host
                             and base <= g.hpa < base + region['size']])
            backing = peer.backing if peer else first_fit(
                0, self.cfg['devices'][dev], size, [(g.backing, g.size) for g in local])
            if hpa is None or backing is None:
                continue
            choices.append((self.usage(dev) / self.cfg['devices'][dev], dev, hpa,
                            Grant(host, uuid, kind, size, dev, region['ld'], hpa,
                                  region['dpa'] + hpa - base, backing, self.next_lease,
                                  region['group'])))
        if not choices:
            return errno.ENOSPC
        g = min(choices, key=lambda c: c[:3])[3]
        self.next_lease += 1
        self.grants[g.lease] = g
        self.peak[g.device] = max(self.usage(g.device), self.peak[g.device])
        return g

    def host(self, host, frame):
        op, kind, lo, hi, size, hpa, lease, tick = frame
        uuid = struct.pack('<QQ', lo, hi).hex()
        if host in self.busy:
            raise RuntimeError('overlapping management commands from one mailbox')
        def reject(code):
            self.record('reject', host=host, tick=tick, op=op, errno=code,
                        uuid=uuid, kind=kind, requested=size, lease=lease)
            return host, (*frame[:5], 0, lease, code)
        if op == OFFER:
            if hpa or lease:
                return reject(errno.EINVAL)
            g = self.offer(host, uuid, kind, size)
            if isinstance(g, int):
                return reject(g)
            self.record('offer', tick=tick, requested=size, **asdict(g))
            return host, (op, kind, lo, hi, g.size, g.hpa, g.lease, 0)
        g = self.grants.get(lease)
        if not g or (g.host, g.uuid, g.kind, g.size, g.hpa) != (host, uuid, kind, size, hpa):
            return reject(errno.ESTALE)
        if op == CANCEL and g.state == 'offered':
            del self.grants[lease]
            self.record('cancel', tick=tick, **asdict(g))
            return host, (*frame[:7], 0)
        if (op, g.state) not in ((ACCEPT, 'offered'), (RELEASE, 'active')):
            return reject(errno.EINVAL)
        g.state = 'adding' if op == ACCEPT else 'releasing'
        self.busy[host] = frame
        self.record(g.state, tick=tick, **asdict(g))
        return g.device, (op, g.ld, g.dpa, size, g.backing, lease, kind,
                          tick + self.cfg['latency_ps'])

    def device(self, device, frame):
        op, ld, dpa, size, backing, lease, tick, rc = frame
        g = self.grants.get(lease)
        if not g or g.host not in self.busy or self.busy[g.host][6] != lease:
            raise RuntimeError('unexpected device completion or stale lease')
        original = self.busy[g.host]
        if ((device, op, ld, dpa, size, backing) !=
                (g.device, original[0], g.ld, g.dpa, g.size, g.backing) or
                tick < original[7] + self.cfg['latency_ps']):
            raise RuntimeError('stale, mismatched or premature device ack')
        del self.busy[g.host]
        if rc:
            g.state = 'offered' if op == ACCEPT else 'active'
            self.record('device_error', tick=tick, errno=rc, **asdict(g))
        elif op == ACCEPT:
            g.state = 'active'
            self.record('accept', tick=tick, **asdict(g))
        else:
            del self.grants[lease]
            g.state = 'released'
            # Only committed aliases preserve data. An outstanding offer
            # reserves space but is not a member until the device ACKs it.
            retained = any(x.device == device and x.backing == backing and
                           x.state in ('active', 'releasing') for x in self.grants.values())
            self.record('release', tick=tick, retained=retained, **asdict(g))
        return g.host, (*original[:5], tick, lease, rc)

    def report(self):
        return dict(counts=dict(self.counts), pending=len(self.busy),
                    grants=[asdict(g) for g in self.grants.values()],
                    bytes_in_use={d:self.usage(d) for d in self.cfg['devices']},
                    peak_reserved_bytes=dict(self.peak))


def serve(snapshot, output):
    cfg = snapshot['dc']
    peers = {}
    with selectors.DefaultSelector() as events, (output/'fm.jsonl').open('w') as log:
        manager = Manager(cfg, log)
        for name, path in cfg['sockets'].items():
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
            listener.bind(path)
            listener.listen(1)
            events.register(listener, selectors.EVENT_READ, (name, True))
        (output/'fm.ready').write_text('listening\n')
        closed = set()
        while len(closed) < len(cfg['sockets']):
            for key, _ in events.select():
                name, listening = key.data
                sock = key.fileobj
                if listening:
                    peers[name], _ = sock.accept()
                    events.unregister(sock)
                    sock.close()
                    events.register(peers[name], selectors.EVENT_READ, (name, False))
                    continue
                data = sock.recv(FRAME.size + 1)
                if not data:
                    events.unregister(sock)
                    sock.close()
                    closed.add(name)
                    continue
                method = manager.device if name in cfg['devices'] else manager.host
                target, reply = method(name, FRAME.unpack(data))
                if peers[target].send(FRAME.pack(*reply)) != FRAME.size:
                    raise RuntimeError('short FM reply')
        report = manager.report()
        (output/'fm-result.json').write_text(json.dumps(report, indent=2) + '\n')
        if report['grants'] or report['pending']:
            raise RuntimeError('FM stopped with unreleased capacity')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('snapshot', type=Path)
    args = parser.parse_args()
    serve(json.loads(args.snapshot.read_text()), args.snapshot.parent)
