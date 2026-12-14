"""Exercise real topology compilation and the independent FM's control ABI."""
from io import StringIO
import errno
import json
from pathlib import Path
import sys
import unittest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / 'scripts'))
sys.path.insert(0, str(REPO / 'configs/simbricks'))
import THLink_fm as fm
from THLink_pbr_config import compile_topology, load_topology

A, B = 'hostA', 'hostB'
PAGE = 4096


class FabricManagerTest(unittest.TestCase):
    def setUp(self):
        source = load_topology(REPO / 'configs/simbricks/topologies/pbr_shared.json')
        self.snapshot = compile_topology(source, '/tmp/fm-unit')
        self.config = fm.configure(self.snapshot, '/tmp/fm-unit', budget=4*PAGE)
        self.log = StringIO()
        self.m = fm.Manager(self.config, self.log)

    def offer(self, host, uid, size=PAGE, kind=fm.POOL, error=0):
        dest, reply = self.m.host(host, (fm.OFFER, kind, uid, 0, size, 0, 0, 100))
        self.assertEqual((dest, reply[7]), (host, error))
        return reply

    def command(self, host, grant, op):
        return self.m.host(host, (op, *grant[1:7], 200))

    def commit(self, host, grant, op=fm.ACCEPT, error=0):
        dev, req = self.command(host, grant, op)
        self.assertIn(dev, self.config['devices'])
        self.assertEqual(req[7], 200+self.config['latency_ps'])
        dest, reply = self.m.device(dev, (*req[:6], req[7]+1, error))
        self.assertEqual((dest, reply[5], reply[6], reply[7]),
                         (host, req[7]+1, grant[6], error))

    def test_reservation_rollback_and_stale_lease(self):
        x = self.offer(A, 1, PAGE+1)
        self.assertEqual(x[4:6], (2*PAGE, self.config['mailboxes'][A]+PAGE))
        self.offer(A, 1, error=errno.EEXIST)
        self.assertEqual(self.command(B, x, fm.CANCEL)[1][7], errno.ESTALE)
        self.commit(A, x, error=errno.EACCES)
        self.assertEqual(self.command(A, x, fm.CANCEL)[1][7], 0)
        y = self.offer(A, 1, PAGE+1)
        self.assertEqual(x[5], y[5])
        self.assertNotEqual(x[6], y[6])
        self.commit(A, y)
        self.assertEqual(self.command(A, x, fm.RELEASE)[1][7], errno.ESTALE)
        self.commit(A, y, fm.RELEASE, errno.EBUSY)
        self.assertEqual(self.m.usage('mem1'), 2*PAGE)
        self.commit(A, y, fm.RELEASE)
        self.assertFalse(self.m.grants)

    def test_private_same_uuid_does_not_alias(self):
        a, b = self.offer(A, 1), self.offer(B, 1)
        self.assertNotEqual(self.m.grants[a[6]].backing, self.m.grants[b[6]].backing)
        self.assertEqual(self.m.usage('mem1'), 2*PAGE)
        self.offer(A, 2, 3*PAGE, error=errno.ENOSPC)

    def test_shared_alias_and_last_member(self):
        self.offer(A, 2, PAGE, fm.SHARED)
        a, b = [self.offer(h, 3, PAGE, fm.SHARED) for h in (A, B)]
        ga, gb = [self.m.grants[x[6]] for x in (a, b)]
        self.assertNotEqual(ga.ld, gb.ld)
        self.assertNotEqual(ga.dpa, gb.dpa)
        self.assertEqual(ga.backing, gb.backing)
        self.commit(B, b)
        self.commit(A, a)
        self.commit(B, b, fm.RELEASE)
        self.assertEqual(self.m.usage('mem2'), 2*PAGE)
        self.commit(A, a, fm.RELEASE)
        self.assertEqual(self.m.usage('mem2'), PAGE)
        events = [json.loads(line) for line in self.log.getvalue().splitlines()]
        self.assertEqual([e['retained'] for e in events if e['event']=='release'], [True, False])

    def test_pending_offer_does_not_keep_content_alive(self):
        a = self.offer(A, 3, PAGE, fm.SHARED)
        self.commit(A, a)
        self.offer(B, 3, 2*PAGE, fm.SHARED, errno.EINVAL)
        b = self.offer(B, 3, PAGE, fm.SHARED)
        self.commit(A, a, fm.RELEASE)
        self.assertFalse(json.loads(self.log.getvalue().splitlines()[-1])['retained'])
        self.assertEqual(self.m.usage('mem2'), PAGE)
        self.commit(B, b)
        self.commit(B, b, fm.RELEASE)
        self.assertEqual(self.m.usage('mem2'), 0)

    def test_untrusted_completion_cannot_commit(self):
        x = self.offer(A, 4)
        dev, cmd = self.command(A, x, fm.ACCEPT)
        for peer, when in [('mem2', cmd[7]), (dev, cmd[7]-1)]:
            with self.assertRaises(RuntimeError):
                self.m.device(peer, (*cmd[:6], when, 0))
        self.assertEqual(self.m.grants[x[6]].state, 'adding')
        self.assertIn(A, self.m.busy)

    def test_fragmentation_and_tracking_budget(self):
        records = [self.offer(A, i) for i in range(1, 5)]
        for i in (0, 2):
            self.command(A, records[i], fm.CANCEL)
        self.offer(B, 9, 2*PAGE, error=errno.ENOSPC)
        self.command(A, records[1], fm.CANCEL)
        self.config['limit'] = 1
        self.offer(B, 9, 2*PAGE, error=errno.ENOSPC)
        self.config['limit'] = 2
        g = self.offer(B, 9, 3*PAGE)
        self.assertEqual(self.m.grants[g[6]].backing, 0)

    def test_invalid_config(self):
        for kwargs in [dict(block=3000), dict(limit=0), dict(budget=4097),
                       dict(budget=1<<30), dict(latency=-1)]:
            with self.assertRaises(ValueError):
                fm.configure(self.snapshot, '/tmp/fm-unit', **kwargs)


if __name__ == '__main__':
    unittest.main()
