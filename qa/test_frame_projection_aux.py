"""An independent auxiliary view, lateral material loss, and a missing projector."""
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
sys.path.insert(0,str(ROOT/"desktop"/"ezdxf-1.4.4.zip"))
from frame_projection_aux import audit_registered_plates
from frame_detail_audit import _cylinders
from frame_detail_joints import registered_auxiliary_routes
from frame_infer_sections import _read_annotations


def aux_sheet(path, projector=True):
    import ezdxf
    doc=ezdxf.new("R2010")
    doc.units=4
    layout=doc.modelspace()
    for y in (-42.5,-40,40,42.5):
        layout.add_line((0,y),(21,y))
    dim=layout.add_linear_dim(base=(0,0),p1=(10,-40),p2=(10,40),angle=90)
    dim.dimension.dxf.actual_measurement=80.
    dim.render()
    layout.add_line((10,100),(185,100),dxfattribs={"linetype":"CENTER"})
    if projector:
        layout.add_line((90,100),(90,-37),dxfattribs={"linetype":"CENTER"})
    plate=doc.blocks.new("PLATE")
    pts=[(-8,-21),(8,-21),(8,21),(-8,21)]
    for a,b in zip(pts,pts[1:]+pts[:1]):
        plate.add_line(a,b)
    plate.add_circle((0,0),2.5)
    layout.add_blockref("PLATE",(90,0))
    dim=layout.add_diameter_dim(center=(90,0),radius=2.5,angle=25)
    dim.dimension.dxf.actual_measurement=5.
    dim.render()
    doc.saveas(path)


class AuxiliaryProjection(unittest.TestCase):
    def test_view_uses_its_own_gauge_when_another_view_has_different_gauge(self):
        side={'origin_drawing_xy':[0,0],'x_sign':1,'landmarks':{'rear_axle':[10,100]},
              'members':[{'role':'seatstay','path':[[10,100],[185,100]]}]}
        sections={'values':{'rear_spacing':80,'dropout_thickness':3.}}
        with tempfile.TemporaryDirectory() as tmp:
            source=Path(tmp)/'aux.dxf'
            aux_sheet(source)
            import ezdxf
            drawing=ezdxf.readfile(source)
            for edge in drawing.modelspace().query('LINE'):
                if edge.dxf.start.x==0 and edge.dxf.end.x==21:
                    edge.dxf.end=(25,edge.dxf.end.y,0)
                if edge.dxf.start.x==90 and edge.dxf.start.y==100:
                    edge.dxf.end=(90,0,0)
            for sign in (-1,1):
                drawing.modelspace().add_line((25,sign*40),(25,sign*42.5))
            drawing.saveas(source)
            dims,_,raw=_read_annotations(source)
            result=registered_auxiliary_routes(dims,raw,side,sections)
            self.assertEqual(len(result),1)
            view,projectors,_=result[0]
            self.assertEqual(view['local_thickness_mm'],2.5)
            self.assertTrue(projectors)

    def test_registered_source_projection_and_solid_probe(self):
        import FreeCAD as App,Part
        side={"origin_drawing_xy":[0,0],"drawing_unit_to_mm":1,"x_sign":1,
              "landmarks":{"rear_axle":[10,100]},
              "members":[{"role":"seatstay","path":[[10,100],[185,100]]}]}
        sections={"values":{"rear_spacing":80,"dropout_thickness":2.5}}
        blank=Part.makeBox(16,42,2,App.Vector(82,-21,99))
        hole=Part.makeCylinder(2.5,8,App.Vector(90,0,96))
        with tempfile.TemporaryDirectory() as tmp:
            source=Path(tmp)/"aux.dxf"
            aux_sheet(source)
            for material,status in ((blank.cut(hole),"matched"),(blank,"mismatch"),(None,"missing")):
                objects=[SimpleNamespace(Label="source plate",Shape=material)] if material is not None else []
                row,=audit_registered_plates(source,side,sections,objects,_cylinders(objects))
                self.assertEqual(row["status"],status)
                self.assertEqual(row["expected"]["center_xz_mm"],[90,100])
            aux_sheet(source,projector=False)
            self.assertEqual(audit_registered_plates(source,side,sections,[],[]),[])
