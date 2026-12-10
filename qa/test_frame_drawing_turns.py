"""Source-certified stepped shafts, including rotated, renamed and exploded linework."""
import math
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from frame_drawing_turns import resolve_turned_parts, turned_candidates


def fixture(path,angle,missing=False,wrong_station=0,ambiguous=False,plates=False,twin=False):
    lines=[]
    def rec(kind,h,values,layer="object"):
        for k,v in [(0,kind),(5,h),(8,layer),*values]:
            lines.extend((str(k),str(v)))
    def xy(x,y):
        return 240+x*math.cos(angle)-y*math.sin(angle),65+x*math.sin(angle)+y*math.cos(angle)
    def line(h,a,b,layer="object"):
        x,y=xy(*a);xx,yy=xy(*b);rec("LINE",h,[(10,x),(20,y),(11,xx),(21,yy)],layer)
    line("A0",(0,-5),(0,22),"CENTER")
    for h,x,a,b in [("11",2.8,-4,7),("12",-2.8,-4,7),("13",4.6,7,20),("14",-4.6,7,20)]:
        if not (missing and h=="13"):line(h,(x,a),(x,b))
    for h,r,y in [("15",2.8,-4),("16",4.6,7),("17",4.6,20)]:line(h,(-r,y),(r,y))
    line("B0",(-30,105),(30,105),"CENTER")
    if plates:
        for side,lo,hi in (("1",61,65),("2",145,149)):
            line("F"+side+"0",(-25,lo),(-3,lo))
            line("F"+side+"1",(-25,hi),(-3,hi))
            line("F"+side+"2",(-25,lo),(-25,hi))
        ax,ay=xy(-25,65);bx,by=xy(-25,145)
        rec("DIMENSION","F0",[(70,1),(10,bx),(20,by),(13,ax),(23,ay),(14,bx),(24,by),(42,80),(1,"<>")])
    if twin:
        line("AA",(0,31),(0,58),"CENTER")
        for h,x,a,b in [("E1",2.8,32,43),("E2",-2.8,32,43),("E3",4.6,43,56),("E4",-4.6,43,56)]:
            line(h,(x,a),(x,b))
        for h,r,y in [("E5",2.8,32),("E6",4.6,43),("E7",4.6,56)]:line(h,(-r,y),(r,y))
    for i,y in enumerate((95,115)):
        for j,rr in enumerate((2.8,4.6)):
            x,yy=xy(wrong_station,y)
            rec("CIRCLE",f"C{i}{j}",[(10,x),(20,yy),(40,rr)])
    if ambiguous:
        x,y=xy(wrong_station,95)
        rec("CIRCLE","C03",[(10,x),(20,y),(40,1.1)])
    ax,ay=xy(wrong_station,95);bx,by=xy(wrong_station,115)
    rec("DIMENSION","D0",[(70,1),(10,bx),(20,by),(11,bx),(21,by),(13,ax),(23,ay),(14,bx),(24,by),(42,20),(1,"<>")])
    path.write_text("\n".join(["0","SECTION","2","HEADER","9","$INSUNITS","70","4","0","ENDSEC",
                              "0","SECTION","2","ENTITIES",*lines,"0","ENDSEC","0","EOF",""]),"ascii")
    return {"origin_drawing_xy":[240,65],"x_sign":1,"z_sign":1,"drawing_unit_to_mm":1.0,
            "dimensions":{"seat_od":26},"landmarks":{"bb":[0,0],"rear_axle":[-50,0],"seat_top":[0,40]},"members":[]}


class TurnTests(unittest.TestCase):
    def setUp(self):
        td=tempfile.TemporaryDirectory();self.addCleanup(td.cleanup);self.file=Path(td.name)/"fresh.dxf"
        self.p={"name":"阶梯定位轴","axis":"A0","end_ring":"C00","registration":"B0","spacing":"D0","reason":"两视图测量。"}

    def test_moved_rotated_exploded_and_duplicate(self):
        for angle in (0,.61):
            side=fixture(self.file,angle)
            options=turned_candidates(self.file,side)["items"]
            self.assertEqual(len(options),2)
            parts=resolve_turned_parts(self.file,side,[x["proposal"] for x in options])
            self.assertEqual(sorted(round(x["registration"]["lateral_mm"],3) for x in parts),[-10.,10.])
            self.assertTrue(all(x["registration"]["midplane_basis"]=="interpreted_centerline" for x in parts))
            self.assertTrue(all(x["registration"]["spacing_basis"]=="symmetric_dimension" for x in parts))
            self.assertTrue(all("横向安装位置待" in option["proposal"]["reason"] for option in options))
            self.assertEqual([round(b["radius_mm"],2) for b in parts[0]["bands"]],[2.8,4.6])
            with self.assertRaises(ValueError):resolve_turned_parts(self.file,side,[self.p,{**self.p,"name":"第二个名字"}])
            with self.assertRaises(ValueError):resolve_turned_parts(self.file,side,[{**self.p,"fit_hidden_to":"member-1"}])
            wrong=[dict(option["proposal"],left_in_view=hand) for option,hand in zip(options,("right","left"))]
            with self.assertRaisesRegex(ValueError,"left_in_view"):resolve_turned_parts(self.file,side,wrong)

    def test_missing_station_or_walls_and_unexplained_bore(self):
        for args in ({"missing":True},{"wrong_station":6},{"ambiguous":True}):
            side=fixture(self.file,.1,**args)
            with self.assertRaises(ValueError):resolve_turned_parts(self.file,side,[self.p])

    def test_source_conflict_requires_unique_paired_datum_and_explicit_choice(self):
        side=fixture(self.file,.31,wrong_station=.42,plates=True)
        options=turned_candidates(self.file,side)["items"]
        self.assertEqual(len(options),2)
        self.assertTrue(all(q["registration"]["station_basis"]=="side_profile" for q in options))
        self.assertAlmostEqual(options[0]["registration"]["station_difference_mm"],.42,places=4)
        p={**self.p,"registration":"F0","station_basis":"side_profile"}
        self.assertEqual(len(resolve_turned_parts(self.file,side,[p])),1)
        for omitted in ("spacing","station_basis"):
            with self.assertRaises(ValueError):resolve_turned_parts(self.file,side,[{k:v for k,v in p.items() if k!=omitted}])
        for options in (dict(plates=False,wrong_station=.42),dict(plates=True,wrong_station=1.7),
                        dict(plates=True,wrong_station=.42,twin=True)):
            side=fixture(self.file,.31,**options)
            self.assertFalse(turned_candidates(self.file,side)["items"])

    def test_hidden_contact_is_bounded_and_preserves_the_working_station(self):
        import FreeCAD as App, Part
        from frame_drawing_turns_cad import make_turned_part, measure_turned_part
        corners=[(-2.5,-2),(2.5,-2),(2.5,2),(-2.5,2),(-2.5,-2)]
        item={"axis_origin_xyz":[0,0,0],"axis_direction_xyz":[1,0,0],"plane_direction_xyz":[0,0,1],
              "bands":[{"start_mm":0,"end_mm":2,"radius_mm":1.2,"section":"round"},
                       {"start_mm":2,"end_mm":4,"radius_mm":2.5,"section":"projected_base"}],
              "end_outline":[{"start":p,"end":q} for p,q in zip(corners,corners[1:])]}
        host=Part.makeCylinder(3,20,App.Vector(7.5,3,-10),App.Vector(0,0,1))
        free=make_turned_part(item)
        self.assertGreater(free.distToShape(host)[0],.1)
        fit={**item,"hidden_fit":{"component":"fixture host","at":"end","overlap_y_mm":[1,2],"max_allowance_mm":2}}
        parts={"fixture host":host}
        placed=make_turned_part(fit,parts)
        checks=measure_turned_part(placed,fit,parts=parts)
        self.assertTrue(all(c["passed"] for c in checks),checks)
        support=next(c for c in checks if c['field'].endswith('mount_supported_fraction'))
        self.assertEqual(support['measured'],1.)
        from frame_drawing_turns_cad import _landing
        _,foot,direction,_=_landing(fit,parts)
        old=free.fuse(foot.extrude(direction*(7.5-math.sqrt(8)-4))).removeSplitter()
        old_checks=measure_turned_part(old,fit,parts=parts)
        self.assertTrue(any(not c['passed'] for c in old_checks if c['field'].endswith('mount_supported_fraction')))
        step=self.file.with_suffix('.step');placed.exportStep(str(step))
        self.assertTrue(all(c['passed'] for c in measure_turned_part(Part.read(str(step)),fit,parts=parts)))
        self.assertAlmostEqual(placed.BoundBox.XMin,free.BoundBox.XMin,places=6)
        with self.assertRaises(ValueError):
            make_turned_part(fit,{"fixture host":host.translated(App.Vector(10,0,0))})
        with self.assertRaises(ValueError):
            make_turned_part({**item,"hidden_fit":{**fit["hidden_fit"],"overlap_y_mm":[3,4]}},parts)
        hollow=host.cut(Part.makeCylinder(2,20,App.Vector(7.5,3,-10),App.Vector(0,0,1)))
        hollow_fit={**fit,'hidden_fit':{**fit['hidden_fit'],'max_allowance_mm':8}}
        hollow_parts={'fixture host':hollow}
        saddle=make_turned_part(hollow_fit,hollow_parts)
        self.assertTrue(all(c['passed'] for c in measure_turned_part(saddle,hollow_fit,parts=hollow_parts)))
        with self.assertRaisesRegex(ValueError,'fit_hidden_to'):
            make_turned_part({**item,'fit_options':[{'component':'fixture host'}]},parts)
        flush_host=Part.makeBox(5,10,10,App.Vector(4,-5,-5))
        flush_parts={'fixture host':flush_host}
        flush=make_turned_part(fit,flush_parts)
        self.assertAlmostEqual(flush.Volume,free.Volume,places=6)
        self.assertTrue(all(c['passed'] for c in measure_turned_part(flush,fit,parts=flush_parts)))

    def test_export_withdraw_one_part_and_move_a_part(self):
        import FreeCAD as App, Import
        from frame_drawing_turns_cad import make_turned_part, measure_turned_part, audit_turned_parts
        side=fixture(self.file,.49)
        specs=[x["proposal"] for x in turned_candidates(self.file,side)["items"]]
        items=resolve_turned_parts(self.file,side,specs)
        written=App.newDocument("source_turns")
        try:
            for i,item in enumerate(items):
                o=written.addObject("Part::Feature",f"Blank{i}")
                o.Shape=make_turned_part(item)
                self.assertTrue(all(x["passed"] for x in measure_turned_part(o.Shape,item)))
            step=self.file.with_suffix(".step")
            Import.export(written.Objects,str(step))
        finally:App.closeDocument(written.Name)
        opened=App.newDocument("verify_turns")
        try:
            Import.insert(str(step),opened.Name)
            objects=[o for o in opened.Objects if o.TypeId=="Part::Feature" and o.Shape.Solids]
            observed=audit_turned_parts(self.file,side,specs,objects)
            self.assertEqual([r["status"] for r in observed],["matched","matched"])
            self.assertEqual([v["measured"] for v in observed[0]["measured"]["checks"] if v["field"]=="pair_axis_spacing"],[20.])
            self.assertEqual(sorted(r["status"] for r in audit_turned_parts(self.file,side,specs,objects[:1])),["matched","missing"])
            # Two opposite occurrence references misinterpreted as one installation must
            # never allow a single real STEP solid to satisfy both source instances.
            inconsistent=[dict(spec,left_in_view=hand) for spec,hand in zip(specs,("right","left"))]
            self.assertEqual([r["status"] for r in audit_turned_parts(self.file,side,inconsistent,objects)],["mismatch","mismatch"])
            wrong=objects[1].Shape.translated(App.Vector(0,3,0))
            self.assertFalse(all(x["passed"] for x in measure_turned_part(wrong,items[1])))
        finally:App.closeDocument(opened.Name)


if __name__=="__main__":unittest.main()
