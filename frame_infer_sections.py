"""Recover frame sections, rear auxiliary views and plate outlines from a fresh DXF.

No catalogue, drawing identity or prefabricated profile is needed. All coordinates in
the result are millimetres. Entity handles identify evidence only after geometric selection.
"""
from itertools import combinations
import math
from pathlib import Path
import re
from statistics import median

from frame_drawing_evidence import (_IDENTITY, _dimension, _display, _feature_rows,
                                    _compose, _geometry_layout, _header_encoding, _placements,
                                    _point, _xy, query_geometry)


def _clean(text):
    text = re.sub(r"\\[fFCc][^;{}]*;", "", text)
    return re.sub("%%c", "Ø", text.replace("{", "").replace("}", "").replace("\\P", " "),
                  flags=re.I).strip()


def _sub(p, q):
    return (p[0]-q[0], p[1]-q[1])


def _dot(a, b):
    return a[0]*b[0]+a[1]*b[1]


def _unit(a):
    n = math.hypot(*a)
    return (a[0]/n, a[1]/n) if n else (0., 0.)


def _mid(a, b):
    return [(a[0]+b[0])/2, (a[1]+b[1])/2]


def _dist_segment(p, a, b):
    d = _sub(b, a)
    t = max(0., min(1., _dot(_sub(p, a), d)/max(_dot(d, d), 1e-10)))
    return math.dist(p, (a[0]+d[0]*t, a[1]+d[1]*t))


def _all_geometry(path, **selection):
    offset = 0
    while offset is not None:
        result = query_geometry(path, limit=32, offset=offset, **selection)
        yield from result.get("geometry", [])
        offset = result.get("next_offset")


def _around(path, p):
    return list(_all_geometry(path, bounds=[p[0]-.3, p[1]-.3, p[0]+.3, p[1]+.3]))


def _circle_radius(g):
    return math.hypot(*g["cos_axis_xy"])


def _at(g, f):
    if "center_xy" not in g:
        return [a+f*(b-a) for a,b in zip(g["start_xy"],g["end_xy"])]
    t = g["start_parameter_rad"] + f*g["sweep_rad"]
    return [c+a*math.cos(t)+b*math.sin(t)
            for c,a,b in zip(g["center_xy"],g["cos_axis_xy"],g["sin_axis_xy"])]


def _poly_points(g, backwards=False):
    # Chord error below .04 mm for planar circular and elliptical arcs.
    n = 1
    if "center_xy" in g:
        r = max(_circle_radius(g), math.hypot(*g["sin_axis_xy"]), .04)
        n = max(3, math.ceil(g["sweep_rad"]/max(1e-4, 2*math.acos(1-.04/r))))
    return [_at(g, (1-i/n if backwards else i/n)) for i in range(n+1)]


def _area(points):
    ox,oy = points[0]
    return abs(sum((a[0]-ox)*(b[1]-oy)-(b[0]-ox)*(a[1]-oy)
                   for a,b in zip(points,points[1:]+points[:1])))/2


def _inside(point, polygon):
    x,y = point
    crossings = 0
    for a,b in zip(polygon, polygon[1:]+polygon[:1]):
        if (a[1]>y)!=(b[1]>y) and x < a[0]+(b[0]-a[0])*(y-a[1])/(b[1]-a[1]):
            crossings += 1
    return bool(crossings%2)


def _wire(edges):
    points, native = [], []
    for g, reversed_ in edges:
        segment = _poly_points(g, reversed_)
        points.extend(segment[:-1])
        if g["type"]=="CIRCLE":
            # A full circle is represented by two exact half arcs.
            native.extend([{"start":_at(g,f), "mid":_at(g,f+.25), "end":_at(g,f+.5)} for f in (0,.5)])
        else:
            edge = {"start":segment[0], "end":segment[-1]}
            if "center_xy" in g:
                edge["mid"] = _at(g,.5)
            native.append(edge)
    return points, native, [g["handle"] for g,_ in edges]


def _dropout(path, axle, scale=1.):
    from frame_detail_profiles import source_profiles
    candidates=source_profiles(path,axle,geometry_scale=scale)
    return candidates[0] if len(candidates)==1 else None


def _metric_geometry(row,scale):
    return {**row,**{key:[value*scale for value in row[key]]
                     for key in ("start_xy","end_xy","center_xy","cos_axis_xy","sin_axis_xy","bounds_xy") if key in row}}


def _read_annotations(path, unit_info=None, *, geometry_scale=1.):
    with Path(path).open("rb") as stream:
        top,blocks,header = _geometry_layout(stream)
    dims,texts,raw = [],[],[]
    encoding = _header_encoding(header)
    code=int(header.get("$INSUNITS",0))
    resolved_mm=(unit_info is not None and unit_info.get("status")=="resolved"
                 and unit_info.get("unit")=="mm"
                 and unit_info.get("source") in ("drawing_note","user_confirmed","placed_block_units","drawing_value_unit"))
    physical_conversion=(unit_info and unit_info.get("status")=="resolved" and geometry_scale!=1.
                         and geometry_scale==unit_info.get("mm_per_unit"))
    if code!=4 and not (code==0 and resolved_mm) and not physical_conversion:
        raise ValueError("横截面提取需要图纸明确采用毫米单位。")
    # Dimension group 42 is measured in a block's local coordinates. Accept it
    # only when lengths in that instance agree with WCS millimetres. A scaled
    # detail remains inspectable using the general DXF explorer.
    placements_left=200000
    def placed(entries, matrix, scope, ancestry):
        nonlocal placements_left
        for kind,rec in entries:
            if kind!=b"INSERT":
                yield kind,rec,matrix,scope
                continue
            name=rec.get(2,b"").upper()
            if name not in blocks or name in ancestry or len(scope)>=20:
                continue
            base,children=blocks[name]
            placements_left-=max(0,int(rec.get(70,1)))*max(0,int(rec.get(71,1)))
            if placements_left<0:
                raise ValueError("嵌套图块实例数量超过可核查范围。")
            for row,col,placement in _placements(rec,base):
                child=_compose(matrix,placement)
                a,b,c,d=child[:4]
                if max(abs(math.hypot(a,c)-1),abs(math.hypot(b,d)-1),abs(a*b+c*d))>1e-6:
                    continue
                owner=(_display(rec.get(5,b""),encoding),row,col)
                yield from placed(children,child,scope+(owner,),ancestry|{name})

    for count,(kind,rec,matrix,scope) in enumerate(placed(top,_IDENTITY,(),set())):
        if count>=200000:
            raise ValueError("辅助视图图元数超过可核查范围。")
        if kind==b"DIMENSION":
            d = _dimension(rec,encoding)
            d["label"] = _clean(d["label_override"])
            for k in ("definition_xy","extension1_xy","extension2_xy"):
                if d[k] is not None:
                    d[k]=[v*geometry_scale for v in _point(matrix,*d[k])]
            d["scope"]=scope
            if d["measurement"] is not None:
                if d["type"] not in ("angular","angular_3point"):
                    d["measurement"]*=geometry_scale
                dims.append(d)
        elif kind in (b"MTEXT",b"TEXT"):
            if _xy(rec) is not None:
                texts.append((_clean(_display(rec.get(3,b"")+rec.get(1,b""),encoding,512)),
                              tuple(v*geometry_scale for v in _point(matrix,*_xy(rec))),_display(rec.get(5,b""),encoding)))
        elif kind in (b"LINE",b"ARC",b"CIRCLE",b"LWPOLYLINE"):
            try:
                for row in _feature_rows(kind,rec,matrix,encoding):
                    if geometry_scale!=1.:
                        row=_metric_geometry(row,geometry_scale)
                    line_style=" ".join(_display(rec.get(k,b""),encoding).upper() for k in (6,8))
                    centerline=any(mark in line_style for mark in ("CENTER","CENTRE","ISO04W","中心"))
                    raw.append(dict(row, handle=_display(rec.get(5,b""),encoding),type=kind.decode(),
                                    centerline=centerline,scope=scope,
                                    annotation_edge=bool(re.search(r'DIMENSION|ANNOTATION|CENTER|CENTRE|HIDDEN|尺寸|标注|輔助|辅助',line_style))))
            except (ValueError,KeyError):
                pass
    return dims,texts,raw


def _shell_width(dims, raw, outer_diameter, *, all_views=False):
    """Cross-check orthogonal OD/width annotations against both end-face outlines."""
    if outer_diameter is None:
        return None
    candidates=[]
    for od in dims:
        if not od["label"].startswith("Ø") or abs(od["measurement"]-outer_diameter)>.3: continue
        pa,pb=od["extension1_xy"],od["extension2_xy"]
        if abs(math.dist(pa,pb)-outer_diameter)>.5: continue
        for width in dims:
            if width["scope"]!=od["scope"] or not 40<width["measurement"]<150: continue
            qa,qb=width["extension1_xy"],width["extension2_xy"]
            near,far=sorted((qa,qb), key=lambda q:min(math.dist(q,pa),math.dist(q,pb)))
            delta=_sub(far,near)
            if (min(math.dist(near,pa),math.dist(near,pb))>.35 or
                abs(math.hypot(*delta)-width["measurement"])>.35 or
                abs(_dot(_unit(delta),_unit(_sub(pa,pb))))>.03):
                continue
            faces=[]
            for shift in ((0,0),delta):
                p=[pa[i]+shift[i] for i in range(2)]
                q=[pb[i]+shift[i] for i in range(2)]
                for g in raw:
                    if (g["type"]!="LINE" or g["centerline"] or g.get("annotation_edge")
                            or g["scope"][:len(od["scope"])]!=od["scope"]):continue
                    a,b=g["start_xy"],g["end_xy"]
                    error=min(max(math.dist(a,p),math.dist(b,q)),max(math.dist(a,q),math.dist(b,p)))
                    if error<.45:
                        faces.append(g)
                        break
            if len(faces)!=2 or faces[0]["scope"]!=faces[1]["scope"]:continue
            direction=_unit(_sub(faces[0]["end_xy"],faces[0]["start_xy"]))
            sep=_sub(faces[1]["start_xy"],faces[0]["start_xy"])
            observed=abs(direction[0]*sep[1]-direction[1]*sep[0])
            if abs(observed-width["measurement"])>.25: continue
            owners=[item[0] for f in faces for item in f["scope"]]
            handles=list(dict.fromkeys([od["handle"],width["handle"],*owners,*(g["handle"] for g in faces)]))
            candidates.append((width["measurement"],handles,observed,width,faces[0]["scope"]))
    if all_views:return candidates
    if candidates and max(c[0] for c in candidates)-min(c[0] for c in candidates)<.25:
        return candidates[0][:3]
    return None


def _plate_edges(point,n,sign,lines,dims,scope):
    """Intersect the extension point with a finite inner edge, then establish
    the outer edge and thickness on this same physical plate instance."""
    longitudinal=(-n[1],n[0])
    def local(p):
        v=_sub(p,point)
        return _dot(v,longitudinal),sign*_dot(v,n)
    rails=[]
    for g in lines:
        if g["scope"][:len(scope)]!=scope:continue
        a,b=local(g["start_xy"]),local(g["end_xy"])
        low,high=sorted((a[0],b[0]))
        if low>.22 or high<-.22 or high-low<15 or abs(a[1]-b[1])>.3:continue
        rails.append((g,low,high,(a[1]+b[1])/2))
    hits=[]
    for inner,lo,hi,zero in rails:
        if abs(zero)>.18:continue
        for outer,olo,ohi,t in rails:
            if outer["scope"]!=inner["scope"] or not 1<t<12:continue
            low,high=max(lo,olo),min(hi,ohi)
            if high-low<15:continue
            witnesses=[]
            for cap in lines:
                if cap["scope"]!=inner["scope"]:continue
                a,b=sorted([local(cap["start_xy"]),local(cap["end_xy"])],key=lambda p:p[1])
                if (abs(a[0]-b[0])<.2 and abs(a[1])<.22 and abs(b[1]-t)<.22 and
                    low-.3<=a[0]<=high+.3 and
                    min(abs(a[0]-lo),abs(a[0]-hi),abs(b[0]-olo),abs(b[0]-ohi))<.35):
                    witnesses.append(cap["handle"])
            dimensions=[]
            for d in dims:
                if d["scope"] not in (scope,inner["scope"]) or abs(d["measurement"]-t)>.12:continue
                p,q=d["extension1_xy"],d["extension2_xy"]
                if not p or not q:continue
                a,b=sorted([local(p),local(q)],key=lambda p:p[1])
                if abs(a[1])<.15 and abs(b[1]-t)<.15 and abs(a[0]-b[0])<.15 and low-.2<=a[0]<=high+.2:
                    dimensions.append((d["handle"],"dimension",d["scope"]))
            if not witnesses and not dimensions:continue
            # If both directions extend the same distance, the longitudinal
            # direction remains undefined and must not register a stay route.
            sense=1 if hi>-lo+1 else -1 if -lo>hi+1 else 0
            if not sense:continue
            handles=list(dict.fromkeys([*[d[0] for d in dimensions],*witnesses,inner["handle"],outer["handle"]]))
            direct=dimensions+[(h,"length",inner["scope"]) for h in witnesses]
            hits.append((round(t,3),sense,inner["scope"],handles,direct))
    if hits:return hits
    # A dimension anchored exactly on a corner needs no extrapolation: the
    # transverse closing edge itself is a direct measurement of plate thickness.
    for inner,lo,hi,zero in rails:
        if abs(zero)>.18 or min(abs(lo),abs(hi))>.2:continue
        sense=1 if hi>-lo else -1
        for cap in lines:
            if cap["scope"]!=inner["scope"]:continue
            a,b=sorted([local(cap["start_xy"]),local(cap["end_xy"])],key=lambda p:p[1])
            if max(abs(a[0]),abs(b[0]),abs(a[1]))>.18 or not 1<b[1]<12:continue
            hits.append((round(b[1],3),sense,inner["scope"],[cap["handle"],inner["handle"]],
                         [(cap["handle"],"length",inner["scope"])]))
    return hits


def _projection_views(dims,raw):
    lines=[g for g in raw if "center_xy" not in g and not g.get("centerline") and not g.get("annotation_edge")]
    views=[]
    for d in dims:
        a,b=d["extension1_xy"],d["extension2_xy"]
        if not a or not b or not 55<d["measurement"]<220 or abs(math.dist(a,b)-d["measurement"])>.2:continue
        n=_unit(_sub(a,b)); scope=d["scope"]
        left=_plate_edges(a,n,1,lines,dims,scope)
        if not left:continue
        right=_plate_edges(b,n,-1,lines,dims,scope)
        pairs=[(p,q) for p in left for q in right if abs(p[0]-q[0])<.2 and p[1]==q[1]
               and (p[2]==q[2] or p[2][:-1]==q[2][:-1] and len(p[2])==len(q[2]))]
        if not pairs:continue
        # Equal-thickness duplicate edges are common in exploded stock drawings.
        # Multiple different plate widths or scopes at this station are ambiguous.
        keys={(round((p[0]+q[0])/2,2),p[1],p[2],q[2]) for p,q in pairs}
        if len(keys)!=1:continue
        p,q=pairs[0];l=(-n[1]*p[1],n[0]*p[1])
        hs=list(dict.fromkeys([d["handle"],*p[3],*q[3],*[t[0] for t in (*p[2],*q[2])]]))
        views.append({"origin":_mid(a,b),"n":n,"l":l,"gap":d["measurement"],"scope":scope,
                      "thickness":round((p[0]+q[0])/2,4),"handles":hs,
                      "plate_scopes":[p[2],q[2]],"thickness_direct":sorted(set(p[4]+q[4]),key=lambda r:(r[1]!="dimension",r[0],r[2]))})
    return views


def _slot_stations(dims,raw):
    """A diameter-matched axle witness touches both parallel dimensioned slot flanks."""
    circles=[g for g in raw if g["type"]=="CIRCLE"]
    lines=[g for g in raw if "center_xy" not in g and not g.get("centerline") and not g.get("annotation_edge")]
    for d in dims:
        a,b=d["extension1_xy"],d["extension2_xy"]; w=d["measurement"]
        if not a or not b or not 4<w<18 or abs(math.dist(a,b)-w)>.15:continue
        n=_unit(_sub(b,a)); mid=_mid(a,b)
        for disk in circles:
            center=disk["center_xy"]; scope=disk["scope"]
            if (scope[:len(d["scope"])]!=d["scope"] or abs(2*_circle_radius(disk)-w)>.25 or
                abs(_dot(_sub(center,mid),n))>.15 or math.dist(center,mid)>2*w):continue
            hs=[]
            for pt in (a,b):
                flank=[l for l in lines if l["scope"]==scope and _dist_segment(pt,l["start_xy"],l["end_xy"])<.15 and
                       abs(_dot(_unit(_sub(l["end_xy"],l["start_xy"])),n))<.02 and
                       math.dist(l["start_xy"],l["end_xy"])>w and
                       abs(_dist_segment(center,l["start_xy"],l["end_xy"])-w/2)<.2]
                if len(flank)==1:hs.append(flank[0]["handle"])
            if len(hs)!=2 or hs[0]==hs[1]:continue
            yield dict(value_mm=w,handle=d["handle"],center_xy=center,scope=scope,reference_scope=d["scope"],
                       handles=list(dict.fromkeys([d["handle"],disk["handle"],*hs,*[k[0] for k in scope]])))


def projection_dimension_choices(path,unit_info=None):
    """Return independent measured auxiliary-view candidates before model submission."""
    dims,_,raw=_read_annotations(path,unit_info)
    dims=[d for d in dims if d["extension1_xy"] and d["extension2_xy"]]
    rows=[]
    for view in _projection_views(dims,raw):
        direct=view["thickness_direct"][0]
        for kind,key,ref in (("rear_spacing","gap",(view["handles"][0],"dimension",view["scope"])),
                             ("dropout_thickness","thickness",direct)):
            rows.append(dict(kind=kind,value_mm=view[key],handle=ref[0],measure=ref[1],reference_scope=ref[2],
                             handles=view["handles"],scope=view["plate_scopes"],center_xy=view["origin"],
                             reason="横向标注分别落在两板内侧，两边的封边或厚度标注独立支持相同板厚。"))
    for diameter in sorted({d["measurement"] for d in dims if d["label"].startswith("Ø") and 20<d["measurement"]<90}):
        for value,handles,observed,width,scope in _shell_width(dims,raw,diameter,all_views=True):
            rows.append(dict(kind="bb_width",value_mm=value,handle=width["handle"],handles=handles,
                             scope=scope,reference_scope=width["scope"],measure="dimension",center_xy=_mid(width["extension1_xy"],width["extension2_xy"]),
                             perpendicular_od_mm=diameter,measured_spacing_mm=round(observed,5),
                             reason="垂直的直径和宽度标注共享角点，实测两端面间距相符。请与选定五通中心处的外圆直径配对。"))
    for slot in _slot_stations(dims,raw):
        rows.append(dict(kind="dropout_slot",measure="dimension",**slot,reason="标注落在平行槽壁上，同一实例内的轴圆与两壁相切。须与选定后轴位置一致。"))
    if rows:
        from frame_agent_evidence import drawing_snapshot
        by_ref={}
        for g in drawing_snapshot(path)[1]:
            scope=tuple((p["handle"],p.get("row",0),p.get("column",0)) for p in g.get("insert_path",[]))
            by_ref.setdefault((g["handle"],scope),set()).add(g.get("occurrence",0))
        for row in rows:
            exact=by_ref.get((row["handle"],row["reference_scope"]),set())
            if len(exact)==1:
                row["occurrence"]=next(iter(exact))
                row["reference"]={"handle":row["handle"],"occurrence":row["occurrence"],"measure":row["measure"]}
    return dict(measurements=rows)


def _transverse(view,raw,back,front):
    o,n,l=view["origin"],view["n"],view["l"]
    def uv(p):
        delta=_sub(p,o)
        return _dot(delta,l),_dot(delta,n)
    ua,ub=uv(back)[0],uv(front)[0]
    if ub-ua<65: return None
    segments=[]
    for g in raw:
        if g["type"]=="CIRCLE" or g["scope"][:len(view["scope"])]!=view["scope"]:continue
        points=[uv(p) for p in _poly_points(g)]
        for (a,b),(c,d) in zip(points,points[1:]):
            if abs(c-a)>.25 and abs((d-b)/(c-a))<1.4:
                segments.append((a,b,c,d,g["handle"],g["centerline"]))
    samples,handles=[],set(view["handles"])
    previous=view["gap"]/2+view["thickness"]/2
    # Use the median of mirrored centre and boundary intersections. Callouts,
    # dimension extension lines and off-view geometry do not form matching pairs.
    for i in range(21):
        f = i/20
        u = ua+(ub-ua)*f
        crosses = [(b+(u-a)*(d-b)/(c-a),h,axis) for a,b,c,d,h,axis in segments
                   if min(a,c)-.4<=u<=max(a,c)+.4]
        pairs = {}
        marked = {}
        for value,h,axis in crosses:
            if not 2<value<view["gap"]*.85 or abs(value-previous)>25:
                continue
            other=next(((k,other_axis) for neg,k,other_axis in crosses if abs(neg+value)<.4),None)
            if other:
                pairs.setdefault(round(value,1),(h,other[0]))
                if axis or other[1]:
                    marked.setdefault(round(value,1),(h,other[0]))
        if marked:
            pairs=marked
        if pairs:
            previous=median(pairs)
            samples.append([f,round(previous,3)])
            handles.update(h for pair in pairs.values() for h in pair)
    if len(samples)<8 or samples[0][0]>.25 or samples[-1][0]<.75: return None
    return {"stations":samples,"handles":sorted(handles),"mapping":"rear_to_front_fraction",
            "method":"投影视图配准，优先取成对中心线；无中心线时由成对轮廓估计。两侧按对称布置。"}


def _brake_bridge(view,raw,back,front,axle,bb,x_sign):
    o,n,l=view["origin"],view["n"],view["l"]
    def uv(p):
        delta=_sub(p,o)
        return _dot(delta,l),_dot(delta,n)
    ua,ub=uv(back)[0],uv(front)[0]
    if ub-ua<65: return None
    cross=[]
    circles=[g for g in raw if g["type"]=="CIRCLE"]
    for g in raw:
        if g["type"]!="LINE":continue
        a,b=uv(g["start_xy"]),uv(g["end_xy"])
        if abs(a[0]-b[0])<.3 and abs(a[1]+b[1])<.8 and a[1]*b[1]<0:
            cross.append(((a[0]+b[0])/2,abs(a[1]-b[1]),g["handle"]))
    for hole in circles:
        u,y=uv(hole["center_xy"])
        hole_dia=2*_circle_radius(hole)
        if not (2<hole_dia<15 and abs(y)<.5 and ua<u<ub):continue
        for left,right in combinations(sorted(cross),2):
            u1,span1,h1=left
            u2,span2,h2=right
            dia=u2-u1
            if (not u1<u<u2 or abs((u1+u2)/2-u)>.4 or not hole_dia+1<dia<38 or
                    min(span1,span2)<dia or max(span1,span2)>view["gap"]+2):continue
            # The transverse barrel appears end-on in the side view. The auxiliary
            # station and the tube diameter must independently agree in both views.
            face=next((g for g in circles if abs(2*_circle_radius(g)-dia)<.3 and
                       abs(uv(g["center_xy"])[0]-u)<.4 and
                       abs(uv(g["center_xy"])[1]-uv(axle)[1])<dia*2),None)
            if face:
                delta=_sub(face["center_xy"],bb)
                return {"type":"round_cross_tube","role":"seatstay","fraction":round((u-ua)/(ub-ua),6),
                        "width_mm":round(dia,4),"height_mm":round(dia,4),"hole_mm":round(hole_dia,4),
                        "span_mm":round((span1+span2)/2,4),"center_xz":[round(x_sign*delta[0],5),round(delta[1],5)],
                        "hole_axis_xz":[round(-x_sign*l[1],7),round(l[0],7)],
                        "method":"辅助视图双横边、中心孔和侧视同站位端圆交叉确认",
                        "handles":[h1,h2,hole["handle"],face["handle"]]}
    return None


def infer_sections(dxf_path, side=None, *, unit_info=None):
    """Return measured values, provenance, optional slot contours and unfolded stay widths."""
    side=side or {}
    scale=side.get("drawing_unit_to_mm",1.)
    dims,texts,raw=_read_annotations(dxf_path,unit_info,geometry_scale=scale)
    values,evidence,sections,assumptions={}, {}, {}, []
    def record(key,value,method,handles,source):
        values[key]=round(float(value),5)
        evidence[key]={"method":method,"handles":list(handles),"source_text":source}
    def assign(key,value):
        if key not in values:
            record(key,value,"assumed",[],"缺少独立尺寸；建模暂定值。")
            assumptions.append(f"{key} = {value} mm 为暂定建模值。")
    head=None
    for d in dims:
        m=re.search(r"Ø\s*(\d+(?:\.\d+)?)\s*[*×x]\s*Ø\s*(\d+(?:\.\d+)?)\s*[*×x]\s*(<>|\d+(?:\.\d+)?)",d["label"],re.I)
        if m:
            inner,outer=sorted((float(m[1])*scale,float(m[2])*scale))
            if 15<=inner<outer<=90 and 30<d["measurement"]<350:
                for key,value in (("head_od",outer),("head_id",inner),("head_length",d["measurement"] if m[3]=="<>" else float(m[3])*scale)):
                    record(key,value,"dimension",[d["handle"]],d["label"])
                head=_mid(d["extension1_xy"],d["extension2_xy"])
                break
    bb=side.get("origin_drawing_xy")
    if bb and scale!=1.:
        bb=[v*scale for v in bb]
    landmarks=side.get("landmarks",{})
    direction=side.get("x_sign",1)
    def world(p):
        return [bb[0]+direction*p[0],bb[1]+p[1]]
    axle=world(landmarks["rear_axle"]) if bb and "rear_axle" in landmarks else None
    if (not bb or not axle) and head:
        rc=next((d for d in dims if re.search(r"\bRC\s*=",d["label"],re.I) and d["extension1_xy"] and d["extension2_xy"]),None)
        if rc: bb,axle=sorted((rc["extension1_xy"],rc["extension2_xy"]),key=lambda p:math.dist(head,p))
    if not bb or not axle: raise ValueError("未定位五通和后轴，无法建立横向配准。")
    source_rings=raw if scale!=1. else _around(dxf_path,bb)
    rings=sorted((_circle_radius(g),g["handle"]) for g in source_rings
                 if g["type"]=="CIRCLE" and math.dist(g["center_xy"],bb)<.8 and 10<_circle_radius(g)<40)
    pair=next(((p,q) for p,q in combinations(rings,2) if .6<q[0]-p[0]<7),None)
    if pair:
        for key,(r,h) in zip(("bb_id","bb_od"),pair):
            record(key,2*r,"geometry",[h],"五通基准中心的嵌套同心圆")
    label_dims=[d for d in dims if d["extension1_xy"] and d["extension2_xy"]]
    selected=side.get("dimensions",{}).get("bb_od")
    witnessed=[(r,h) for r,h in rings if selected is not None and abs(2*r-selected)<.12]
    if witnessed and "bb_od" not in values:
        record("bb_od",2*witnessed[0][0],"model_selected_geometry",[h for _,h in witnessed],
               "模型选定的外径与五通基准处的同心实测外圆吻合。")
    shell=_shell_width(label_dims,raw,values.get("bb_od"))
    if shell:
        width,handles,observed=shell
        record("bb_width",width,"dimension_and_contours",handles,
               f"外径和宽度标注共用角点，辅助视图中两平行五通端面的实测间距为 {observed:.3f} mm。")
    seat=world(landmarks["seat_top"]) if "seat_top" in landmarks else None
    if seat is None and head:
        candidates=[d for d in label_dims if 90<d["measurement"]<650 and
                    min(math.dist(bb,d[k]) for k in ("extension1_xy","extension2_xy"))<1.]
        candidates=[p for d in candidates for p in (d["extension1_xy"],d["extension2_xy"])
                    if p[1]>bb[1]+80 and (p[0]-bb[0])*(head[0]-bb[0])<0]
        if candidates: seat=max(candidates,key=lambda p:p[1])
    materials=[]
    for label,anchor,h in texts:
        if not anchor:continue
        m=re.search(r"Ø\s*(\d+(?:\.\d+)?)\s*[*×x]\s*(\d+(?:\.\d+)?)\s*T",label,re.I)
        if m:
            oval=re.search(r"OVAL\s*\(?\s*(\d+(?:\.\d+)?)\s*[*×x]\s*(\d+(?:\.\d+)?)",label,re.I)
            diam,wall=float(m[1])*scale,float(m[2])*scale
            hgt,wid=sorted((float(v)*scale for v in oval.groups()),reverse=True) if oval else (diam,diam)
            materials.append((anchor,diam,hgt,wid,wall,h,label))
        ream=re.search(r"(?:铰孔|鉸孔)\s*Ø\s*(\d+(?:\.\d+)?)\s*[*×x]\s*(\d+(?:\.\d+)?)",label,re.I)
        if ream:
            record('seat_ream_dia',float(ream[1])*scale,"text",[h],label)
            record('seat_ream_depth',float(ream[2])*scale,"text",[h],label)
    if seat and materials:
        anchor,diam,hgt,wid,wall,h,label=min(materials,key=lambda v:_dist_segment(v[0],bb,seat))
        if _dist_segment(anchor,bb,seat)<50:
            record("seat_od",diam,"text_near_axis",[h],label)
            record("seat_wall",wall,"text_near_axis",[h],label)
    if seat:
        for role,front,other in (("chainstay",bb,seat),("seatstay",seat,bb)):
            segment=_sub(front,axle)
            candidates=[m for m in materials if .05<_dot(_sub(m[0],axle),segment)/_dot(segment,segment)<.85
                        and _dist_segment(m[0],axle,front)<_dist_segment(m[0],axle,other)]
            if candidates:
                anchor,diam,hgt,wid,wall,h,label=min(candidates,key=lambda m:_dist_segment(m[0],axle,front))
                if _dist_segment(anchor,axle,front)<45:
                    sections[role]={"height":hgt,"width":wid,"wall":wall,"od":diam,"handles":[h],
                                    "method":"text_near_axis","source_text":label}
    profile=_dropout(dxf_path,axle,scale)
    if profile:
        record("dropout_slot",profile["axle_mark_diameter"],"geometry",[profile["axle_handle"]],"轴槽内的后轴定位圆直径")
        slot=[d for d in label_dims if 4<d["measurement"]<18 and
              max(math.dist(d[k],axle) for k in ("extension1_xy","extension2_xy"))<35]
        if slot:
            d=min(slot,key=lambda d:abs(d["measurement"]-values['dropout_slot']))
            if abs(d["measurement"]-values['dropout_slot'])<1.:
                record("dropout_slot_annotation",d["measurement"],"dimension",[d["handle"]],"侧视开口宽度标注")
                if abs(d["measurement"]-values['dropout_slot'])>.05:
                    assumptions.append(f"图面轴槽标注 {d['measurement']:.2f} mm 与叉片块轴心圆 {values['dropout_slot']:.2f} mm 有差异，轮廓采用块内原曲线。")
    if not profile:
        slots=[s for s in _slot_stations(label_dims,raw) if math.dist(s["center_xy"],axle)<.3]
        if len(slots)==1:
            s=slots[0]
            record("dropout_slot",s["value_mm"],"dimension_and_contours",s["handles"],
                   "后轴基准圆与被宽度标注定位的两条平行槽壁相切。")
    views=_projection_views(dims,raw)
    paths={}
    bridges=[]
    if (views and max(v["gap"] for v in views)-min(v["gap"] for v in views)<.3
            and max(v["thickness"] for v in views)-min(v["thickness"] for v in views)<.2):
        v=views[0]
        record("rear_spacing",v["gap"],"dimension", [q["handles"][0] for q in views],"连接两片后叉片内侧边缘的横向尺寸")
        record("dropout_thickness",v["thickness"],"geometry",v["handles"],"开档尺寸两端处的同站位内外侧边、端部封边或板厚标注")
        for v in views:
            ends={"chainstay":bb}
            if seat: ends["seatstay"]=seat
            role,front=max(ends.items(),key=lambda pair:_dot(v["l"],_unit(_sub(pair[1],axle))))
            if _dot(v["l"],_unit(_sub(front,axle)))<.96: continue
            member=next((m for m in side.get("members",[]) if m.get("role")==role and len(m.get("path",[]))>=2),None)
            back=axle
            if member:
                back,front=sorted([world(member['path'][i]) for i in (0,-1)],key=lambda p:math.dist(p,axle))
            found=_transverse(v,raw,back,front)
            if found: paths[role]=found
            if role=="seatstay":
                bridge=_brake_bridge(v,raw,back,front,axle,bb,direction)
                if bridge: bridges.append(bridge)
    from frame_stay_end_sections import infer_stay_ends, taper_annotations
    taper_notes=taper_annotations(dxf_path) if scale==1. else []
    stay_ends=infer_stay_ends({**side,"origin_drawing_xy":bb},raw,views,taper_notes)
    for role,section in stay_ends.items():
        assumptions.append(f"{role}："+section["assumption"])
    for key,val in (("bb_width",68),("bb_od",45),("bb_id",40),("dropout_thickness",4),
                    ("dropout_slot",10),("rear_spacing",120),("seat_od",28.6),("seat_wall",1.5)):
        assign(key,val)
    return {"values":values,"evidence":evidence,"sections":sections,"transverse_paths":paths,"stay_ends":stay_ends,"bridges":bridges,
            "dropout_profile":profile,"assumptions":assumptions}
