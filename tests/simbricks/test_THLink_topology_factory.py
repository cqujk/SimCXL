"""Validate physical cycles, legal routes, isolation and negative route cases."""
from copy import deepcopy
from pathlib import Path
import sys
import unittest

REPO=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(REPO/'configs/simbricks'))
from THLink_topology_factory import make_topology, BASE, G
from THLink_pbr_config import compile_topology


class TopologyFactoryTest(unittest.TestCase):
    def test_all_pairs_classic_graphs_and_mesh_xy_distances(self):
        for kind,n in [('chain',4),('ring',4),('star',5),('tree',7),('clique',4),('mesh',4),('mesh',9),('mesh',16)]:
            with self.subTest(kind=kind,n=n):
                source,manifest=make_topology(kind,n)
                before=deepcopy(source)
                compiled=compile_topology(source,'/tmp/THLink-factory-test')
                self.assertEqual(source,before)
                self.assertEqual(len(compiled['paths']),n*n)
                self.assertFalse(any(node['params'].get('bindings') for node in compiled['nodes'].values()))
                if kind=='mesh':
                    side=int(n**.5)
                    for path in compiled['paths']:
                        u=int(path['host'][4:]);v=int(path['device'][3:])
                        self.assertEqual(len(path['request_switches'])-1,abs(u%side-v%side)+abs(u//side-v//side))

    def test_ring_physical_cycle_with_safe_routes_is_accepted(self):
        source,m=make_topology('ring',4)
        self.assertEqual(len(m['edges']),4)
        self.assertEqual(len(compile_topology(source,'/tmp/THLink-factory-test')['paths']),16)

    def test_cyclic_channel_dependency_rejected_even_without_route_loop(self):
        source,_=make_topology('ring',4,clockwise=True)
        with self.assertRaisesRegex(ValueError,'channel-dependency cycle'):
            compile_topology(source,'/tmp/THLink-factory-test')

    def test_missing_route_rejected(self):
        source,_=make_topology('mesh',4)
        sw=next(n for n in source['nodes'] if n['id']=='sw0')
        sw['routes']=[r for r in sw['routes'] if not (r['ingress']=='h0' and r['dpid']==67)]
        with self.assertRaisesRegex(ValueError,'missing route'):
            compile_topology(source,'/tmp/THLink-factory-test')

    def test_misdirected_device_route_rejected(self):
        source,_=make_topology('mesh',4)
        sw=next(n for n in source['nodes'] if n['id']=='sw0')
        row=next(r for r in sw['routes'] if r['ingress']=='h0' and r['dpid']==67)
        row['egress']='d0'
        with self.assertRaisesRegex(ValueError,'DPID must match'):
            compile_topology(source,'/tmp/THLink-factory-test')

    def test_ld_interface_cannot_identify_two_hosts(self):
        source,_=make_topology('mesh',4)
        sw=next(n for n in source['nodes'] if n['id']=='sw0')
        sw['ld_mappings'][1]['ld_id']=0
        with self.assertRaisesRegex(ValueError,'one private host binding'):
            compile_topology(source,'/tmp/THLink-factory-test')

    def test_distinct_host_hpas_keep_all_ld_paths(self):
        source,_=make_topology('mesh',9,different_hpa=True)
        paths=compile_topology(source,'/tmp/THLink-factory-test')['paths']
        self.assertEqual(len(paths),81)
        self.assertEqual(len({p['base'] for p in paths}),81)
        for p in paths:self.assertEqual(p['ld_id'],int(p['host'][4:]))

    def test_shared_alias_uses_distinct_interfaces_and_same_backing(self):
        source,_=make_topology('mesh',9,2,2,shared=True,different_hpa=True)
        compiled=compile_topology(source,'/tmp/THLink-factory-test')
        memory=compiled['nodes']['mem2']['ld_decoders']
        self.assertEqual({d['backing_base'] for d in memory},{0})
        self.assertEqual({d['ld_id'] for d in memory},{0,1})
        self.assertEqual(len({d['base'] for d in memory}),2)
        self.assertEqual(len(compiled['paths']),4)


if __name__=='__main__':unittest.main()
