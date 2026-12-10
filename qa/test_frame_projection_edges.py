"""STEP round-trip checks for visible, world-registered orthographic curves."""
from pathlib import Path
import tempfile
import unittest
import math
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from frame_projection_edges import project_plane_edges, project_side_edges


def reopened(parts,directory):
    import FreeCAD as App, Import

    path = str(Path(directory)/"assembly.step")
    original = App.newDocument()
    try:
        features=[]
        for i,(label,shape) in enumerate(parts):
            obj=original.addObject("Part::Feature",f"P{i}")
            obj.Label=label
            obj.Shape=shape
            features.append(obj)
        Import.export(features,path)
    finally:
        App.closeDocument(original.Name)
    result=App.newDocument()
    Import.insert(path,result.Name)
    return result


def has_circle(rows, x, z, r):
    return any(len(row["points"])>=16 and math.dist(row["points"][0],row["points"][-1])<.001
               and all(abs(math.dist(point,(x,z))-r)<.01 for point in row["points"])
               for row in rows)


class ProjectionEdges(unittest.TestCase):
    def test_oblique_plane_has_registered_local_coordinates(self):
        import FreeCAD as App, Part
        from types import SimpleNamespace
        u=(.6,0.,.8)
        v=(0.,1.,0.)
        shape=Part.makeBox(20,6,3)
        transform=App.Matrix(.6,0.,-.8,100.,0.,1.,0.,-40.,.8,0.,.6,70.,0.,0.,0.,1.)
        shape.transformShape(transform)
        rows,errors=project_plane_edges([SimpleNamespace(Label='oblique',Shape=shape)],
                                        (100.,-40.,70.),u,v,.5)
        self.assertFalse(errors)
        points=[p for row in rows for p in row['points']]
        self.assertAlmostEqual(min(p[0] for p in points),0.,places=5)
        self.assertAlmostEqual(max(p[0] for p in points),20.,places=5)
        self.assertAlmostEqual(min(p[1] for p in points),0.,places=5)
        self.assertAlmostEqual(max(p[1] for p in points),6.,places=5)

    def test_coincident_plate_edges_are_single_strokes_with_ambiguous_ownership(self):
        import FreeCAD as App, Part

        parts=[(label,Part.makeBox(8,2,12,App.Vector(3,y,17)))
               for label,y in (("near plate",-12),("far plate",4))]
        with tempfile.TemporaryDirectory() as directory:
            doc=reopened(parts,directory)
            try:
                rows,errors=project_side_edges([o for o in doc.Objects if o.TypeId=="Part::Feature"],.4)
                self.assertFalse(errors)
                self.assertEqual(len(rows),4)
                for row in rows:
                    self.assertEqual(set(row["parts"]),{"near plate","far plate"})
            finally:
                App.closeDocument(doc.Name)

    def test_registered_visible_through_and_blind_bores_with_occlusion(self):
        import FreeCAD as App, Part

        v=App.Vector
        plate=Part.makeBox(45,10,30,v(38,40,-52))
        for x,depth,radius in [(47,12,2.5),(64,5,3.)]:
            plate=plate.cut(Part.makeCylinder(radius,depth,v(x,39,-44),v(0,1,0)))
        # The plate occludes all four edges of this little post from -Y.
        post=Part.makeBox(3,2,7,v(71,53,-38))
        with tempfile.TemporaryDirectory() as directory:
            doc=reopened([("plate",plate),("rear post",post)],directory)
            try:
                solids=[o for o in doc.Objects if o.TypeId=="Part::Feature"]
                for observer in (-1,1):
                    rows,errors=project_side_edges(solids,.5,observer_y=observer)
                    self.assertFalse(errors)
                    self.assertTrue(has_circle(rows,47,-44,2.5))
                    self.assertEqual(has_circle(rows,64,-44,3.),observer==-1)
                    self.assertEqual(any("rear post" in r["parts"] for r in rows),observer==1)
                    all_points=[p for row in rows for p in row["points"]]
                    self.assertEqual((min(x for x,z in all_points),max(z for x,z in all_points)),(38,-22))
            finally:
                App.closeDocument(doc.Name)

    def test_cylinder_has_two_apparent_side_generators(self):
        import FreeCAD as App, Part

        with tempfile.TemporaryDirectory() as directory:
            doc=reopened([("cylinder",Part.makeCylinder(5,24,App.Vector(91,-42,113)))],directory)
            try:
                rows,errors=project_side_edges([o for o in doc.Objects if o.TypeId=="Part::Feature"],.5)
                self.assertFalse(errors)
                for x in (86,96):
                    self.assertTrue(any(all(abs(p[0]-x)<.001 for p in r["points"]) and
                              abs(abs(r["points"][-1][1]-r["points"][0][1])-24)<.001 for r in rows))
            finally:
                App.closeDocument(doc.Name)
