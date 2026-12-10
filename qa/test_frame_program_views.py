"""An unrelated synthetic plate, with a hole, in a tilted local plane."""
import math
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from frame_program_views import audit_views,validate_views


class ProgramViews(unittest.TestCase):
    def setUp(self):
        import FreeCAD as App,Part,ezdxf
        self.App=App;self.Part=Part
        scratch=tempfile.TemporaryDirectory();self.addCleanup(scratch.cleanup)
        self.path=Path(scratch.name)/'synthetic.dxf'
        doc=ezdxf.new();model=doc.modelspace()
        coords=[(300,700),(320,700),(320,710),(300,710),(300,700)]
        handles=[model.add_line(a,b).dxf.handle for a,b in zip(coords,coords[1:])]
        self.hole=model.add_circle((307,705),1.5).dxf.handle
        self.axis=model.add_line((280,705),(340,705),dxfattribs={'linetype':'CENTER'}).dxf.handle
        doc.saveas(self.path)
        self.u=App.Vector(0,math.cos(.63),math.sin(.63));self.v=App.Vector(1,0,0)
        self.origin=App.Vector(13,-7,5);self.normal=self.u.cross(self.v)
        def point(x,y):return self.origin+x*self.u+y*self.v
        wire=Part.makePolygon([point(x,y) for x,y in [(0,0),(20,0),(20,10),(0,10),(0,0)]])
        self.blank=Part.Face(wire).extrude(2*self.normal)
        self.plate=self.blank.cut(Part.makeCylinder(1.5,2,point(7,5),self.normal))
        self.view={'name':'tilted plate','handles':[*handles,self.hole],'parts':['plate'],
                   'source_origin_xy':[300,700],'origin_xyz_mm':list(self.origin),
                   'horizontal_xyz':list(self.u),'vertical_xyz':list(self.v),'reason':'synthetic reference'}

    def audit(self,shape,view=None):
        # Export and reopen the file, so the projection is of the actual STEP.
        path=self.path.with_suffix('.step');shape.exportStep(str(path))
        reopened=self.Part.read(str(path))
        obj=SimpleNamespace(Label='Drawing program 1 plate',Shape=reopened)
        return audit_views(self.path,{'views':[view or self.view]},1,[obj])[0]

    def test_tilted_actual_plane_matches_source_outer_and_hole(self):
        result=self.audit(self.plate)
        self.assertEqual(result['status'],'matched',result)
        self.assertGreaterEqual(result['measured']['coverage']['source_matched_fraction'],.98)
        self.assertGreaterEqual(result['measured']['coverage']['model_matched_fraction'],.98)

    def test_missing_hole_is_detected(self):
        result=self.audit(self.blank)
        self.assertEqual(result['status'],'mismatch')
        self.assertLess(result['measured']['coverage']['source_matched_fraction'],.9)

    def test_wrong_plane_does_not_get_credit_for_valid_shape(self):
        view={**self.view,'horizontal_xyz':list(self.v),'vertical_xyz':list(self.u)}
        result=self.audit(self.plate,view)
        self.assertEqual(result['status'],'mismatch')

    def test_annotation_cannot_be_used_as_visible_material(self):
        result=self.audit(self.plate,{**self.view,'handles':[self.axis]})
        self.assertEqual(result['status'],'unresolved')
        self.assertEqual(len(result['measured']['excluded_source']),1)

    def test_non_rigid_plane_rejected(self):
        with self.assertRaises(ValueError):
            validate_views([{**self.view,'horizontal_xyz':[2,0,0]}])

    def test_view_parent_selects_all_group_children(self):
        obj=SimpleNamespace(Label='Drawing program 1 plate / solid 1',Shape=self.plate)
        result=audit_views(self.path,{'views':[self.view]},1,[obj])[0]
        self.assertEqual(result['status'],'matched')


if __name__=='__main__':
    unittest.main()
