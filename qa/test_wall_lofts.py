import sys
from pathlib import Path
from types import SimpleNamespace
import unittest

sys.path.append(r'D:\apps\frame-kimi')
import numpy as np
from frame_wall_lofts import resolve_wall_stations


class WallLofts(unittest.TestCase):
    def source(self):
        rows={key:{'handle':key,'type':'LINE','start_xy':[0,y],
                   'end_xy':[120,2*y],'effective_linetype':'CONTINUOUS','insert_path':[]}
              for key,y in (('A',10),('B',-10))}
        return SimpleNamespace(row=lambda key:rows[key],scale=1.),rows

    def test_tapered_visible_walls_build_a_hollow_loft(self):
        import FreeCAD as App
        import cad_kernel as cad
        src,_=self.source()
        formed=resolve_wall_stations(src,{'side_walls':{'first':['A'],'second':['B']}},
                                     [[0,0],[120,0]],np.array([0.,0.]),1,12.,1.)
        stations=formed['stations']
        self.assertAlmostEqual(stations[0]['height_mm'],20.)
        self.assertAlmostEqual(stations[-1]['height_mm'],40.)
        sections=[(App.Vector(*[r['center_xz_mm'][0],0,r['center_xz_mm'][1]]),12.,r['height_mm']) for r in stations]
        shape=cad.loft_tube(sections,1.)
        self.assertTrue(shape.isValid())
        self.assertEqual(len(shape.Solids),1)

    def test_annotation_and_disconnected_walls_cannot_create_material(self):
        src,rows=self.source()
        member={'side_walls':{'first':['A'],'second':['B']}}
        rows['A']['effective_layer']='尺寸'
        with self.assertRaises(ValueError):
            resolve_wall_stations(src,member,[[0,0],[120,0]],np.zeros(2),1,12.,1.)
        rows['A']['effective_layer']='0'
        rows['A']['end_xy']=[20,20]
        with self.assertRaises(ValueError):
            resolve_wall_stations(src,member,[[0,0],[120,0]],np.zeros(2),1,12.,1.)


if __name__=='__main__':
    unittest.main()
