from pathlib import Path
import sys
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from frame_assembly_ops import apply_receiver_cuts


class ReceiverCuts(unittest.TestCase):
    def test_host_cut_preserves_whole_accessory_and_removes_interference(self):
        import FreeCAD as App,Part
        host=Part.makeBox(30,20,10)
        outer=Part.makeCylinder(4,20,App.Vector(15,10,-5))
        tool=outer.cut(Part.makeCylinder(2,20,App.Vector(15,10,-5)))
        parts=apply_receiver_cuts([('host',host),('accessory',tool)],
             {'base-seat':'host','member-5':'accessory'},{'accessory':outer},
             [{'target':'base-seat','tool':'member-5','use_outer_envelope':True}])
        after=dict(parts)
        self.assertAlmostEqual(after['accessory'].Volume,tool.Volume)
        self.assertLess(after['host'].common(tool).Volume,1.e-6)
        self.assertEqual(len(after['host'].Solids),1)
        self.assertAlmostEqual(after['host'].distToShape(tool)[0],0.)

    def test_wrong_direction_and_nonintersecting_cut_are_rejected(self):
        import FreeCAD as App,Part
        parts=[('a',Part.makeBox(5,5,5)),('b',Part.makeBox(2,2,2,App.Vector(20,0,0)))]
        with self.assertRaises(ValueError):
            apply_receiver_cuts(parts,{'a':'a','b':'b'},{},[{'target':'a','tool':'b'}])
        with self.assertRaises(ValueError):
            apply_receiver_cuts(parts,{'a':'a'},{},[{'target':'a','tool':'a'}])
