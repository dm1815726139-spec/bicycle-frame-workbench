"""Read-only drawing evidence and geometric candidates for model-authored interpretations."""
from bisect import bisect_left
from collections import Counter, OrderedDict, defaultdict
from copy import deepcopy
import hashlib
import math
from pathlib import Path
import re
from threading import RLock

from frame_drawing_evidence import _display, _number, _xy, query_geometry
from frame_drawing_guide import POINT_SCHEMA
from frame_units import CAD_UNITS


SURVEY_SCHEMA = {
    "mode": {"type": "string", "enum": ["overview", "annotations", "blocks", "views", "geometry","features","dimension_targets","point_relations","trace_outline"],
             "description": "overview=spatial grid; features=CAD candidates; annotations=text/dimensions; dimension_targets=find edges at a dimension's origins; point_relations=measure differences between referenced WCS points; trace_outline=check selected source curves for closure."},
    "occurrence": {"type":"integer","minimum":0,"description":"dimension_targets: zero-based instance of a repeated dimension handle as shown by annotations."},
    "tolerance": {"type":"number","exclusiveMinimum":0,"description":"dimension_targets / point_relations: contact tolerance in drawing units. Default 0.05 mm equivalent, maximum 0.5 mm for recognized units. Otherwise default 0.000001 and maximum 0.5 in native units."},
    "points":{"type":"array","minItems":2,"maxItems":6,"items":POINT_SCHEMA,
              "description":"point_relations only. Select 2–6 placed points to check all pairs. Each result reports signed dx, dy, Euclidean distance and whether they coincide in the drawing plane. Give occurrence for repeated handles."},
    "outline":{"type":"array","minItems":1,"maxItems":32,
               "items":{"type":"string","pattern":"^[0-9A-Fa-f]{1,32}(@[0-9]+)?$"},
               "description":"trace_outline only. Select source edges by handle, or handle@occurrence for a placed instance. A polyline reference selects the whole placed polyline."},
    "feature": {"type":"string","enum":["callouts","centerlines","parallel_edges","concentric","paired_edges"],
                "description":"For features: engineering labels and nearby axes; marked axes; paired parallel edges/arcs with common center path; concentric circles with measured diameters."},
    "format":{"type":"string","enum":["compact","full"],"description":"Compact (default) rounds displayed WCS geometry to at most 0.001 native units; use full for full precision and entity metadata."},
    "bounds": {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 4,
               "description": "Drawing-world XY selection rectangle [xmin,ymin,xmax,ymax]. Entity envelopes intersect it. Can be reused to zoom a cell."},
    "near": {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 2,
             "description": "Drawing-world [x,y] proximity search. Supply radius; nearest items come first."},
    "radius": {"type": "number", "minimum": 0, "description": "Proximity search radius in native drawing units."},
    "near_on": {"type": "string","enum":["either","geometry","snap"],
                "description": "either (default) includes curve distance and source snap points; geometry uses the curve; snap uses entity endpoints, centers and annotation reference points."},
    "handles": {"type": "array", "items": {"type": "string"}, "maxItems": 32,
                "description": "Source entity or enclosing INSERT handles. An INSERT selects descendants."},
    "kind": {"type": "string", "description": "DXF entity type, e.g. DIMENSION, MTEXT, LINE, ARC or CIRCLE."},
    "text": {"type": "string", "description": "Case-insensitive substring in visible text, including dimension labels or block names."},
    "layer": {"type": "string", "description": "Effective DXF layer (exact name, case-insensitive)."},
    "linetype": {"type": "string", "description": "Effective DXF linetype substring; obtain actual names from overview."},
    "offset": {"type": "integer", "minimum": 0, "description": "Zero-based page offset."},
    "limit": {"type": "integer", "minimum": 1, "maximum": 32, "description": "Items per page; default 12."},
}

_ANNOTATIONS = {"DIMENSION", "ARC_DIMENSION", "TEXT", "MTEXT"}
_ANNOTATION_STYLE = re.compile(
    r"图框|圖框|标题|標題|尺寸|标注|標註|投影线|投影線|构造线|構造線|"
    r"defpoints|title.?block|\bborder\b|\bhatch\b|construction|annotation|leader|"
    r"(?:^|[ _-])(?:dim(?:ension)?s?|notes?|projectors?)(?:$|[ _-])", re.I)

_snapshots=OrderedDict()
_snapshot_lock=RLock()


def _file_key(path):
    # An in-place edit can preserve size, file identity and even the last-write timestamp.
    with path.open("rb") as stream:
        return str(path), hashlib.file_digest(stream, "sha256").digest()


def _snapshot(dxf_path):
    path=Path(dxf_path).resolve()
    key=_file_key(path)
    with _snapshot_lock:
        cached=_snapshots.get(key)
        if cached is not None:
            _snapshots.move_to_end(key)
            return cached
    rows=[]
    scan=query_geometry(path,limit=1,_observe=rows.append)
    occurrences=Counter()
    for row in rows:
        handle=row["handle"]
        row["occurrence"]=occurrences[handle]
        occurrences[handle]+=1
    result=(scan,rows,occurrences,{})
    if _file_key(path)!=key:
        raise ValueError("Source drawing changed during the survey; repeat the query.")
    # Keep ordinary drawings resident for this tool session. Very large drawings
    # can still be queried, without retaining a second large in-memory document.
    if len(rows)<=16000:
        with _snapshot_lock:
            _snapshots[key]=result
            while len(_snapshots)>2:
                _snapshots.popitem(last=False)
    return result


def drawing_snapshot(dxf_path):
    """Shared read-only (reader metadata, placed primitive rows). occurrence is zero-based."""
    scan,rows,_,_=_snapshot(dxf_path)
    return scan,rows


def _union(a, b):
    return [*b] if a is None else [min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3])]


def _overlap(a, b):
    return a[2] >= b[0] and a[3] >= b[1] and a[0] <= b[2] and a[1] <= b[3]


def _rect_distance(p, bb):
    return math.hypot(max(bb[0]-p[0], 0, p[0]-bb[2]), max(bb[1]-p[1], 0, p[1]-bb[3]))


def _distance(p, row):
    if row.get("geometry_kind")=="full_circles":
        radial=math.dist(p,row["center_xy"])
        return min(abs(radial-d/2) for d in row["diameters"]),"circle_edges"
    if "axis_xy" in row:
        if "axis_angle_rad" in row:
            c=row["center_xy"]
            radius=row["axis_radius"]
            start,end=row["axis_angle_rad"]
            angle=math.atan2(p[1]-c[1],p[0]-c[0])
            if (angle-start)%math.tau<=end-start:
                return abs(math.dist(p,c)-radius),"paired_arc_midline"
            return min(math.dist(p,pt) for pt in (row["axis_xy"][0],row["axis_xy"][-1])),"paired_arc_midline"
        return _distance(p,{"start_xy":row["axis_xy"][0],"end_xy":row["axis_xy"][-1]})[0],"paired_line_midline"
    if "center_xy" in row and "cos_axis_xy" in row:
        c, u, v = row["center_xy"], row["cos_axis_xy"], row["sin_axis_xy"]
        start, sweep = row["start_parameter_rad"], row["sweep_rad"]
        def dist(t):
            co, si = math.cos(t), math.sin(t)
            return math.hypot(c[0]+u[0]*co+v[0]*si-p[0], c[1]+u[1]*co+v[1]*si-p[1])
        ru,rv=math.hypot(*u),math.hypot(*v)
        if ru>0 and abs(ru-rv)<1e-7 and abs(u[0]*v[0]+u[1]*v[1])<1e-7*ru:
            dx,dy=p[0]-c[0],p[1]-c[1]
            angle=math.atan2(dx*v[0]+dy*v[1],dx*u[0]+dy*u[1])
            if (angle-start)%math.tau<=sweep+1e-9:
                return abs(math.hypot(dx,dy)-ru),"curve"
            return min(dist(start),dist(start+sweep)),"curve"
        # Bracket every sampled local minimum on the arc, then refine the distance.
        n = max(4, math.ceil(abs(sweep)*12))
        step = sweep/n
        values = [dist(start+i*step) for i in range(n+1)]
        best = min(values)
        for i in range(n+1):
            if values[i]<=values[max(0,i-1)] and values[i]<=values[min(n,i+1)]:
                lo, hi = start+max(0,i-1)*step, start+min(i+1,n)*step
                for _ in range(45):
                    a, b = (2*lo+hi)/3, (lo+2*hi)/3
                    if dist(a)<=dist(b):
                        hi=b
                    else:
                        lo=a
                best=min(best,dist((lo+hi)/2))
        return best, "parametric_curve_estimate"
    if "start_xy" in row and "end_xy" in row:
        a, b = row["start_xy"], row["end_xy"]
        dx, dy = b[0]-a[0], b[1]-a[1]
        t = max(0,min(1, ((p[0]-a[0])*dx+(p[1]-a[1])*dy)/max(dx*dx+dy*dy,1e-24)))
        return math.hypot(a[0]+t*dx-p[0],a[1]+t*dy-p[1]), "segment"
    if "anchor_xy" in row:
        points=[row["anchor_xy"],*row.get("extension_points_xy",[])]
        if "text_midpoint_xy" in row:
            points.append(row["text_midpoint_xy"])
        return min(math.dist(p,q) for q in points), "reference_points"
    return _rect_distance(p,row["bounds_xy"]), row.get("bounds_kind","envelope")


def _near_distance(p, row, near_on):
    snap=[(math.dist(p,row[k]),k) for k in ("center_xy","start_xy","end_xy","anchor_xy","text_midpoint_xy") if k in row]
    snap.extend((math.dist(p,q),"extension_point") for q in row.get("extension_points_xy",[]))
    snap.extend((math.dist(p,q),"axis_point") for q in row.get("axis_xy",[]))
    if near_on=="snap":
        return min(snap,default=(math.inf,"no_snap_points"))
    geometry=_distance(p,row)
    return min([geometry,*snap]) if near_on=="either" else geometry


def _dimension_contact(point, row, tolerance):
    """Compare to a finite drawn edge, or to an explicit snap point on that entity."""
    if "cos_axis_xy" in row:
        is_closed=row["sweep_rad"]>=math.tau-1e-8
        anchors=({"center":row["center_xy"]} if is_closed else
                 {"start":row["start_xy"],"end":row["end_xy"]})
        edge_relation="curve"
    else:
        start,end=row["start_xy"],row["end_xy"]
        anchors={"start":start,"end":end,"midpoint":[(a+b)/2 for a,b in zip(start,end)]}
        edge_relation="segment"
    edge_distance,_=_distance(point,row)
    snap_distance,snap_name=min((math.dist(point,xy),name) for name,xy in anchors.items())
    if snap_distance<=tolerance:
        return snap_name,snap_distance,edge_distance
    if edge_distance<=tolerance:
        return edge_relation,edge_distance,edge_distance
    return None


def _dimension_ref(row):
    return {"handle":row["handle"],"occurrence":row["occurrence"],"type":row["type"],
            "insert_path":[{"handle":h,"row":r,"column":c} for h,r,c in _edge_scope(row)]}


def _extension_targets(point, dimension, rows, tolerance, complete):
    candidates=[]
    hull_refs=[]
    incomplete_reasons=[] if complete else ["source_scan_truncated"]
    hull_count=0
    count=examined=0
    scope=_edge_scope(dimension)
    for row in rows:
        if _rect_distance(point,row["bounds_xy"])>tolerance:
            continue
        if "start_xy" not in row:
            if row.get("bounds_kind")=="conservative_control_hull":
                hull_count+=1
                if len(hull_refs)<4:
                    hull_refs.append(_dimension_ref(row))
            continue
        # Limit expensive curve-distance work in abnormally dense overlays.
        if examined>=1024:
            incomplete_reasons.append("local_edge_limit")
            break
        examined+=1
        match=_dimension_contact(point,row,tolerance)
        if match is None:
            continue
        relation,distance,edge_distance=match
        count+=1
        same=_edge_scope(row)==scope
        rank=(distance,not same,relation in ("segment","curve"),row["handle"],row["occurrence"])
        if len(candidates)==8 and rank>=candidates[-1][0]:
            continue
        entry={**_dimension_ref(row),"placement":"same" if same else "different",
               "relation":relation,"distance":distance,"edge_distance":edge_distance,
               "start_xy":row["start_xy"],"end_xy":row["end_xy"],
               "line_role":_edge_style(row),"linetype":row["effective_linetype"],"layer":row["effective_layer"]}
        if "cos_axis_xy" in row:
            entry.update(center_xy=row["center_xy"],sweep_rad=row["sweep_rad"])
        if "segment_index" in row:
            entry["segment_index"]=row["segment_index"]
        candidates.append((rank,entry))
        candidates.sort(key=lambda item:item[0])
        del candidates[8:]
    if hull_count:
        incomplete_reasons.append("spline_envelope_only")
    status=("partial" if incomplete_reasons else "no_match" if count==0 else
            "single_candidate" if count==1 else "ambiguous")
    result={"xy":point,"status":status,"candidate_count":count,"complete_search":not incomplete_reasons,
            "candidates":[entry for _,entry in candidates]}
    if incomplete_reasons:
        result["incomplete_reasons"]=incomplete_reasons
    if hull_count:
        result["untested_curves"]={"count_seen":hull_count,"items":hull_refs,
                                   "reason":"界点靠近这些样条的控制点包围框。实际曲线距离尚未量得，不能确认接触或排除。"}
    return result


def _dimension_targets(scan, rows, args):
    allowed={"mode","handles","occurrence","tolerance"}
    if set(args)-allowed or len(args.get("handles",[]))!=1:
        raise ValueError("dimension_targets 需传一个 DIMENSION 句柄，只可另传 occurrence、tolerance；先用 annotations 寻找标注。")
    handle=args["handles"][0].upper()
    dims=[r for r in rows if r["handle"].upper()==handle and r["type"] in ("DIMENSION","ARC_DIMENSION")]
    if not dims:
        raise ValueError("未找到该尺寸句柄；请先用 annotations 核对原图。")
    if len(dims)>1 and "occurrence" not in args:
        raise ValueError(f"该尺寸在图上放置 {len(dims)} 次，须由 annotations 确认 occurrence 后重查。")
    occurrence=args.get("occurrence",dims[0]["occurrence"])
    if type(occurrence) is not int or occurrence<0:
        raise ValueError("occurrence 须为从零开始的非负整数。")
    dim=next((r for r in dims if r["occurrence"]==occurrence),None)
    if dim is None:
        raise ValueError("该 occurrence 没有对应的尺寸实例。")
    from frame_point_relations import contact_tolerance
    tolerance=contact_tolerance(scan,args)
    answer={"mode":"dimension_targets","status":scan["status"],"drawing_units":scan["units"],
            "dimension":{**_dimension_ref(dim),"dimension_type":dim["dimension_type"],"text":_caption(dim)},
            "tolerance":tolerance,"items":[],"skipped":scan["skipped"],
            "scope":"只比较图面 WCS 的有限线段、圆弧、椭圆及完整圆或椭圆中心。distance 是到所列吸附点或边的距离，edge_distance 是到边的距离。"
                    "同一放置链不证明属于同一零件或视图；重叠投影、中心线和虚线也可能出现。候选最多列八个，候选数按支持的图元计。"}
    if dim["dimension_type"] not in ("aligned","linear") or len(dim["extension_points_xy"])!=2:
        answer.update(status="unavailable",reason="只支持具有两个原始尺寸界点的线性或对齐标注。")
        return answer
    for i,point in enumerate(dim["extension_points_xy"],1):
        matches=_extension_targets(point,dim,rows,tolerance,scan["complete_scan"])
        answer["items"].append({"point":f"extension{i}",**matches})
    return answer


def _readable(text):
    text=re.sub(r"\\[fFcChH][^;{}]*;", "", text).replace("{","").replace("}","")
    text=re.sub(r"%%c","Ø",text,flags=re.I)
    text=re.sub(r"%%p","±",text,flags=re.I)
    return re.sub(r"%%d","°",text,flags=re.I).replace("\\P"," ").strip()


def _caption(row):
    if "text_excerpt" in row:
        return _readable(row["text_excerpt"])
    if "measurement_in_definition" in row:
        value=row["measurement_in_definition"]
        number="" if value is None else f"{value:g}"
        return _readable(row["label_override"] or "<>").replace("<>",number)
    return row.get("block",row.get("name",""))


def _view_record(rec, encoding):
    center=_xy(rec)
    target=[_number(rec.get(i,0)) for i in (12,22,32)]
    direction=[_number(rec.get(i,1 if i==31 else 0)) for i in (11,21,31)]
    width,height,twist=(_number(rec.get(i,0)) for i in (41,40,50))
    out={"handle":_display(rec.get(5,b""),encoding),"type":"VIEW","name":_display(rec.get(2,b""),encoding),
         "center_dcs":center,"target_wcs":target,"direction_wcs":direction,"width":width,
         "height":height,"twist_deg":twist,"bounds_xy":None}
    if (center and all(p is not None for p in [*target,*direction,width,height,twist]) and width>0 and height>0
            and direction[:2]==[0,0] and direction[2]>0 and abs(twist%360)<1e-8):
        x,y=center[0]+target[0],center[1]+target[1]
        out["bounds_xy"]=[x-width/2,y-height/2,x+width/2,y+height/2]
    return out


def _grid(points, region):
    if not points or not region:
        return []
    left,bottom,right,top=region
    width,height=max(right-left,1e-8),max(top-bottom,1e-8)
    cells={}
    for x,y,kind,handle in points:
        col=min(3,max(0,math.floor(4*(x-left)/width)))
        row=min(2,max(0,math.floor(3*(y-bottom)/height)))
        key=(col,row)
        if key not in cells:
            cells[key]={"bounds_xy":[round(v,6) for v in
                        (left+width*col/4,bottom+height*row/3,left+width*(col+1)/4,bottom+height*(row+1)/3)],
                        "primitive_count":0,"annotation_count":0,"example_handles":[]}
        cell=cells[key]
        cell["primitive_count"]+=1
        cell["annotation_count"]+=kind in _ANNOTATIONS
        if len(cell["example_handles"])<3 and handle not in cell["example_handles"]:
            cell["example_handles"].append(handle)
    return [cells[key] for key in sorted(cells,key=lambda k:(-k[1],k[0]))]


def _marked_axis(row):
    return (row["type"] in ("LINE","ARC","LWPOLYLINE","POLYLINE") and "start_xy" in row and
            _edge_style(row)=="axis")


_NOTE_AXES=r"(\d+(?:\.\d+)?)\s*[*x×]\s*(\d+(?:\.\d+)?)"
_BLANK_AXES=re.compile(r"[ØΦφ⌀]\s*\d+(?:\.\d+)?\s*[（(]\s*"+_NOTE_AXES+r"\s*[）)]",re.I)
_LABELED_AXES=re.compile(r"(?:(?<![A-Z])(?:OVAL|OVER|ELLIPSE|RECT(?:ANGULAR)?)|椭圆|橢圓|矩形|方管|扁管|压扁|壓扁|成[型形](?:后|後)?|成品截面)"
                         r"\s*[:：]?\s*[（(]?\s*"+_NOTE_AXES,re.I)


def section_extent_pairs(text):
    """Literal paired extents in section notes, in printed order. No width/height assignment."""
    matches=[tuple(map(float,m.groups())) for pattern in (_BLANK_AXES,_LABELED_AXES) for m in pattern.finditer(text)]
    return list(dict.fromkeys(matches))


_SINGLE_DIAMETER_TUPLE=re.compile(r"[ØΦφ⌀]\s*(\d+(?:\.\d+)?)\s*[*×x]\s*(\d+(?:\.\d+)?)"
                                  r"\s*[*×x]\s*(<>|\d+(?:\.\d+)?)",re.I)


def dimensioned_diameter_tuple(row,text):
    """A single diameter glyph needs independent axial dimension geometry."""
    match=_SINGLE_DIAMETER_TUPLE.fullmatch(text.strip())
    ends=row.get("extension_points_xy",[])
    if not match or row.get("dimension_type") not in ("aligned","linear","rotated") or len(ends)!=2:
        return None
    length=math.dist(*ends)
    stated=length if match[3]=="<>" else float(match[3])
    measured=row.get("measurement_in_definition")
    if length>0 and math.isclose(length,stated,rel_tol=.001) and (
            measured is None or math.isclose(length,measured,rel_tol=.001)):
        return match
    return None


def _callout_class(row,text):
    if re.search(r"[ØΦ⌀]\s*[\d.]+\s*[*x×]\s*[ØΦ⌀]",text,re.I) or dimensioned_diameter_tuple(row,text):
        return "diameter series"
    if re.search(r"[\d.]\s*[*x×]\s*[\d.]+\s*T\b",text,re.I):
        return "stock"
    if re.search("oval|椭圆|橢圓",text,re.I):
        return "oval"
    if section_extent_pairs(text):
        return "section extents"
    if re.search(r"[a-z]{1,8}\s*[:=]\s*[\d.]",text,re.I):
        return "named dimension"
    if re.search(r"[ØΦ⌀]|(?:^|\s)M\s*\d|铰孔|鉸孔|REAM",text,re.I):
        return "diameter or thread"
    if row["type"] in ("DIMENSION","ARC_DIMENSION"):
        return "dimension"
    return None


def _source_ref(row,repeats):
    ref={"handle":row["handle"]}
    if repeats[row["handle"]]>1:
        ref["occurrence"]=row["occurrence"]
    return ref


def _axis_length(row):
    if "cos_axis_xy" in row:
        return math.hypot(*row["cos_axis_xy"])*row["sweep_rad"]
    return math.dist(row["start_xy"],row["end_xy"])


def _annotation_and_axis_candidates(rows,repeats):
    labels=[]
    axes=[]
    extent=None
    for row in rows:
        if _marked_axis(row):
            axes.append(dict(row,source_type=row["type"],type="centerlines",span=_axis_length(row),near_callouts=[]))
            extent=_union(extent,row["bounds_xy"])
        elif row["type"] in _ANNOTATIONS:
            text=_caption(row)
            category=_callout_class(row,text)
            if category:
                labels.append(dict(row,source_type=row["type"],type="callouts",category=category,text=text,near_axes=[]))
    if extent and axes:
        step=max(math.dist(extent[:2],extent[2:])*.04,1e-8)
        # Only genuine stock labels are associated with nearby source axes. Named
        # dimensions retain their actual extension points instead of a guessed member.
        stock=[r for r in labels if r["category"] in ("stock","oval","section extents")]
        nearby={}
        for r in stock:
            x,y=r["anchor_xy"]
            nearby.setdefault((math.floor(x/step),math.floor(y/step)),[]).append(r)
        for axis in axes:
            bb=axis["bounds_xy"]
            left,bottom,right,top=(math.floor(v/step) for v in bb)
            def possible():
                for col in range(left-1,right+2):
                    for row in range(bottom-1,top+2):
                        yield from nearby.get((col,row),())
            for label in possible():
                p=label["anchor_xy"]
                if _rect_distance(p,bb)>step:
                    continue
                distance=_distance(p,axis)[0]
                if distance<=step:
                    axis["near_callouts"].append(dict(_source_ref(label,repeats),distance=distance,text=label["text"]))
                    label["near_axes"].append(dict(_source_ref(axis,repeats),distance=distance))
        for row in labels+axes:
            key="near_callouts" if row["type"]=="centerlines" else "near_axes"
            row[key]=sorted(row[key],key=lambda r:r["distance"])[:3]
    priorities=["diameter series","named dimension","stock","oval","section extents","diameter or thread","dimension"]
    labels.sort(key=lambda r:(priorities.index(r["category"]),-abs(r.get("measurement_in_definition") or 0)))
    axes.sort(key=lambda r:-r["span"])
    return labels,axes


def drawing_features(dxf_path,family):
    """Geometric or annotation candidates, from placed drawing entities in source units."""
    return _features_from_snapshot(_snapshot(dxf_path),family)


def _features_from_snapshot(snapshot,family):
    _,rows,repeats,features=snapshot
    if family=="paired_edges":
        family="parallel_edges"
    if family not in SURVEY_SCHEMA["feature"]["enum"]:
        raise ValueError("feature must be callouts, centerlines, parallel_edges (paired_edges), or concentric.")
    if family not in features:
        if family in ("callouts","centerlines"):
            features["callouts"],features["centerlines"]=_annotation_and_axis_candidates(rows,repeats)
        else:
            report={}
            features[family]=_geometry_candidates(rows,family,report)
            features.setdefault("reports",{})[family]=report
    return features[family]


_GEOMETRY_CANDIDATE_LIMITS = {"source_primitives":25000,"neighbor_probe":96,"pair_tests":250000,"results":3000}


def _candidate_bounds(rows):
    boxes=[r["bounds_xy"] for r in rows]
    return [min(b[0] for b in boxes),min(b[1] for b in boxes),
            max(b[2] for b in boxes),max(b[3] for b in boxes)]


def _edge_relation(family,kind,rows):
    result={"type":family,"geometry_kind":kind,"handles":[r["handle"] for r in rows],
            "occurrences":[r.get("occurrence",0) for r in rows],"bounds_xy":_candidate_bounds(rows)}
    if rows[0].get("insert_path"):
        result["insert_path"]=rows[0]["insert_path"]
    for key in ("effective_layer","effective_linetype"):
        values={r.get(key) for r in rows}
        if len(values)==1 and None not in values:
            result[key]=next(iter(values))
    return result


def _edge_style(row):
    styles=[row.get("effective_linetype",""),row.get("effective_layer","")]
    styles.extend(f"{node.get('block','')} {node.get('effective_layer','')}" for node in row.get("insert_path",[]))
    style=" ".join(styles).upper()
    if row.get("type") in _ANNOTATIONS or _ANNOTATION_STYLE.search(style):
        return "annotation"
    if any(s in style for s in ("CENTER","CENTRE","ISO04","中心")):
        return "axis"
    if any(s in style for s in ("DASH","HIDDEN","PHANTOM","虚线","虛線")):
        return "hidden"
    return "edge"


def _edge_scope(row):
    return tuple((i["handle"],i["row"],i["column"]) for i in row.get("insert_path",[]))


def _edge_round(row,tol):
    u,v=row["cos_axis_xy"],row["sin_axis_xy"]
    radius,other=math.hypot(*u),math.hypot(*v)
    if min(radius,other)<=tol or abs(radius-other)>max(tol,radius*1e-7):
        return None
    if abs(u[0]*v[0]+u[1]*v[1])>max(radius*tol,radius*other*1e-7):
        return None
    return (radius+other)/2


def _arc_intervals(row):
    cx,cy=row["center_xy"]
    x,y=row["start_xy"]
    angle=math.atan2(y-cy,x-cx)
    sweep=min(math.tau,abs(row["sweep_rad"]))
    u,v=row["cos_axis_xy"],row["sin_axis_xy"]
    if u[0]*v[1]-u[1]*v[0]<0:
        angle-=sweep
    start=angle%math.tau
    if start+sweep<=math.tau: return [(start,start+sweep)]
    return [(start,math.tau),(0,start+sweep-math.tau)]


def _arc_overlap(first,second):
    spans=sorted((max(a,c),min(b,d)) for a,b in _arc_intervals(first) for c,d in _arc_intervals(second)
                 if min(b,d)>max(a,c)+1e-9)
    if len(spans)>1 and spans[0][0]<1e-8 and spans[-1][1]>math.tau-1e-8:
        spans=[(spans[-1][0],math.tau+spans[0][1]),*spans[1:-1]]
    return max(spans,key=lambda t:t[1]-t[0],default=(0,0))


def _geometry_candidates(rows, family, report=None):
    """Return possible placed edge relationships. Bounds, radii and gaps use drawing units."""
    if family not in ("parallel_edges","concentric"):
        raise ValueError("Unknown geometry family.")
    limits=_GEOMETRY_CANDIDATE_LIMITS
    source=[g for g in rows if g.get("type") in ("LINE","ARC","CIRCLE","ELLIPSE","POLYLINE","LWPOLYLINE")
            and "start_xy" in g and "end_xy" in g]
    if report is not None:
        report.update(source_primitives=len(source),search_limited=False)
    if not source: return []
    limited=len(source)>limits["source_primitives"]
    source=source[:limits["source_primitives"]]
    order={id(row):i for i,row in enumerate(source)}
    # Tolerances follow the precision of placed endpoints, independent of drawing origin.
    box=_candidate_bounds(source)
    tol=max(1e-6,math.hypot(box[2]-box[0],box[3]-box[1])*1e-7)
    rings,orientation=defaultdict(list),defaultdict(list)
    step=math.pi/180
    for g in source:
        scope=_edge_scope(g)
        if "cos_axis_xy" in g:
            radius=_edge_round(g,tol)
            if radius is None: continue
            full=g["sweep_rad"]>=math.tau-1e-7
            if (family=="concentric")!=full: continue
            cx,cy=g["center_xy"]
            gx,gy=math.floor(2*cx/tol),math.floor(2*cy/tol)
            # A round entity may straddle a quantization-cell boundary. Assign to an
            # existing center only if the actual WCS separation passes the tolerance.
            key=next(((scope,i,j) for i in range(gx-2,gx+3) for j in range(gy-2,gy+3)
                      if (scope,i,j) in rings and math.dist(g["center_xy"],rings[scope,i,j][0][1]["center_xy"])<=tol),
                     (scope,gx,gy))
            rings[key].append((radius,g))
        elif family=="parallel_edges" and _edge_style(g)!="hidden":
            a,b=g["start_xy"],g["end_xy"]
            dx,dy=b[0]-a[0],b[1]-a[1]
            length=math.hypot(dx,dy)
            if length<=tol: continue
            ang=math.atan2(dy,dx)%math.pi
            orientation[scope,int(ang/step)%180].append((g,ang,length))
    results=[]
    trials=0
    def add(rank,row):
        results.append((rank,row))
    for group in rings.values():
        if family=="concentric":
            group=sorted((p for p in group if _edge_style(p[1])=="edge"),key=lambda p:p[0])
            if len(group)<2 or group[-1][0]-group[0][0]<=tol: continue
            base=_edge_relation(family,"full_circles",[g for r,g in group])
            base.update(center_xy=group[0][1]["center_xy"],diameters=[2*r for r,g in group])
            add((len(group),group[-1][0]),base)
            continue
        group=sorted(group,key=lambda p:p[0])
        for i,(r,g) in enumerate(group):
            if _edge_style(g)!="edge": continue
            upper=min(len(group),i+1+limits["neighbor_probe"])
            limited|=upper<len(group)
            for s,h in group[i+1:upper]:
                if trials>=limits["pair_tests"]: limited=True;break
                trials+=1
                if _edge_style(h)!="edge" or s-r<=tol: continue
                start,end=_arc_overlap(g,h)
                overlap=end-start
                if overlap < .5*min(abs(g["sweep_rad"]),abs(h["sweep_rad"])): continue
                mid=(r+s)/2
                if s-r>2*mid*overlap: continue
                center=g["center_xy"]
                arc=_edge_relation(family,"circular_arcs",[g,h])
                coverage=overlap/max(g["sweep_rad"],h["sweep_rad"])
                arc.update(center_xy=center,radii=[r,s],gap=s-r,axis_radius=mid,shared_sweep_fraction=coverage,
                           axis_angle_rad=[start,end],overlap=mid*overlap,
                           axis_xy=[[center[0]+mid*math.cos(t),center[1]+mid*math.sin(t)] for t in (start,(start+end)/2,end)])
                axes=[a for radius,a in group if _edge_style(a)=="axis" and abs(radius-mid)<=tol*4
                      and _arc_overlap(g,a)[1]-_arc_overlap(g,a)[0]>=overlap*.65]
                if axes: arc["axis_ref"]={"handle":axes[0]["handle"],"occurrence":axes[0].get("occurrence",0)}
                add((int(bool(axes))+1,arc["overlap"]),arc)
    if family=="parallel_edges":
        # Fixed angle buckets, with adjacent buckets for angle/tolerance boundaries.
        # Sort neighbors by normal offset before bounded probing along the bucket.
        for (scope,k), entries in orientation.items():
            if trials>=limits["pair_tests"]:limited=True;break
            angle=(k+.5)*step
            bx,by=math.cos(angle),math.sin(angle)
            ordered=[]
            for j in ((k-1)%180,k,(k+1)%180):
                for other in orientation.get((scope,j),()):
                    g=other[0]
                    a,b=g["start_xy"],g["end_xy"]
                    normal=(-(a[0]+b[0])*by+(a[1]+b[1])*bx)/2
                    ordered.append((normal,other))
            ordered.sort(key=lambda e:e[0])
            offsets=[entry[0] for entry in ordered]
            for g,ga,length in entries:
                if trials>=limits["pair_tests"]:limited=True;break
                if _edge_style(g)!="edge": continue
                a,b=g["start_xy"],g["end_xy"]
                dx,dy=(b[0]-a[0])/length,(b[1]-a[1])/length
                start=bisect_left(offsets,(-(a[0]+b[0])*by+(a[1]+b[1])*bx)/2)
                half=limits["neighbor_probe"]//2
                lo=max(0,min(start-half,len(ordered)-limits["neighbor_probe"]))
                hi=min(len(ordered),lo+limits["neighbor_probe"])
                limited|=(lo>0 or hi<len(ordered))
                neighbors=ordered[lo:hi]
                for _,(h,ha,other_length) in neighbors:
                    if trials>=limits["pair_tests"]: limited=True;break
                    trials+=1
                    if order[id(g)]>=order[id(h)] or _edge_style(h)!="edge": continue
                    if abs(math.sin(ga-ha))>math.sin(step*.5): continue
                    c,d=h["start_xy"],h["end_xy"]
                    cu,du=(c[0]-a[0])*dx+(c[1]-a[1])*dy,(d[0]-a[0])*dx+(d[1]-a[1])*dy
                    if abs(du-cu)<=tol: continue
                    low,high=max(0,min(cu,du)),min(length,max(cu,du))
                    overlap=high-low
                    if overlap<.5*min(length,other_length):continue
                    cv,dv=-(c[0]-a[0])*dy+(c[1]-a[1])*dx,-(d[0]-a[0])*dy+(d[1]-a[1])*dx
                    left=cv+(dv-cv)*(low-cu)/(du-cu);right=cv+(dv-cv)*(high-cu)/(du-cu)
                    gap=abs(left+right)/2
                    if left*right<=0 or gap<=tol or gap>2*overlap or abs(left-right)>max(tol*8,gap*.10):continue
                    pts=[[a[0]+u*dx-v*dy/2,a[1]+u*dy+v*dx/2] for u,v in ((low,left),(high,right))]
                    pair=_edge_relation(family,"lines",[g,h])
                    pair.update(gap=gap,axis_xy=pts,overlap=overlap,
                                angle_error_deg=math.degrees(math.asin(abs(math.sin(ga-ha)))))
                    # Additional independent centerline evidence along the overlap, when present.
                    for _,(axis,aa,_) in neighbors:
                        if _edge_style(axis)!="axis" or abs(math.sin(ga-aa))>math.sin(step*.5):continue
                        p,q=axis["start_xy"],axis["end_xy"]
                        u1,u2=(p[0]-a[0])*dx+(p[1]-a[1])*dy,(q[0]-a[0])*dx+(q[1]-a[1])*dy
                        mid_u=(low+high)/2
                        if abs(u2-u1)<=tol or not min(u1,u2)<=mid_u<=max(u1,u2): continue
                        y1,y2=-(p[0]-a[0])*dy+(p[1]-a[1])*dx,-(q[0]-a[0])*dy+(q[1]-a[1])*dx
                        if abs(y1+(y2-y1)*(mid_u-u1)/(u2-u1)-(left+right)/4)<=max(tol*8,gap*.015):
                            pair["axis_ref"]={"handle":axis["handle"],"occurrence":axis.get("occurrence",0)};break
                    coverage=overlap/max(length,other_length)
                    merit=overlap*coverage/(1+gap/overlap)
                    add((2 if "axis_ref" in pair else 0,merit),pair)
    results.sort(key=lambda x:(-x[0][0],-x[0][1],tuple(x[1]["handles"])))
    limited|=len(results)>limits["results"]
    out=[item for _,item in results[:limits["results"]]]
    if report is not None:
        report.update(search_limited=limited,pair_tests=trials)
    return out


def _rounded_value(x,places=3):
    if isinstance(x,float):
        return round(x,places)
    if isinstance(x,(list,tuple)):
        return [_rounded_value(v,places) for v in x]
    if isinstance(x,dict):
        return {k:_rounded_value(v,places) for k,v in x.items()}
    return x


def _compact(row,repeats,places):
    """Show measured data once. Full records remain addressable by the same handles."""
    if "type" not in row:  # Overview cell
        return _rounded_value([row["bounds_xy"],row["primitive_count"],row["annotation_count"]],places)
    typ=row["type"]
    result={"type":typ}
    if "handle" in row:
        result.update(_source_ref(row,repeats) if "occurrence" in row else {"handle":row["handle"]})
    if row.get("insert_path"):
        result["inserts"]=[n["handle"] for n in row["insert_path"]]
    for k in ("distance","distance_kind","near_axes","near_callouts","category","source_type","span","text"):
        if row.get(k) or k=="distance" and k in row:
            result[k]=row[k]
    if typ in ("parallel_edges","concentric"):
        reduced={k:v for k,v in row.items() if k not in ("bounds_xy","effective_layer","effective_linetype","insert_path")}
        if "inserts" in result:
            reduced["inserts"]=result["inserts"]
        return _rounded_value(reduced,places)
    if typ=="INSERT":
        result.update(block=row["block"],bounds_xy=row["bounds_xy"],primitive_count=row["primitive_count"])
        if row.get("parent_handles"):
            result["parents"]=row["parent_handles"]
        if row["row"] or row["column"]:
            result["array_rc"]=[row["row"],row["column"]]
    elif typ=="VIEW":
        return _rounded_value(row if row["bounds_xy"] is None else dict(result,name=row["name"],bounds_xy=row["bounds_xy"]),places)
    else:
        if typ in ("LINE","ARC","CIRCLE","ELLIPSE","LWPOLYLINE","POLYLINE","SPLINE"):
            role=_edge_style(row)
            if role!="edge":
                result["line_role"]=role
        if row.get("effective_linetype","").upper() not in ("","CONTINUOUS","BYLAYER"):
            result["linetype"]=row["effective_linetype"]
        if row.get("effective_layer","0")!="0":
            result["layer"]=row["effective_layer"]
        for k in ("anchor_xy","extension_points_xy","dimension_type","measurement_in_definition","center_xy"):
            if row.get(k) is not None:
                result[k]=row[k]
        if "measurement_in_definition" in row:
            matrix=row.get("definition_transform",[1,0,0,1,0,0])
            a,b,c,d=matrix[:4]
            if max(abs(math.hypot(a,c)-1),abs(math.hypot(b,d)-1),abs(a*b+c*d))>1e-6:
                result["definition_transform"]=matrix
        if "cos_axis_xy" in row:
            u,v=row["cos_axis_xy"],row["sin_axis_xy"]
            ru,rv=math.hypot(*u),math.hypot(*v)
            if abs(ru-rv)<1e-5*max(ru,1e-6) and abs(u[0]*v[0]+u[1]*v[1])<1e-5*max(ru*rv,1e-12):
                result["radius"]=ru
                if row["sweep_rad"]<math.tau-1e-6:
                    t=row["start_parameter_rad"]+row["sweep_rad"]/2
                    result["mid_xy"]=[row["center_xy"][i]+u[i]*math.cos(t)+v[i]*math.sin(t) for i in (0,1)]
                    result.update(start_xy=row["start_xy"],end_xy=row["end_xy"])
            else:
                result.update({k:row[k] for k in ("cos_axis_xy","sin_axis_xy","start_parameter_rad","sweep_rad")})
        elif "start_xy" in row:
            result.update(start_xy=row["start_xy"],end_xy=row["end_xy"])
        elif "control_points_sample_xy" in row:
            result.update(control_point_count=row["control_point_count"],bounds_xy=row["bounds_xy"])
    compact=_rounded_value(result,places)
    if "measurement_in_definition" in result:
        compact["measurement_in_definition"]=result["measurement_in_definition"]
    return compact


def with_resolved_units(scan, unit_info):
    if unit_info is None:
        return scan
    unit = unit_info.get("unit") if unit_info.get("status") == "resolved" else None
    code = next((k for k, v in CAD_UNITS.items() if v[0] == unit), 0)
    return {**scan, "units": unit or "待确认", "units_code": code}


def sketch_evidence(dxf_path, args, *, unit_info=None):
    """Return raw drawing evidence by location, entity handle or placed block, with pagination."""
    mode=args.get("mode","features" if "feature" in args else "overview")
    if mode not in SURVEY_SCHEMA["mode"]["enum"]:
        raise ValueError("Unknown survey mode. Choose one of "+", ".join(SURVEY_SCHEMA["mode"]["enum"])+".")
    if "occurrence" in args and mode!="dimension_targets":
        raise ValueError("Top-level occurrence applies only to dimension_targets. In point_relations, put occurrence inside the point reference.")
    if "tolerance" in args and mode not in ("dimension_targets","point_relations"):
        raise ValueError("tolerance applies only to dimension_targets and point_relations.")
    if "points" in args and mode!="point_relations":
        raise ValueError("points applies only to point_relations.")
    if "outline" in args and mode!="trace_outline":
        raise ValueError("outline applies only to trace_outline.")
    output=args.get("format","compact")
    if output not in ("compact","full"):
        raise ValueError("format must be compact or full.")
    family=args.get("feature","callouts")
    if family=="paired_edges":
        family="parallel_edges"
    if mode=="features" and family not in SURVEY_SCHEMA["feature"]["enum"]:
        raise ValueError("feature must be callouts, centerlines, parallel_edges (paired_edges), or concentric.")
    offset,limit=args.get("offset",0),args.get("limit",12)
    if type(offset) is not int or offset<0 or type(limit) is not int or not 1<=limit<=32:
        raise ValueError("offset must be a nonnegative integer; limit is 1–32.")
    bounds,near,radius=(args.get(k) for k in ("bounds","near","radius"))
    finite=lambda x:type(x) in (float,int) and math.isfinite(x)
    if bounds is not None and (not isinstance(bounds,list) or len(bounds)!=4 or not all(map(finite,bounds))
                               or bounds[0]>bounds[2] or bounds[1]>bounds[3]):
        raise ValueError("bounds requires [xmin,ymin,xmax,ymax].")
    if near is not None or radius is not None:
        if not isinstance(near,list) or len(near)!=2 or not all(map(finite,near)) or not finite(radius) or radius<0:
            raise ValueError("near requires [x,y] and a nonnegative radius.")
    near_on=args.get("near_on","either")
    if near_on not in ("either","geometry","snap"):
        raise ValueError("near_on must be either, geometry or snap.")
    for key in ("kind","text","layer","linetype"):
        if key in args and not isinstance(args[key],str):
            raise ValueError(f"{key} must be a string.")
    kind,text,layer,style=(args.get(k,"").casefold() for k in ("kind","text","layer","linetype"))
    handles=args.get("handles",[])
    if not isinstance(handles,list) or len(handles)>32 or any(
            not isinstance(h,str) or not re.fullmatch(r"[A-Fa-f0-9]{1,32}",h) for h in handles):
        raise ValueError("handles supports up to 32 hexadecimal entity handles.")
    targets={h.upper() for h in handles}
    selected_owners=set()
    blocks,types,styles,layers={},Counter(),Counter(),Counter()
    points,page=[],[]
    extents=None
    matched=0

    def accept(item):
        nonlocal matched
        if bounds and (not item["bounds_xy"] or not _overlap(bounds,item["bounds_xy"])): return
        relation_kind={"lines":"line","circular_arcs":"arc","full_circles":"circle"}.get(item.get("geometry_kind"))
        if kind and kind!=relation_kind and kind not in [str(item.get(k,"")).casefold() for k in ("type","source_type","geometry_kind","category")]: return
        if layer and item.get("effective_layer","").casefold()!=layer: return
        if style and style not in item.get("effective_linetype","").casefold(): return
        shown=item.get("text",_caption(item))
        if text and text not in shown.casefold(): return
        if near is not None:
            # An arc's construction center can lie outside its visible sweep envelope.
            proximity_box=item["bounds_xy"]
            if near_on!="geometry" and "center_xy" in item:
                center=item["center_xy"]
                proximity_box=_union(proximity_box,[*center,*center])
            if not proximity_box or _rect_distance(near,proximity_box)>radius+1e-7: return
            dist,how=_near_distance(near,item,near_on)
            if dist>radius+1e-7: return
            item=dict(item,distance=round(dist,7),distance_kind=how)
        if shown and item["type"] in _ANNOTATIONS:
            item=dict(item,text=shown)
            if "measurement_in_definition" in item:
                item["text_basis"]=("label_override" if item["label_override"] and "<>" not in item["label_override"]
                                    else "source_label_substituting_raw_definition_measurement")
        if mode=="overview":
            bb=item["bounds_xy"]
            x,y=item.get("text_midpoint_xy",item.get("anchor_xy",((bb[0]+bb[2])/2,(bb[1]+bb[3])/2)))
            if bounds:
                x=max(bounds[0],min(bounds[2],x))
                y=max(bounds[1],min(bounds[3],y))
            points.append((x,y,item["type"],item["handle"]))
        elif near is not None or offset<=matched<offset+limit:
            page.append(item)
        matched+=1

    def observe(item):
        nonlocal extents
        bb=item["bounds_xy"]
        extents=_union(extents,bb)
        types[item["type"]]+=1
        styles[item["effective_linetype"]]+=1
        layers[item["effective_layer"]]+=1
        if mode in ("overview","blocks"):
            chain=[]
            for node in item["insert_path"]:
                chain.append((node["handle"],node["row"],node["column"]))
                key=tuple(chain)
                if key not in blocks:
                    blocks[key]={**node,"type":"INSERT","bounds_xy":None,"primitive_count":0,
                                 "parent_handles":[n[0] for n in chain[:-1]]}
                block=blocks[key]
                block["primitive_count"]+=1
                block["bounds_xy"]=_union(block["bounds_xy"],bb)
                if item["handle"].upper() in targets:
                    selected_owners.add(key)
        if mode not in ("blocks","views") and (mode!="annotations" or item["type"] in _ANNOTATIONS):
            accept(item)

    snapshot=_snapshot(dxf_path)
    scan,source_rows,repeats,feature_cache=snapshot
    if "matched_count" not in scan:
        return scan
    if mode in ("dimension_targets","point_relations","trace_outline"):
        scan=with_resolved_units(scan,unit_info)
    if mode=="point_relations":
        from frame_point_relations import point_relations
        return point_relations(scan,source_rows,args)
    if mode=="trace_outline":
        from frame_profile_extrusions import trace_outline_evidence
        return trace_outline_evidence(scan,source_rows,args)
    if mode=="dimension_targets":
        return _dimension_targets(scan,source_rows,args)
    if mode=="features":
        candidates=_features_from_snapshot(snapshot,family)
        candidate_report=feature_cache.get("reports",{}).get(family,{})
        if candidate_report.get("search_limited") and (bounds or near) and family in ("parallel_edges","concentric"):
            region=bounds or [near[0]-radius,near[1]-radius,near[0]+radius,near[1]+radius]
            local=[r for r in source_rows if _overlap(region,r["bounds_xy"])]
            candidate_report={"scope":"primitives intersecting the selected region"}
            candidates=_geometry_candidates(local,family,candidate_report)
        for item in candidates:
            visible={item.get("handle",""),*item.get("handles",[]),*(n["handle"] for n in item.get("insert_path",[]))}
            if item.get("axis_ref"):
                visible.add(item["axis_ref"]["handle"])
            visible.update(n["handle"] for k in ("near_axes","near_callouts") for n in item.get(k,[]))
            if not targets or targets.intersection(h.upper() for h in visible):
                accept(item)
    elif mode!="views":
        for row in source_rows:
            if (mode!="blocks" and targets and row["handle"].upper() not in targets
                and not any(n["handle"].upper() in targets for n in row["insert_path"])):
                continue
            observe(row)
    if mode=="blocks":
        for key,block in blocks.items():
            if targets and key not in selected_owners and not targets.intersection(node[0].upper() for node in key):
                continue
            accept(block)
    if mode=="views":
        for rec in scan["named_view_records"]:
            view=_view_record(rec,scan["text_encoding"])
            if not targets or view["handle"].upper() in targets:
                accept(view)
    result={"status":scan["status"],"mode":mode,"drawing_units":scan["units"],"units_code":scan["units_code"],
            "coordinate_space":"drawing_world_xy","skipped":scan["skipped"],"offset":offset}
    if mode=="overview":
        selected_count=matched
        cells=_grid(points,bounds or extents)
        page=cells[offset:offset+limit]
        matched=len(cells)
        result.update(modelspace_bounds=extents,primitive_counts=dict(types),linetype_counts=dict(styles),
                      layer_counts=dict(layers),placed_block_count=len(blocks),named_view_count=len(scan["named_view_records"]),
                      selected_primitive_count=selected_count,
                      scope="Extents and counts cover supported source primitives within the handle selection. Occupied cells group primitives by anchor or envelope midpoint. Zoom a cell with bounds; individual INSERT extents are available in blocks mode.")
    elif near is not None:
        page.sort(key=lambda item:item["distance"])
        page=page[offset:offset+limit]
    result.update(items=page,matched=matched,next_offset=offset+limit if offset+limit<matched else None)
    if mode=="features":
        result["feature"]=family
        if candidate_report:
            result["search"]=candidate_report
    if mode=="annotations":
        result["scope"]="Text anchors and extension points use drawing world XY. Measurement is native to the dimension definition; the displayed CAD precision, dimension style and unit formatting are not evaluated."
    if output=="compact":
        # Continue to show small features when a drawing uses metres, feet or inches.
        places={1:5,2:6,3:7,5:4,6:6,7:7,10:6,14:5}.get(scan["units_code"],3)
        result["items"]=[_compact(r,repeats,places) for r in page]
        result.pop("scope",None)
        result.pop("coordinate_space",None)
        result.pop("units_code",None)
        if not result["skipped"]:
            del result["skipped"]
        if mode=="overview":
            result["cell_columns"]=["bounds_xy","primitives","annotations"]
            result["modelspace_bounds"]=_rounded_value(result["modelspace_bounds"],places)
    else:
        result["items"]=deepcopy(page)
    return result
