"""Synthetic DXFs exercise navigation, engineering candidates and cache invalidation."""
import json
import math
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import frame_agent_evidence as evidence


def drawing(path,label="Ø8*1T"):
    pairs=[]
    def entity(name,*attrs):
        pairs.extend([(0,name),*attrs])
    entity("SECTION",(2,"HEADER"),(9,"$ACADVER"),(1,"AC1032"),(9,"$INSUNITS"),(70,4))
    entity("ENDSEC")
    entity("SECTION",(2,"BLOCKS"))
    entity("BLOCK",(2,"DETAIL"),(10,0),(20,0))
    for handle,y,linetype in (("A",0,"CONTINUOUS"),("B",8,"CONTINUOUS"),("C",4,"CENTER")):
        entity("LINE",(5,handle),(6,linetype),(10,0),(20,y),(11,40),(21,y))
    for handle,r in (("D",3),("E",5)):
        entity("CIRCLE",(5,handle),(10,7),(20,13),(40,r))
    entity("TEXT",(5,"F"),(10,20),(20,6),(1,label))
    entity("ENDBLK")
    entity("ENDSEC")
    entity("SECTION",(2,"ENTITIES"))
    for handle,x,scale in (("10",50,1),("11",200,1),("12",350,2)):
        entity("INSERT",(5,handle),(2,"DETAIL"),(10,x),(20,0),(41,scale))
    entity("ENDSEC")
    entity("EOF")
    path.write_text("".join(f"{k}\n{v}\n" for k,v in pairs),encoding="utf-8")


def dimension_sheet(path, with_spline=False):
    """Two placements of one detail, with a third detail crossing only the first."""
    records = []

    def entity(kind, *attrs):
        records.extend([(0, kind), *attrs])

    entity("SECTION", (2, "HEADER"), (9, "$INSUNITS"), (70, 4))
    entity("ENDSEC")
    entity("SECTION", (2, "BLOCKS"))
    entity("BLOCK", (2, "PLATE"), (10, 0), (20, 0))
    entity("DIMENSION", (5, "DD"), (70, 1), (42, 30), (10, 30), (20, 8),
           (13, 0), (23, 0), (14, 30), (24, 0))
    entity("LINE", (5, "A1"), (10, 0), (20, -4), (11, 0), (21, 4))
    entity("LINE", (5, "A2"), (10, 30), (20, -4), (11, 30), (21, 4))
    # Its infinite supporting line hits the second extension point. The finite edge stops short.
    entity("LINE", (5, "AE"), (10, 30), (20, 0.4), (11, 30), (21, 3))
    entity("DIMENSION", (5, "DF"), (70, 1), (42, 10), (10, 20), (20, 9),
           (13, 10), (23, 0), (14, 20), (24, 0))
    entity("CIRCLE", (5, "C2"), (10, 10), (20, 0), (40, 2))
    if with_spline:
        # Control hull covers the first extension point of DD. No point-on-curve
        # inference may be drawn from this hull or its controls.
        entity("SPLINE", (5, "B7"), (70, 0), (71, 2), (72, 6), (73, 3),
               (40, 0), (40, 0), (40, 0), (40, 1), (40, 1), (40, 1),
               (10, -2), (20, -1), (10, -1), (20, 3), (10, 1), (20, 2))
    entity("ENDBLK")
    entity("BLOCK", (2, "ADJACENT"), (10, 0), (20, 0))
    entity("LINE", (5, "F1"), (10, 30), (20, 0), (11, 32), (21, 2))
    entity("ENDBLK")
    entity("ENDSEC")
    entity("SECTION", (2, "ENTITIES"))
    entity("INSERT", (5, "21"), (2, "PLATE"), (10, 140), (20, -50), (50, 90))
    entity("INSERT", (5, "22"), (2, "PLATE"), (10, -70), (20, 15), (50, 180))
    entity("INSERT", (5, "23"), (2, "ADJACENT"), (10, 140), (20, -50), (50, 90))
    entity("ENDSEC")
    entity("EOF")
    path.write_text("".join(f"{k}\n{v}\n" for k, v in records), encoding="ascii")


def point_sheet(path):
    """A rotated part touches another projection; two side faces stop at its cap."""
    records = []

    def entity(kind, *attrs):
        records.extend([(0, kind), *attrs])

    entity("SECTION", (2, "HEADER"), (9, "$INSUNITS"), (70, 4))
    entity("ENDSEC")
    entity("SECTION", (2, "BLOCKS"))
    entity("BLOCK", (2, "PART"), (10, 0), (20, 0))
    for h, x1, y1, x2, y2 in (("1A", 0, 0, 20, 0), ("2B", 0, -7, 0, 0),
                               ("3C", 20, -7, 20, 0)):
        entity("LINE", (5, h), (10, x1), (20, y1), (11, x2), (21, y2))
    entity("ARC", (5, "4D"), (10, 0), (20, 0), (40, 9), (50, 0), (51, 180))
    entity("ENDBLK")
    entity("ENDSEC")
    entity("SECTION", (2, "ENTITIES"))
    entity("INSERT", (5, "A0"), (2, "PART"), (10, 100), (20, -30), (50, 90))
    entity("INSERT", (5, "B0"), (2, "PART"), (10, 320), (20, -30), (50, 180))
    entity("POINT", (5, "6F"), (10, 100.04), (20, -29.96))
    entity("POINT", (5, "71"), (10, 91), (20, -30))
    entity("POINT", (5, "72"), (10, 100), (20, -30))
    entity("POINT", (5, "91"), (10, 200), (20, 0))
    entity("POINT", (5, "92"), (10, 200.05), (20, 0))
    entity("POINT", (5, "93"), (10, 200.0500001), (20, 0))
    entity("ENDSEC")
    entity("EOF")
    path.write_text("".join(f"{k}\n{v}\n" for k, v in records), encoding="ascii")


def mcp_survey(source, folder, query):
    """Call the production, source-bound stdio entry point and return its evidence."""
    context = folder / "context.json"
    temp_root = str(folder.resolve())
    if sys.platform == "win32" and not temp_root.startswith("\\\\?\\"):
        # An application-container temp directory can exceed MAX_PATH once the MCP
        # appends a source digest and receipt filename. Give Win32 the full path.
        temp_root = ("\\\\?\\UNC\\" + temp_root[2:] if temp_root.startswith("\\\\") else "\\\\?\\" + temp_root)
    messages = [("initialize", {"protocolVersion": "2025-11-25"}), ("tools/list", {}),
                ("tools/call", {"name": "survey_drawing", "arguments": query})]
    requests = [dict(jsonrpc="2.0", id=i, method=method, params=params)
                for i, (method, params) in enumerate(messages, 1)]
    with tempfile.TemporaryDirectory(dir=temp_root) as output:
        context.write_text(json.dumps({"source": str(source), "output_dir": output}), encoding="utf-8")
        run = subprocess.run([sys.executable, "-X", "utf8", str(Path(evidence.__file__).with_name("frame_mcp.py")),
                              str(context)], input="".join(json.dumps(row)+"\n" for row in requests),
                             text=True, encoding="utf-8", capture_output=True, timeout=60, check=True)
    _, catalog, answer = [json.loads(line)["result"] for line in run.stdout.splitlines()]
    survey = next(t for t in catalog["tools"] if t["name"] == "survey_drawing")
    assert "point_relations" in survey["inputSchema"]["properties"]["mode"]["enum"]
    assert not answer.get("isError"), answer
    return json.loads(answer["content"][0]["text"])["evidence"]


class EvidenceTest(unittest.TestCase):
    def test_dimension_and_projector_styles_are_not_material_edges(self):
        for layer in ('DIMENSIONS','尺寸','投影线','construction'):
            self.assertEqual(evidence._edge_style({'type':'LINE','effective_layer':layer}), 'annotation')
        self.assertEqual(evidence._edge_style({'type':'LINE','effective_layer':'0',
                         'insert_path':[{'block':'DIMENSION'}]}), 'annotation')
        self.assertEqual(evidence._edge_style({'type':'LINE','effective_linetype':'CENTER'}), 'axis')
        self.assertEqual(evidence._edge_style({'type':'LINE','effective_linetype':'CONTINUOUS'}), 'edge')

    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name)/"source.dxf"
        drawing(self.path)

    def survey(self,**params):
        return evidence.sketch_evidence(self.path,params)

    def test_point_relations_distinguish_projection_alignment_and_edge_end_contact(self):
        point_sheet(self.path)
        refs = [{"handle": h, "point": point, "occurrence": placement} for h, point, placement in (
            ("1A", "start", 0), ("2B", "end", 0), ("1A", "end", 0), ("3C", "end", 0),
            ("1A", "start", 1), ("1A", "end", 1))]
        result = mcp_survey(self.path, Path(self.temp.name), {
            "mode": "point_relations", "points": refs, "tolerance": .05})
        self.assertEqual([p["xy"] for p in result["points"]],
                         [[100, -30], [100, -30], [100, -10], [100, -10], [320, -30], [300, -30]])
        self.assertEqual([result["points"][i]["insert_path"][-1]["handle"] for i in (0, 4)], ["A0", "B0"])
        pairs = {(p["first"], p["second"]): p for p in result["pairs"]}
        self.assertEqual(len(pairs), 15)
        for pair in ((0, 1), (2, 3)):
            self.assertTrue(pairs[pair]["coincident"])
            self.assertAlmostEqual(pairs[pair]["distance"], 0)
        same_height = pairs[0, 4]
        self.assertEqual((same_height["same_x"], same_height["same_y"], same_height["coincident"]),
                         (False, True, False))
        self.assertEqual((same_height["dx"], same_height["dy"], same_height["distance"]), (220, 0, 220))
        self.assertEqual((pairs[4, 5]["dx"], pairs[4, 5]["dy"]), (-20, 0))
        self.assertEqual((pairs[0, 2]["same_x"], pairs[0, 2]["same_y"]), (True, False))
        with self.assertRaises(ValueError):
            self.survey(mode="point_relations", points=[{"handle":"1A", "point":"start"}, refs[2]])

    def test_point_relations_use_arc_geometry_and_euclidean_tolerance(self):
        point_sheet(self.path)
        points = [{"handle":"4D", "point":"mid", "occurrence":0},
                  {"handle":"71", "point":"anchor"}, {"handle":"72", "point":"anchor"},
                  {"handle":"6F", "point":"anchor"}, {"handle":"1A", "point":"start", "occurrence":0}]
        result = self.survey(mode="point_relations", points=points, tolerance=.05)
        pairs = {(p["first"], p["second"]): p for p in result["pairs"]}
        self.assertTrue(pairs[0, 1]["coincident"])
        self.assertAlmostEqual(pairs[0, 2]["distance"], 9, places=5)
        diagonal = pairs[2, 3]
        self.assertTrue(diagonal["same_x"] and diagonal["same_y"])
        self.assertFalse(diagonal["coincident"])
        self.assertAlmostEqual(diagonal["distance"], math.hypot(.04, .04))
        self.assertTrue(pairs[2, 4]["coincident"])  # Same XY across two independent placements.
        self.assertEqual(result["points"][2]["insert_path"], [])
        self.assertEqual(result["points"][4]["insert_path"][-1]["handle"], "A0")

    def test_point_relations_include_exact_tolerance_but_reject_next_drawing_coordinate(self):
        point_sheet(self.path)
        refs = [{"handle": h, "point": "anchor"} for h in ("91", "92", "93")]
        result = self.survey(mode="point_relations", points=refs, tolerance=.05)
        pairs = {(p["first"], p["second"]): p for p in result["pairs"]}
        at_boundary, outside = pairs[0, 1], pairs[0, 2]
        self.assertTrue(at_boundary["same_x"] and at_boundary["coincident"])
        self.assertFalse(outside["same_x"] or outside["coincident"])

    def test_dimension_targets_near_spline_hull_do_not_claim_unique_contact(self):
        dimension_sheet(self.path, with_spline=True)
        first, last = self.survey(mode="dimension_targets", handles=["DD"], occurrence=1)["items"]
        self.assertEqual(first["status"], "partial")
        self.assertFalse(first["complete_search"])
        self.assertEqual([row["handle"] for row in first["candidates"]], ["A1"])
        self.assertEqual(first["incomplete_reasons"], ["spline_envelope_only"])
        self.assertEqual(first["untested_curves"]["items"][0]["handle"], "B7")
        self.assertEqual(last["status"], "single_candidate")
        self.assertTrue(last["complete_search"])

    def test_same_file_read_once_and_changed_source_seen(self):
        with patch.object(evidence,"query_geometry",wraps=evidence.query_geometry) as reader:
            self.survey(mode="overview")
            self.survey(mode="geometry",limit=2)
            self.survey(mode="features",feature="parallel_edges")
            self.survey(mode="features",feature="callouts")
            self.assertEqual(reader.call_count,1)
            original_stat=self.path.stat()
            drawing(self.path,"Ø9*1T")
            self.assertEqual(self.path.stat().st_size, original_stat.st_size)
            with patch.object(Path, "stat", return_value=original_stat):
                self.assertIn("Ø9", self.survey(mode="features",feature="callouts")["items"][0]["text"])
            self.assertEqual(reader.call_count,2)

    def test_candidates_and_region(self):
        group=self.survey(mode="features",feature="concentric")
        self.assertEqual(group["matched"],2)
        self.assertEqual(group["items"][0]["diameters"],[6,10])
        self.assertEqual(group["items"][1]["occurrences"],[1,1])
        self.assertEqual(self.survey(mode="features",feature="concentric",handles=["12"])["matched"],0)
        pairs=self.survey(mode="features",feature="parallel_edges",handles=["11"])
        pair,=pairs["items"]
        self.assertEqual(pair["handles"],["A","B"])
        self.assertEqual(pair["gap"],8)
        self.assertEqual(pair["axis_xy"],[[200,4],[240,4]])
        self.assertEqual(pair["axis_ref"],{"handle":"C","occurrence":1})
        near=self.survey(mode="features",feature="parallel_edges",near=[220,4],radius=.01,near_on="geometry")
        self.assertEqual(near["matched"],1)
        self.assertEqual(near["items"][0]["distance"],0)
        self.assertEqual(self.survey(mode="features",feature="parallel_edges",bounds=[0,100,20,120])["matched"],0)

    def test_pagination_and_original_precision(self):
        first=self.survey(mode="features",feature="callouts",limit=1)
        rest=self.survey(mode="features",feature="callouts",limit=2,offset=first["next_offset"])
        self.assertIsNone(rest["next_offset"])
        self.assertEqual([r["occurrence"] for r in first["items"]+rest["items"]],[0,1,2])
        self.assertEqual(first["items"][0]["near_axes"][0]["handle"],"C")
        detailed=self.survey(mode="geometry",handles=["A"],format="full")
        detailed["items"][0]["start_xy"][0]=999
        self.assertEqual(self.survey(mode="geometry",handles=["A"])["items"][0]["start_xy"],[50,0])

    def test_dimension_targets_measure_placed_bounded_edges(self):
        dimension_sheet(self.path)
        with self.assertRaises(ValueError):
            self.survey(mode="dimension_targets", handles=["DD"])
        for occurrence, first_xy, last_xy in ((0, [140, -50], [140, -20]),
                                               (1, [-70, 15], [-100, 15])):
            with self.subTest(occurrence=occurrence):
                result = self.survey(mode="dimension_targets", handles=["DD"],
                                     occurrence=occurrence, tolerance=0.05)
                first, last = result["items"]
                self.assertEqual((first["xy"], last["xy"]), (first_xy, last_xy))
                self.assertEqual(first["status"], "single_candidate")
                wall, = first["candidates"]
                self.assertEqual((wall["handle"], wall["occurrence"], wall["relation"]),
                                 ("A1", occurrence, "midpoint"))
                self.assertAlmostEqual(wall["distance"], 0)
                targets = {c["handle"]: c for c in last["candidates"]}
                self.assertEqual((targets["A2"]["occurrence"], targets["A2"]["placement"]),
                                 (occurrence, "same"))
                if occurrence == 0:
                    self.assertEqual(last["status"], "ambiguous")
                    self.assertEqual(set(targets), {"A2", "F1"})
                    self.assertEqual((targets["F1"]["relation"], targets["F1"]["placement"]),
                                     ("start", "different"))
                else:
                    self.assertEqual(last["status"], "single_candidate")
                    self.assertEqual(set(targets), {"A2"})

    def test_dimension_targets_circle_center_and_empty_witness(self):
        dimension_sheet(self.path)
        first, last = self.survey(mode="dimension_targets", handles=["DF"],
                                  occurrence=1)["items"]
        circle, = first["candidates"]
        self.assertEqual((circle["handle"], circle["occurrence"], circle["relation"]),
                         ("C2", 1, "center"))
        self.assertEqual(last["status"], "no_match")
        self.assertEqual(last["candidates"], [])


if __name__=="__main__":
    unittest.main()
