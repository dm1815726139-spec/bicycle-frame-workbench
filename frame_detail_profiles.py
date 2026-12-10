"""Recover and audit rear plate contours in the chosen view of an engineering drawing."""
from collections import defaultdict
import math

from frame_agent_evidence import _edge_style


def _scope(row):
    return tuple((p["handle"],p.get("row",0),p.get("column",p.get("col",0))) for p in row.get("insert_path",[]))


def _direction(a,b):
    v=(b[0]-a[0],b[1]-a[1]); n=math.hypot(*v)
    return (v[0]/n,v[1]/n) if n else (0.,0.)


def _dot(a,b):
    return a[0]*b[0]+a[1]*b[1]


def _visible(row):
    return _edge_style(row)=="edge"


def _cycles(rows):
    """Trace only unambiguous closed contours, retaining parallel edges in a two-arc loop."""
    from frame_infer_sections import _at,_wire
    adjacency=defaultdict(set)
    endpoints={}
    pending={}
    circles=[]
    duplicates=set()
    for row in rows:
        if not _visible(row) or "start_xy" not in row:
            continue
        if "cos_axis_xy" in row:
            ra=math.hypot(*row["cos_axis_xy"]); rb=math.hypot(*row["sin_axis_xy"])
            # Three-point arcs represent true circles. A projected ellipse needs its own builder.
            if abs(ra-rb)>.003 or abs(_dot(row["cos_axis_xy"],row["sin_axis_xy"]))>.003*max(ra,rb):
                continue
        if row["type"]=="CIRCLE":
            key=("circle",tuple(round(x,3) for x in row["center_xy"]),round(ra,3))
            if key in duplicates: continue
            duplicates.add(key)
            circles.append(([(row,False)],_wire([(row,False)])))
            continue
        a,b=(tuple(round(c,2) for c in row[k]) for k in ("start_xy","end_xy"))
        if a==b:
            continue
        key=(*sorted((a,b)),tuple(round(x,3) for x in _at(row,.5)))
        if key in duplicates:
            continue
        duplicates.add(key)
        i=len(pending)
        pending[i]=row
        endpoints[i]=(a,b)
        adjacency[a].add(i); adjacency[b].add(i)
    leaves=[v for v,e in adjacency.items() if len(e)==1]
    while leaves:
        v=leaves.pop()
        if len(adjacency[v])!=1: continue
        i,=adjacency[v]
        for pt in endpoints[i]:
            adjacency[pt].discard(i)
            if len(adjacency[pt])==1: leaves.append(pt)
    seen=set()
    loops=[]
    for start,incident in adjacency.items():
        if len(incident)!=2 or start in seen: continue
        at=start; order=[]; previous=None
        while at not in seen and len(adjacency[at])==2:
            seen.add(at)
            i=min(j for j in adjacency[at] if j!=previous)
            a,b=endpoints[i]
            reverse=(at==b)
            order.append((pending[i],reverse))
            at=a if reverse else b
            previous=i
        if at==start and len(order)>=2:
            loops.append((order,_wire(order)))
    return loops,circles


def _slot(order,axle,axle_radius):
    """Measure a semicircular end and both parallel tangent flanks of an open axle slot."""
    result=[]
    for i,(row,reverse) in enumerate(order):
        if "sweep_rad" not in row or abs(abs(row["sweep_rad"])-math.pi)>.15: continue
        radius=math.hypot(*row["cos_axis_xy"])
        if abs(radius-axle_radius)>max(.3,.07*axle_radius): continue
        left=order[i-1][0]; right=order[(i+1)%len(order)][0]
        if "center_xy" in left or "center_xy" in right: continue
        cap=row["center_xy"]
        end1=row["end_xy" if reverse else "start_xy"]
        end2=row["start_xy" if reverse else "end_xy"]
        outside=[max((g["start_xy"],g["end_xy"]),key=lambda p:math.dist(end,p))
                 for g,end in ((left,end1),(right,end2))]
        a,b=(_direction(e,o) for e,o in zip((end1,end2),outside))
        if _dot(a,b)<.995 or max(abs(_dot(a,_direction(cap,end1))),abs(_dot(b,_direction(cap,end2))))>.06:
            continue
        inside=[axle[j]-cap[j] for j in (0,1)]
        distance=_dot(a,inside)
        depth=min(math.dist(end1,outside[0]),math.dist(end2,outside[1]))
        if not -radius<=distance<=depth+radius or abs(a[0]*inside[1]-a[1]*inside[0])>radius*.45: continue
        result.append(dict(handles=[left["handle"],row["handle"],right["handle"]],width_mm=round(2*radius,4),
                           cap_center_xy=cap,opening_direction_xy=list(a),straight_depth_mm=round(depth,4)))
    return result[0] if len(result)==1 else None


def _curve_fraction(g,p,tol):
    """Locate a real source endpoint on a segment or a circular arc."""
    if "center_xy" not in g:
        a,b=g["start_xy"],g["end_xy"]
        v=[y-x for x,y in zip(a,b)]; norm=_dot(v,v)
        if not norm: return None
        t=_dot(v,[q-x for q,x in zip(p,a)])/norm
        if not 0<t<1 or math.dist(p,[x+t*d for x,d in zip(a,v)])>tol: return None
        return t
    u,v=g["cos_axis_xy"],g["sin_axis_xy"]
    delta=[x-y for x,y in zip(p,g["center_xy"])]
    if abs(math.hypot(*delta)-math.hypot(*u))>tol: return None
    angle=math.atan2(_dot(delta,v),_dot(delta,u))
    sweep=g["sweep_rad"]
    if not sweep: return None
    t=((angle-g["start_parameter_rad"])*(1 if sweep>0 else -1))%math.tau/abs(sweep)
    return t if 0<t<1 else None


def _arranged_cycles(rows):
    """Split real curves at incident source endpoints and walk the planar face boundaries.

    The two sides of each edge are traversed separately. Interior seams can
    therefore meet genuine outline edges without destroying the exterior loop.
    """
    from frame_infer_sections import _at,_wire
    tolerance=.002
    curves=[g for g in rows if _visible(g) and g["type"] in ("CIRCLE","ARC","LINE","LWPOLYLINE","POLYLINE")
            and "start_xy" in g and ("center_xy" not in g or (
                abs(math.hypot(*g["cos_axis_xy"])-math.hypot(*g["sin_axis_xy"]))<tolerance and
                abs(_dot(g["cos_axis_xy"],g["sin_axis_xy"]))<tolerance*math.hypot(*g["cos_axis_xy"])))]
    if len(curves)>400: return []
    endpoints=[p for g in curves if g["type"]!="CIRCLE" for p in (g["start_xy"],g["end_xy"])]
    vertices=[];adj=defaultdict(list);edges=[];used=set()
    def node(p):
        for j,v in enumerate(vertices):
            if math.dist(p,v)<=tolerance: return j
        vertices.append(p)
        return len(vertices)-1
    for g in curves:
        params=[0.,1.]
        params.extend(t for p in endpoints if (t:=_curve_fraction(g,p,tolerance)) is not None)
        if g["type"]=="CIRCLE" and len(params)==2: continue
        if g["type"]=="CIRCLE": params.append(.5)
        values=sorted(set(params))
        for a,b in zip(values,values[1:]):
            p,q=_at(g,a),_at(g,b)
            x,y=node(p),node(q)
            if x==y: continue
            mid=_at(g,(a+b)/2)
            ident=(min(x,y),max(x,y),tuple(round(c,3) for c in mid))
            if ident in used: continue
            used.add(ident)
            piece=dict(g,start_xy=vertices[x],end_xy=vertices[y])
            if "center_xy" in piece:
                piece.update(type="ARC",start_parameter_rad=g["start_parameter_rad"]+a*g["sweep_rad"],
                             sweep_rad=(b-a)*g["sweep_rad"])
            i=len(edges);edges.append((piece,x,y))
            adj[x].append((i,False));adj[y].append((i,True))
    # Ignore tails left by dimension marks or unfinished projections. No gap is bridged.
    tails=[v for v in adj if len(adj[v])==1]
    while tails:
        v=tails.pop()
        if len(adj[v])!=1: continue
        i,back=adj[v].pop();_,x,y=edges[i]
        w=x if back else y
        adj[w].remove((i,not back))
        if len(adj[w])==1: tails.append(w)
    def angle(h):
        i,back=h;g,x,y=edges[i]
        origin=vertices[y if back else x]
        witness=_at(g,.999 if back else .001)
        return math.atan2(witness[1]-origin[1],witness[0]-origin[0])
    for neighbors in adj.values():
        neighbors.sort(key=angle)
    walked=set(); distinct=set(); result=[]
    for outgoing in adj.values():
        for h in outgoing:
            if h in walked: continue
            order=[]; directed=[];visited_nodes=set();simple=True
            while h not in walked:
                walked.add(h); i,back=h;g,x,y=edges[i]; at=y if back else x;w=x if back else y
                simple=simple and at not in visited_nodes
                visited_nodes.add(at);directed.append(i);order.append((g,back))
                around=adj[w];h=around[(around.index((i,not back))-1)%len(around)]
            signature=frozenset(directed)
            if not simple or len(order)<2 or signature in distinct: continue
            distinct.add(signature)
            wire=_wire(order)
            for j,(g,back) in enumerate(order):
                wire[1][j].update(start=g["end_xy" if back else "start_xy"],end=g["start_xy" if back else "end_xy"])
            result.append((order,wire))
    return result


def _axle_circles(rows,axle):
    """Recognize a circular datum encoded as a native circle or a closed, co-circular arc polyline."""
    from frame_infer_sections import _area
    groups=defaultdict(list)
    for g in rows:
        if g["type"] in ("LWPOLYLINE","POLYLINE"):
            groups[(_scope(g),g["handle"])].append(g)
        elif (g["type"]=="CIRCLE" and math.dist(g["center_xy"],axle)<1.
              and 2<math.hypot(*g["cos_axis_xy"])<12 and _visible(g)):
            yield g
    for parts in groups.values():
        first=parts[0];center=first.get("center_xy")
        if center is None or math.dist(center,axle)>=1. or len(parts)<2: continue
        r=math.hypot(*first["cos_axis_xy"])
        if not 2<r<12 or any(not _visible(g) or g.get("center_xy") is None or math.dist(center,g["center_xy"])>.002
                              or abs(r-math.hypot(*g["cos_axis_xy"]))>.002 for g in parts): continue
        if abs(sum(abs(g["sweep_rad"]) for g in parts)-math.tau)>.001: continue
        rings,_=_cycles(parts)
        if len(rings)==1 and _area(rings[0][1][0])>.96*math.pi*r*r:
            yield first


def source_profiles(path,axle,*,axle_ref=None,geometry_scale=1.):
    """Attach exact contours to an axle datum. Flattened linework needs a witnessed open slot."""
    from frame_agent_evidence import drawing_snapshot
    from frame_infer_sections import _area,_inside
    _,rows=drawing_snapshot(path)
    if geometry_scale!=1.:
        from frame_infer_sections import _metric_geometry
        rows=[_metric_geometry(row,geometry_scale) for row in rows]
    datums=_axle_circles(rows,axle)
    profiles=[]
    for datum in datums:
        if axle_ref is not None and (
                datum["handle"].upper()!=axle_ref["handle"].upper()
                or datum["occurrence"]!=axle_ref.get("occurrence",0)
                or math.dist(datum["center_xy"],axle)>.01):
            continue
        radius=math.hypot(*datum["cos_axis_xy"]); scope=_scope(datum)
        # On a flat drawing the axle may lie next to unrelated frame and dimension geometry.
        # Require a closed loop, an explicit slot around this axle and compatible layer/instance.
        local=[g for g in rows if _scope(g)==scope and (scope or g.get("effective_layer")==datum.get("effective_layer"))
               and (scope or all(abs(g["bounds_xy"][i]-axle[i%2])<=max(90.,24*radius) for i in range(4)))]
        loops,circles=_cycles(local)
        def boundaries(cycles,require_slot):
            choices=[]
            for edges,wire in cycles:
                area=_area(wire[0])
                if area<100 or min(math.dist(axle,p) for p in wire[0])>20: continue
                slot=_slot(edges,axle,radius)
                if _inside(axle,wire[0]): continue
                if not slot and (require_slot or not scope or any(not min(p[i] for p in wire[0])<=axle[i]<=max(p[i] for p in wire[0])
                                                   for i in (0,1))): continue
                choices.append((slot,area,edges,wire))
            return choices
        choices=boundaries(loops,False)
        arranged=False
        cycles=_arranged_cycles([g for g in local if g["handle"]!=datum["handle"]])
        split=boundaries(cycles,True)
        if split:
            # A closed chain can hide a competing outline which only closes after
            # splitting. Compare both representations before accepting either.
            direct=[c for c in choices if c[0]]
            witnessed=[*direct,*split]
            widest=max(witnessed,key=lambda x:x[1])
            def contains(outer,inner):
                from frame_infer_sections import _dist_segment
                edge_pairs=list(zip(outer,outer[1:]+outer[:1]))
                return all(_inside(p,outer) or min(_dist_segment(p,a,b) for a,b in edge_pairs)<.09 for p in inner)
            if not all(c is widest or (set(c[0]["handles"])==set(widest[0]["handles"])
                        and contains(widest[3][0],c[3][0])) for c in witnessed):
                continue
            choices=[widest]
            arranged=all(widest is not c for c in direct)
        if not choices: continue
        supported=[item for item in choices if item[0]]
        if len(supported)>1: continue
        slot,_,edges,outer=next(iter(supported),max(choices,key=lambda item:item[1]))
        holes=[]
        threads=[]
        for order,wire in loops+circles:
            row=order[0][0]
            if (wire is outer or datum["handle"] in wire[2] or set(wire[2])&set(outer[2])
                    or not all(_inside(p,outer[0]) for p in wire[0])): continue
            holes.append(wire)
            if row["type"]!="CIRCLE": continue
            minor=math.hypot(*row["cos_axis_xy"])
            for arc in local:
                if arc["type"]!="ARC" or math.dist(row["center_xy"],arc["center_xy"])>.03: continue
                major=math.hypot(*arc["cos_axis_xy"])
                if 1.02*minor<major<1.45*minor and abs(abs(arc["sweep_rad"])-1.5*math.pi)<.1:
                    threads.append(dict(handles=[row["handle"],arc["handle"]],center_xy=row["center_xy"],
                                        bore_mm=round(minor*2,4),symbol_major_diameter_mm=round(major*2,4),
                                        interpretation="同心四分之三圆为螺纹画法候选；图形未给出螺距或有效螺纹深度。"))
        handles=([scope[-1][0]] if scope else [])+outer[2]+[h for w in holes for h in w[2]]
        profiles.append({"outer_xy":outer[0],"holes_xy":[w[0] for w in holes],"outer_edges":outer[1],
                         "hole_edges":[w[1] for w in holes],"handles":handles,"outer_handles":outer[2],
                         "hole_handles":[w[2] for w in holes],"source_scope":"block" if scope else "modelspace",
                         "axle_handle":datum["handle"],"axle_mark_diameter":round(2*radius,5),
                         "coordinate_space":"drawing_xy_mm","slot":slot,"thread_symbols":threads,
                         "boundary_method":"source_endpoint_split_faces" if arranged else "closed_source_chain"})
        if axle_ref is not None:
            profiles[-1]["registration"]={"axle_handle":datum["handle"],"occurrence":datum["occurrence"],
                                          "axle_center_xy":datum["center_xy"],"insert_path":datum.get("insert_path",[])}
    return profiles


def registered_side_profile(path,side):
    """Re-use only the rim placed on the exact rear axle selected for this revision."""
    evidence=side.get("evidence",{})
    reference=evidence.get("landmark_refs",{}).get("rear_axle",{})
    axle=evidence.get("source_landmarks_xy",{}).get("rear_axle")
    if side.get("drawing_unit_to_mm")!=1.0 or not axle or "handle" not in reference:
        return None,"当前版次需要以侧视图后轴定位圆及其出现位置登记叉片。"
    found=source_profiles(path,axle,axle_ref=reference)
    if len(found)!=1:
        return None,"所选后轴位置未找到属于同一图元实例的唯一叉片轮廓。"
    plate=found[0]
    bounds=evidence.get("view_bounds")
    if bounds and not all(bounds[0]-.01<=x<=bounds[2]+.01 and bounds[1]-.01<=y<=bounds[3]+.01
                          for x,y in [axle,*plate["outer_xy"]]):
        return None,"叉片轮廓超出已提交的侧视窗口，请复核当前版次与窗口范围。"
    plate["registration"].update(revision=evidence.get("revision"),revision_text=evidence.get("revision_text"),
                                 view_bounds=bounds)
    return plate,None


def _selected_profile(path,side):
    if side.get("evidence",{}).get("revision"):
        return registered_side_profile(path,side)
    if side.get("drawing_unit_to_mm",1.)!=1.0:
        return None,"叉片的局部视图尚未按当前图单位配准。"
    origin=side.get("origin_drawing_xy"); axle=side.get("landmarks",{}).get("rear_axle")
    if not origin or not axle:
        return None,"需要模型先从侧视原图确认后轴和五通基准。"
    point=[origin[0]+axle[0]*side.get("x_sign",1),origin[1]+axle[1]*side.get("z_sign",1)]
    found=source_profiles(path,point)
    if len(found)!=1:
        return None,"后轴处没有唯一且可闭合的叉片外边界和内孔。"
    return found[0],None


def _summary(p):
    return {"handles":list(dict.fromkeys(p["handles"]+[p["axle_handle"]]+
                           [h for t in p["thread_symbols"] for h in t["handles"]])),
            "source_scope":p["source_scope"],"boundary_method":p["boundary_method"],"outer_edge_count":len(p["outer_edges"]),
            "hole_edge_counts":[len(e) for e in p["hole_edges"]],"slot":p["slot"],
            "thread_symbols":p["thread_symbols"],"axle_mark_diameter_mm":p["axle_mark_diameter"]}


def profile_card(path, side):
    p,missing=_selected_profile(path,side)
    if p is None: return {"status":"unresolved","reason":missing,"handles":[]}
    return {"status":"source_contour",**_summary(p)}


def _transverse_dimensions(path):
    """Read widths in placed DXF coordinates using an opposed pair of dimensioned plate ends."""
    from frame_agent_evidence import drawing_snapshot
    from frame_infer_sections import _projection_views
    _,rows=drawing_snapshot(path)
    lines=[dict(g,scope=_scope(g)) for g in rows if g["type"]=="LINE" and _visible(g)]
    dimensions=[]
    for g in rows:
        ends=g.get("extension_points_xy",[])
        value=g.get("measurement_in_definition")
        if g["type"]!="DIMENSION" or len(ends)!=2 or not isinstance(value,(int,float)):
            continue
        if abs(math.dist(*ends)-value)>.2: continue
        dimensions.append(dict(scope=_scope(g),extension1_xy=ends[0],extension2_xy=ends[1],
                               measurement=value,handle=g["handle"]))
    views=_projection_views(dimensions,lines)
    if views and all(max(v[k] for v in views)-min(v[k] for v in views)<=.15 for k in ("thickness","gap")):
        return {k:views[0][k] for k in ("thickness","gap","handles")}
    return None


def dropout_audit(dxf_path, side, objects):
    """Compare both actual STEP end faces on both plates with analytic DXF loops.

    Source material boundary and bore witnesses come from the original drawing;
    no cached model contour, requested parameter or STEP validation receipt is used.
    """
    import FreeCAD as App
    import Part

    profile,missing=_selected_profile(dxf_path,side)
    if profile is None:
        return {"status":"unresolved","reason":missing,"handles":[]}
    origin=side["origin_drawing_xy"]
    def pt(q):
        return App.Vector((q[0]-origin[0])*side.get("x_sign",1),0,
                          (q[1]-origin[1])*side.get("z_sign",1))
    def reference_wire(edges):
        chunks=[]
        for e in edges:
            a,b=pt(e["start"]),pt(e["end"])
            chunks.append(Part.Arc(a,pt(e["mid"]),b).toShape() if "mid" in e else Part.makeLine(a,b))
        return Part.makeCompound(chunks)
    def samples(edges):
        return [p for e in edges for p in e.discretize(Number=max(5,min(256,math.ceil(e.Length/1.5)+1)))]
    def error(wanted,measured):
        actual=[App.Vector(p.x,0,p.z) for p in samples(measured.Edges)]
        seen=measured.copy()
        seen.translate(App.Vector(0,-measured.BoundBox.Center.y,0))
        forward=max(seen.distToShape(v)[0] for v in wanted[1])
        reverse=max(wanted[0].distToShape(Part.Vertex(p))[0] for p in actual)
        return max(forward,reverse)
    def center_dist(w1,w2):
        a,b=w1.BoundBox.Center,w2.BoundBox.Center
        return math.hypot(a.x-b.x,a.z-b.z)
    def circular_witness(edges,source_center):
        center=pt(source_center)
        radii=[e.Curve.Radius for e in edges if e.Curve.TypeId=="Part::GeomCircle" and
               math.hypot(e.Curve.Center.x-center.x,e.Curve.Center.z-center.z)<=.15]
        return round(2*min(radii),4) if radii else None
    refs=[]
    for edges in [profile["outer_edges"],*profile["hole_edges"]]:
        wire=reference_wire(edges)
        refs.append((wire,[Part.Vertex(p) for p in samples(wire.Edges)]))
    plates=[]
    # A revision-bound side profile proves each plate's visible rim and holes.
    # Transverse dimensions from another view require a separate registration.
    transverse=None if side.get("evidence",{}).get("revision") else _transverse_dimensions(dxf_path)
    # Match the published STEP component labels, then measure actual B-rep geometry.
    shapes=objects if isinstance(objects,dict) else {obj.Label:obj.Shape for obj in objects if hasattr(obj,"Shape")}
    for name in ("Dropout L","Dropout R"):
        sh=shapes.get(name)
        if sh is None or sh.isNull():
            plates.append({"part":name,"status":"missing"});continue
        faces=[f for f in sh.Faces if f.Surface.TypeId=="Part::GeomPlane" and f.BoundBox.YLength<.001]
        faces.sort(key=lambda face:face.CenterOfMass.y)
        measurements=[]
        for face in faces:
            outer=face.OuterWire
            holes=[w for w in face.Wires if not w.isSame(outer)]
            bore_witnesses=[circular_witness([e for w in holes for e in w.Edges],t["center_xy"])
                            for t in profile["thread_symbols"]]
            gaps=[error(refs[0],outer)]
            for ref in refs[1:]:
                if not holes: break
                best=min(range(len(holes)),key=lambda i:center_dist(ref[0],holes[i]))
                gaps.append(error(ref,holes.pop(best)))
            measurements.append({"y_mm":round(face.CenterOfMass.y,4),"inner_loops":len(face.Wires)-1,
                                 "boundary_gaps_mm":[round(d,4) for d in gaps],
                                 "slot_cap_diameter_mm":circular_witness(outer.Edges,profile["slot"]["cap_center_xy"])
                                     if profile["slot"] else None,"thread_symbol_bores_measured_mm":bore_witnesses,
                                 "max_gap_mm":round(max(gaps),4),"area_mm2":round(face.Area,4),
                                 "matched":len(face.Wires)==len(refs) and max(gaps)<=.15})
        ok=len(measurements)==2 and all(f["matched"] for f in measurements)
        if transverse: ok=ok and abs(sh.BoundBox.YLength-transverse["thickness"])<=.15
        plates.append({"part":name,"status":"matched" if ok else "mismatch",
                       "thickness_mm":round(sh.BoundBox.YLength,4),"faces":measurements})
    overall=all(p["status"]=="matched" for p in plates)
    spacing=None
    details=[]
    if all(len(p.get("faces",[]))==2 for p in plates):
        lower,upper=sorted(plates,key=lambda p:p["faces"][0]["y_mm"])
        spacing=round(upper["faces"][0]["y_mm"]-lower["faces"][-1]["y_mm"],4)
        overall=overall and spacing>=0
        if transverse: overall=overall and abs(spacing-transverse["gap"])<=.15
        details.append(f"两内端面净距 {spacing:g} mm"+(f"（原图 {transverse['gap']:g} mm）" if transverse else ""))
    else:
        details.append("缺少成对端面，无法量测净距")
    all_faces=[f for p in plates for f in p.get("faces",[])]
    if all_faces:
        details.append(f"轮廓与孔的最大回投偏差 {max(f['max_gap_mm'] for f in all_faces):g} mm")
        if profile["slot"]:
            diameters={f["slot_cap_diameter_mm"] for f in all_faces}
            recorded="/".join(f"{d:g}" for d in sorted(d for d in diameters if d is not None))
            details.append("槽底直径 "+(recorded+" mm" if recorded else "未测得")+
                           ("（部分端面缺少槽底弧）" if None in diameters and recorded else ""))
    for p in plates:
        if p["status"]=="missing":
            details.append(f"缺少 {p['part']}")
        elif len(p["faces"])!=2:
            details.append(f"{p['part']} 实测 {len(p['faces'])} 个端面")
        elif any(f["inner_loops"]!=len(refs)-1 for f in p["faces"]):
            details.append(f"{p['part']} 孔数与原图 {len(refs)-1} 孔不符")
        if transverse and "thickness_mm" in p and abs(p["thickness_mm"]-transverse["thickness"])>.15:
            details.append(f"{p['part']} 厚度 {p['thickness_mm']:g} mm（原图 {transverse['thickness']:g} mm）")
    summary=_summary(profile)
    if "registration" in profile:
        summary["registration"]=profile["registration"]
        summary["scope"]="仅核对所选后轴实例侧视图的外轮廓、槽与孔；板厚与开档为 STEP 实测值，当前未与同版横向图证比对。"
    if transverse: summary["handles"]=list(dict.fromkeys(summary["handles"]+transverse["handles"]))
    return {"status":"matched" if overall else "mismatch","reason":"；".join(details)+"。",**summary,
            "tolerance_mm":.15,"target_station_spacing_mm":1.5,
            "transverse_source_mm":transverse,"measured_clear_spacing_mm":spacing,
            "method":"每块叉片两端平面截面同原图外环及各孔逐一匹配，双向采样求到对侧真实曲线的最大距离。",
            "plates":plates}
