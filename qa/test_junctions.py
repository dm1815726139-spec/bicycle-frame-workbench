import sys
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.append(r'D:\apps\frame-kimi')
import numpy as np
from frame_wall_lofts import resolve_wall_stations,build_wall_tube,validate_wall_junctions


class Junctions(unittest.TestCase):
    def source(self,marked=False):
        rows={key:{'handle':key,'type':'LINE','start_xy':[10,sign*10.5],
                   'end_xy':[90,sign*14.5],'effective_linetype':'CONTINUOUS','insert_path':[]}
              for key,sign in (('A',1),('B',-1))}
        if marked:
            rows['A']['effective_layer']='尺寸'
        return SimpleNamespace(row=lambda key:rows[key],scale=1.)

    def spec(self,src):
        return resolve_wall_stations(src,{'side_walls':{'first':['A'],'second':['B']}},
                                     [[0,0],[100,0]],np.zeros(2),1,12.,1.)

    def test_native_wall_continuation_reaches_only_verified_receivers(self):
        import FreeCAD as App,Part
        spec=self.spec(self.source())
        self.assertAlmostEqual(spec['stations'][0]['center_xz_mm'][0],0.)
        self.assertAlmostEqual(spec['stations'][-1]['center_xz_mm'][0],100.)
        self.assertGreater(spec['junction_extension_mm'][0],0.)
        receivers=[Part.makeCylinder(25,60,App.Vector(x,-30,0),App.Vector(0,1,0)) for x in (0,100)]
        validate_wall_junctions(spec,receivers)
        body,outer=build_wall_tube(spec,1.)
        for receiver in receivers:
            body=body.cut(receiver)
        self.assertTrue(body.isValid())
        self.assertEqual(len(body.Solids),1)
        self.assertGreater(body.Volume,0.)
        for receiver in receivers:
            self.assertLess(body.distToShape(receiver)[0],1.e-5)
            self.assertLess(body.common(receiver).Volume,1.e-5)
        with self.assertRaises(ValueError):
            validate_wall_junctions(spec,receivers[:1])

    def test_source_annotations_are_rejected(self):
        with self.assertRaises(ValueError):
            self.spec(self.source(marked=True))

    def test_curved_changing_sections_remain_valid_across_round_station(self):
        import math
        stations=[]
        for i in range(49):
            t=.8*i/48
            stations.append({'center_xz_mm':[400*math.sin(t),400*(1-math.cos(t))],
                             'tangent_xz':[math.cos(t),math.sin(t)],
                             'width_mm':24.,'height_mm':16.+18*i/48})
        body,outer=build_wall_tube({'stations':stations},1.)
        self.assertTrue(body.isValid())
        self.assertEqual(len(body.Solids),1)
        self.assertGreater(outer.Volume,body.Volume)

    def test_failed_global_loft_recovers_through_identical_adjacent_sections(self):
        import Part
        stations=[{'center_xz_mm':[i*12.,0.],'tangent_xz':[1.,0.],
                   'width_mm':16.,'height_mm':20.+i} for i in range(5)]
        native=Part.makeLoft
        def local_only(wires,*args):
            if len(wires)>2:
                raise ValueError('synthetic global topology failure')
            return native(wires,*args)
        with patch.object(Part,'makeLoft',side_effect=local_only):
            body,_=build_wall_tube({'stations':stations},1.)
        self.assertTrue(body.isValid())
        self.assertEqual(len(body.Solids),1)

    def test_slot_readback_uses_the_source_arc_center(self):
        import math
        import FreeCAD as App,Part
        from frame_fittings_cad import machine_seat_slot,measure_fittings
        item={'kind':'seat_mouth_slot','center_xz':[0,100],'axis_xz':[0,1],
              'wall_side':'rear','bore_mm':20.,'assumed_cut_span_mm':3.,
              'relief_radius_mm':1.5,'slot_depth_mm':30.,
              'slot_profile_uz':[[-8,0],[-8,-28.5],
                  [-9.5+1.5/math.sqrt(2),-28.5-1.5/math.sqrt(2)],[-9.5,-30]]}
        params={'seat_od':20.}
        plan={'fittings':[item]}
        blank=Part.makeCylinder(10,100).cut(Part.makeCylinder(8,100))
        machined=machine_seat_slot(blank,plan,params,[])
        self.assertGreater(blank.Volume-machined.Volume,0.)
        measured=measure_fittings(plan,params,{'Seat tube':machined})
        self.assertTrue(all(row['passed'] for row in measured))
        missing=measure_fittings(plan,params,{'Seat tube':blank})
        self.assertTrue(all(not row['passed'] for row in missing))


if __name__=='__main__':
    unittest.main()
