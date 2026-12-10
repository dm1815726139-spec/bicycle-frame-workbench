import sys
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import frame_cad_programs as programs
from frame_plan_extensions import validate_extensions, resolve_extensions


class ProgramValidation(unittest.TestCase):
    def test_rejects_non_geometry_capabilities(self):
        for code in ("import os", "open('test','w')", "App.openDocument('test')",
                     "x=Part.__dict__", "x=existing['x'].__class__", "while True: pass",
                     "eval('1')", "getattr(App,'Console')", "f=lambda:1", "x=[v for v in range(5)]"):
            with self.subTest(code=code),self.assertRaises((ValueError,SyntaxError)):
                programs.validate_program(code)

    def test_range_and_size_bounded(self):
        self.assertEqual(len(programs._range(512)),512)
        with self.assertRaises(ValueError):
            programs._range(513)

    def test_schema_and_resolution_retain_source(self):
        item={'name':'synthetic','handles':['AB'],'reason':'synthetic fixture',
              'code':"parts['block']=Part.makeBox(20,20,20)",'assumptions':['fixture only']}
        self.assertEqual(validate_extensions({'cad_programs':[item]}),{'AB'})
        with patch.object(programs,'drawing_snapshot',return_value=(None,[{'handle':'AB','type':'LINE'}])):
            resolved=resolve_extensions('unused',{}, {},{'cad_programs':[item]})['cad_programs'][0]
        self.assertEqual(resolved['source_refs'][0]['handle'],'AB')
        self.assertEqual(resolved['code'],item['code'])


class CADPrograms(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import FreeCAD,Part
        cls.App=FreeCAD;cls.Part=Part

    def test_blind_pocket_replacement_and_arbitrary_plane_plate(self):
        Part=self.Part;V=self.App.Vector
        original=Part.makeBox(20,20,20)
        program={'name':'synthetic pocket and plate','handles':['AB'],
                 'code':"""tool=Part.makeCylinder(3,5,App.Vector(10,10,20),App.Vector(0,0,-1))
replacements['host']=existing['host'].cut(tool)
wire=Part.makePolygon([App.Vector(20,2,2),App.Vector(20,8,2),App.Vector(20,8,8),App.Vector(20,2,8),App.Vector(20,2,2)])
parts['plate']=Part.Face(wire).extrude(App.Vector(2,0,0))"""}
        result=programs.execute_programs([('host',original)],[program])
        self.assertAlmostEqual(original.Volume,8000,places=5)
        self.assertEqual(len(result),2)
        self.assertAlmostEqual(result[0][1].Volume,8000-45*programs.math.pi,places=5)
        self.assertAlmostEqual(result[1][1].Volume,72,places=5)
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'synthetic.step'
            Part.makeCompound([shape for _,shape in result]).exportStep(str(path))
            readback=Part.read(str(path))
        self.assertEqual(len(readback.Solids),2)
        self.assertLess(readback.common(Part.makeCylinder(2,4,V(10,10,20),V(0,0,-1))).Volume,1e-6)
        self.assertGreater(readback.common(Part.makeCylinder(2,4,V(10,10,14),V(0,0,-1))).Volume,49)

    def test_mutating_source_copy_has_no_effect_without_replacement(self):
        host=self.Part.makeBox(10,10,10)
        result=programs.execute_programs([('host',host)],[{'name':'copy test','code':
             "existing['host'].translate(App.Vector(100,0,0))\nparts['new']=Part.makeBox(1,1,1)"}])
        self.assertAlmostEqual(result[0][1].BoundBox.XMin,0)
        self.assertAlmostEqual(host.BoundBox.XMin,0)

    def test_invalid_geometry_and_unknown_replacement_rejected(self):
        for code in ("parts['x']=Part.Shape()", "replacements['missing']=Part.makeBox(1,1,1)",
                     "x=Part.makeBox(1,1,1)"):
            with self.subTest(code=code),self.assertRaises(ValueError):
                programs.execute_programs([], [{'name':'invalid','code':code}])

    def test_disconnected_group_retains_both_solids_without_added_material(self):
        code="parts['assembly']=Part.makeBox(1,1,1).fuse(Part.makeBox(1,1,1,App.Vector(5,0,0)))"
        result=programs.execute_programs([],[{'name':'two separate boxes','code':code}])
        self.assertEqual(len(result),2)
        self.assertTrue(all(len(shape.Solids)==1 for _,shape in result))
        self.assertAlmostEqual(sum(shape.Volume for _,shape in result),2)
        self.assertEqual(result[0][0],'Drawing program 1 assembly / solid 1')
        self.assertAlmostEqual(result[0][1].distToShape(result[1][1])[0],4)

    def test_replacement_cannot_fragment_host(self):
        code="replacements['host']=existing['host'].cut(Part.makeBox(1,3,3,App.Vector(1,-1,-1)))"
        with self.assertRaisesRegex(ValueError,'不能把宿主切碎'):
            programs.execute_programs([('host',self.Part.makeBox(3,1,1))],[{'name':'split host','code':code}])

    def test_audit_never_claims_program_is_source_verification(self):
        obj=SimpleNamespace(Label='Drawing program 1 block',Shape=self.Part.makeBox(1,1,1))
        checks=programs.audit_programs([{'name':'block','handles':['AB']}],[obj])
        self.assertEqual(checks[0]['status'],'unresolved')
        self.assertEqual(checks[0]['measured']['outputs'][0]['volume_mm3'],1)
        self.assertEqual(checks[1]['status'],'matched')


if __name__=='__main__':
    unittest.main()
