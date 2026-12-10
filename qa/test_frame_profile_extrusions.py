"""Model-selected source loops with independent unit/rotation, hole and station controls."""
import math
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
sys.path.insert(0,str(ROOT/"desktop"/"ezdxf-1.4.4.zip"))
import ezdxf
import FreeCAD as App
import Part
from frame_profile_extrusions import resolve_extrusions
from frame_profile_extrusions_cad import audit_profile_proposals, make_profile, measure_profile


def fixture(file,scale=1.,clockwise=False):
    doc=ezdxf.new("R2010")
    doc.units=ezdxf.units.MM if scale==1 else ezdxf.units.IN
    sheet=doc.modelspace()
    doc.layers.new("CENTER")
    def xy(x,y): return (x/scale+300,y/scale+400)
    def line(a,b,center=False):
        return sheet.add_line(a,b,dxfattribs={"layer":"CENTER"} if center else {}).dxf.handle
    outline=sheet.add_lwpolyline([xy(-16,0),xy(16,0),xy(12,20),xy(-14,14)],close=True).dxf.handle
    bore=sheet.add_circle(xy(3,7),2.2/scale).dxf.handle
    def aux(x,y):
        a=.67*(-1 if clockwise else 1)
        return ((x*math.cos(a)-y*math.sin(a))/scale+20,(y*math.cos(a)+x*math.sin(a))/scale+60)
    axis=line(aux(0,0),aux(80,0),True)
    thickness=line(aux(6,12),aux(6,16))
    other=line(aux(70,12),aux(70,16))
    pending=[line(xy(-16,0),xy(16,0)),line(xy(16,0),xy(12,20)),line(xy(12,20),xy(-14,14))]
    doc.saveas(file)
    plan={"origin_drawing_xy":[300,400],"x_sign":1,"z_sign":1,"drawing_unit_to_mm":scale,
          "landmarks":{"bb":[0,0]},"evidence":{"view_bounds":[*xy(-40,-10),*xy(40,30)]}}
    item={"name":"课堂自由外形","outline":[outline],"holes":[[bore]],"axis":axis,"span":thickness,
          "datum":"bb","datum_end":"start","station_direction":"+x","left_in_view":"left","reason":"底部侧视和横向端边共站位"}
    return plan,item,other,pending


class SourceExtrusion(unittest.TestCase):
    def test_interpreted_thickness_and_offset_keep_original_loops_and_uncertainty(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'accessory.dxf'
            side,old,_,_=fixture(path)
            proposal={key:old[key] for key in ('name','outline','holes','reason')}
            proposal['placement']={'thickness_mm':2.5,'y_offset_mm':18.,
                                   'reason':'synthetic interpreted attachment placement'}
            item,=resolve_extrusions(path,side,[proposal])
            self.assertEqual(item['registration']['lateral_basis'],'model_interpreted')
            self.assertTrue(item['assumptions'])
            self.assertEqual(item['y_min_mm'],16.75)
            self.assertEqual(item['y_max_mm'],19.25)
            shape=make_profile(item)
            self.assertTrue(shape.isValid())
            self.assertTrue(all(c['passed'] for c in measure_profile(shape,item)))
            checks=audit_profile_proposals(path,side,[proposal],[SimpleNamespace(Label='interpreted',Shape=shape)])
            self.assertEqual(checks[0]['status'],'matched')
            self.assertEqual(checks[0]['source_registration']['lateral_basis'],'model_interpreted')
    def test_component_intersection_is_separate_from_profile_accuracy(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"plate.dxf"
            side,proposal,_,_=fixture(path)
            item,=resolve_extrusions(path,side,[proposal])
            shape=make_profile(item)
            source=SimpleNamespace(Label="A",Shape=shape)
            for shift,overlap_fraction in ((1.,0.),(.75,.25)):
                neighbour=shape.copy()
                neighbour.translate(App.Vector(0,shift*shape.BoundBox.YLength,0))
                check,assembly=audit_profile_proposals(path,side,[proposal],[source,SimpleNamespace(Label="B",Shape=neighbour)])
                self.assertEqual(check['status'],'matched')
                measured=assembly['measured']
                self.assertEqual(measured['unmeasured_pairs'],[])
                if overlap_fraction:
                    self.assertEqual(assembly['status'],'unresolved')
                    pair,=measured['overlaps']
                    self.assertEqual(pair['component'],'B')
                    self.assertAlmostEqual(pair['common_volume_mm3'],overlap_fraction*shape.Volume,places=5)
                else:
                    self.assertAlmostEqual(shape.distToShape(neighbour)[0],0.,places=6)
                    self.assertEqual(assembly['status'],'matched')
                    self.assertEqual(measured['overlaps'],[])

    def test_exact_source_and_native_step(self):
        with tempfile.TemporaryDirectory() as tmp:
            file=Path(tmp)/"unfamiliar.dxf"
            for scale,angle in ((1.,False),(25.4,True)):
                side,prop,_,_=fixture(file,scale,angle)
                item,=resolve_extrusions(file,side,[prop])
                self.assertAlmostEqual(item["y_min_mm"],12.,places=4)
                self.assertAlmostEqual(item["thickness_mm"],4.,places=4)
                shape=make_profile(item)
                doc=App.newDocument("NewProfile")
                try:
                    part=doc.addObject("Part::Feature","DifferentName")
                    part.Shape=shape
                    step=Path(tmp)/"roundtrip.step"
                    Part.export([part],str(step))
                finally:
                    App.closeDocument(doc.Name)
                read=Part.read(str(step)).Solids[0]
                self.assertTrue(all(c["passed"] for c in measure_profile(read,item)))
                self.assertTrue(read.isValid())
                without_hole=make_profile({**item,"holes":[]})
                failures={c["field"] for c in measure_profile(without_hole,item) if not c["passed"]}
                self.assertIn("drawing_extrusion_1_holes_1",failures)
                moved=read.copy();moved.translate(App.Vector(2,0,0))
                self.assertFalse(all(c["passed"] for c in measure_profile(moved,item)))

    def test_missing_witnesses_and_open_loop(self):
        with tempfile.TemporaryDirectory() as tmp:
            file=Path(tmp)/"u.dxf"
            side,item,other,pending=fixture(file)
            for args in ({**item,"span":other},{**item,"outline":pending},{**item,"axis":item["span"]},
                         {**item,"span":"0"},{**item,"thickness_mm":4},{**item,"holes":[[item["outline"][0]]]}):
                with self.assertRaises(ValueError): resolve_extrusions(file,side,[args])
            piece,=resolve_extrusions(file,side,[{**item,"left_in_view":"right"}])
            self.assertAlmostEqual(piece["y_max_mm"],-12.,places=4)
            with self.assertRaises(ValueError):
                resolve_extrusions(file,side,[item,{**item,"name":"不同的名称"}])
            self.assertEqual(len(resolve_extrusions(file,side,[item,{**item,"name":"另一侧","left_in_view":"right"}])),2)


if __name__=="__main__":
    unittest.main()
