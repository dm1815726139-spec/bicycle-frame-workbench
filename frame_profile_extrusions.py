"""Resolve model-selected planar profiles against the current drawing's two views."""
from collections import defaultdict
import math
import re

from frame_agent_evidence import drawing_snapshot
from frame_detail_profiles import _scope, _visible
from frame_infer_sections import _at


REFERENCE = {"type":"string","pattern":"^[0-9A-Fa-f]{1,32}([@#][0-9]{1,6})?$"}
CONTOUR = {"type":"array","items":REFERENCE,"minItems":1,"maxItems":96}
PROFILE_EXTRUSION_SCHEMA = {
    "type":"object","additionalProperties":False,
    "properties":{
        "placement":{"type":"object","additionalProperties":False,
                     "properties":{"thickness_mm":{"type":"number","exclusiveMinimum":0},
                                   "y_offset_mm":{"type":"number"},
                                   "reason":{"type":"string","minLength":1,"maxLength":600}},
                     "required":["thickness_mm","y_offset_mm","reason"],
                     "description":"可选的模型解释横向位置和厚度，单位mm。用于原图可定轮廓但没有独立端视的附件；该定位始终标为待核，不能冒充独立图证。与axis/span定位二选一。"},
        "name":{"type":"string","minLength":1,"maxLength":80},
        "outline":CONTOUR,
        "holes":{"type":"array","items":CONTOUR,"maxItems":16},
        "span":dict(REFERENCE,description="第二视图的横向厚度端边或无覆盖的线性标注。"),
        "axis":dict(REFERENCE,description="该视图的车架中面中心线。所选 datum_end 必须能对应侧视的实际基准。"),
        "datum":{"type":"string","enum":["bb","rear_axle","head_top","head_bottom","seat_top","seat_bottom"]},
        "datum_end":{"type":"string","enum":["start","end"]},
        "station_direction":{"type":"string","enum":["+x","-x","+z","-z"]},
        "left_in_view":{"type":"string","enum":["left","right"],
                        "description":"从 datum_end 沿轴看，纸面哪侧对应骑手左侧（+Y）。"},
        "hand_labels":{"type":"array","items":REFERENCE,"minItems":2,"maxItems":2,
                       "description":"可选。辅助视图标出左、右侧的两个独立文字句柄，顺序为 L、R。"},
        "reads_as":{"type":"string","enum":["round_tube","plate","other"],
                    "description":"当所选轮廓呈等距双壁带（间距恒定、无孔、壁线占周长主导）时必填，用来说明按圆管还是板材理解。"},
        "reason":{"type":"string","minLength":1,"maxLength":600}
    },
    "required":["name","outline","holes","reason"],
    "description":"任意命名的横向等厚构件。主侧视闭合外边界和贯孔用可见原图 LINE/ARC/CIRCLE/多段线；"
                  "若轮廓是间距等于外径的两条壁线（本图把圆管画成双壁），先按圆管判断，确需按板材时用 reads_as 说明；"
                  "ref 是句柄或 句柄@occurrence（从0）。轮廓中的多段线引用自动代表当前放置的整条线。"
                  "辅助视图以中面中心线端点对应 datum 定位，span 的站位须与该构件重合；reason 说明视图配准、厚度和安装侧的图证。"
}


def _require(ok, message):
    if not ok:
        raise ValueError(message)


def _references(rows):
    lookup=defaultdict(list)
    for row in rows:
        lookup[row["handle"].upper()].append(row)
    return lookup


def _select(lookup, ref, *, expand=False):
    match=re.fullmatch(r"([0-9a-fA-F]{1,32})(?:[@#]([0-9]{1,6}))?",ref)
    _require(match,f"无效图元引用 {ref}。")
    handle,index=match.groups()
    rows=lookup.get(handle.upper(),[])
    _require(rows,f"找不到图元 {ref}。")
    if index is None:
        if expand and len({_scope(r) for r in rows})==1 and rows[0]["type"] in ("LWPOLYLINE","POLYLINE"):
            return rows
        _require(len(rows)==1,f"图元 {ref} 多次出现，请指定已浏览的句柄@occurrence。")
        return rows
    _require(int(index)<len(rows),f"图元 {ref} 没有该 occurrence。")
    row=rows[int(index)]
    if expand and row["type"] in ("LWPOLYLINE","POLYLINE"):
        return [r for r in rows if _scope(r)==_scope(row)]
    return [row]


def _mm(edges, side):
    origin=side["origin_drawing_xy"]
    sx=side["x_sign"]*side["drawing_unit_to_mm"]
    sz=side["z_sign"]*side["drawing_unit_to_mm"]
    return [{key:([(p[0]-origin[0])*sx,(p[1]-origin[1])*sz] if isinstance(p,(list,tuple)) else p)
             for key,p in edge.items()} for edge in edges]


def _to_edges(row):
    _require(_visible(row) and row["type"] in ("LINE","ARC","CIRCLE","LWPOLYLINE","POLYLINE"),
             f"{row['handle']} 不是可见的直边或圆弧轮廓。")
    if "cos_axis_xy" not in row:
        return [{"start":row["start_xy"],"end":row["end_xy"]}]
    a,b=row["cos_axis_xy"],row["sin_axis_xy"]
    ra,rb=math.hypot(*a),math.hypot(*b)
    _require(ra>0 and math.isclose(ra,rb,rel_tol=1.e-6,abs_tol=1.e-7) and
             abs(a[0]*b[0]+a[1]*b[1])<=1.e-6*ra*rb,
             f"{row['handle']} 为椭圆投影，目前只支持真实圆弧。")
    count=2 if row["type"]=="CIRCLE" else 1
    return [{"start":_at(row,i/count),"mid":_at(row,(i+.5)/count),"end":_at(row,(i+1)/count)}
            for i in range(count)]


_JOIN_MM = .0005


def _order_loop(edges, join_tolerance=_JOIN_MM):
    """Consume exactly one simple cycle. Reject branches, duplicates and disconnected loops."""
    _require(2<=len(edges)<=512,"闭环边数无效。")
    at=[]
    incidence=defaultdict(list)
    ends=[]
    for i,e in enumerate(edges):
        vertices=[]
        for key in ("start","end"):
            point=e[key]
            near=[j for j,p in enumerate(at) if math.dist(point,p)<=join_tolerance]
            _require(len(near)<=1,"轮廓端点有多个相邻节点。")
            if not near:
                near=[len(at)];at.append(point)
            j=near[0];vertices.append(j);incidence[j].append(i)
        _require(vertices[0]!=vertices[1],"轮廓中有零长或退化边。")
        ends.append(vertices)
    _require(all(len(ids)==2 for ids in incidence.values()),"所选轮廓未闭合或存在支路、重复边。")
    result=[];used=set();vertex=ends[0][0];first=vertex
    while len(used)<len(edges):
        pending=[i for i in incidence[vertex] if i not in used]
        _require(pending,"选中多个独立闭环，请分别指定外环和各内孔。")
        i=pending[0];used.add(i)
        e=dict(edges[i]);a,b=ends[i]
        if vertex==b:
            a,b=b,a
        e.update(start=at[a],end=at[b])
        result.append(e);vertex=b
    _require(vertex==first,"所选轮廓未闭合。")
    return result


def _samples(edge):
    if "mid" not in edge:
        return [edge["start"],edge["end"]]
    a,b,c=edge["start"],edge["mid"],edge["end"]
    ux,uy=b[0]-a[0],b[1]-a[1]
    vx,vy=c[0]-a[0],c[1]-a[1]
    det=2*(ux*vy-uy*vx)
    _require(abs(det)>1.e-10,"圆弧三个点共线或退化。")
    u2,v2=ux*ux+uy*uy,vx*vx+vy*vy
    cx=a[0]+(u2*vy-v2*uy)/det
    cy=a[1]+(ux*v2-vx*u2)/det
    radius=math.hypot(a[0]-cx,a[1]-cy)
    start,mid,end=[math.atan2(p[1]-cy,p[0]-cx) for p in (a,b,c)]
    sweep=(end-start)%math.tau
    if (mid-start)%math.tau>sweep: sweep-=math.tau
    n=max(4,min(512,math.ceil(abs(sweep)/max(.001,2*math.acos(max(-1,1-.01/radius))))))
    return [a,*[[cx+radius*math.cos(start+sweep*i/n),cy+radius*math.sin(start+sweep*i/n)] for i in range(1,n)],c]


def _points(loop):
    return [p for edge in loop for p in _samples(edge)[:-1]]


def trace_outline_evidence(scan, rows, args):
    """Follow the selected visible edges within one placed instance, before any 3D plan."""
    from frame_infer_sections import _area
    from frame_source_contours import _is_simple, _segments
    from frame_units import CAD_UNITS

    refs = args.get("outline")
    _require(set(args) == {"mode", "outline"} and isinstance(refs, list) and 1 <= len(refs) <= 32
             and all(isinstance(ref, str) for ref in refs), "trace_outline 需要 1 至 32 个 outline 引用。")
    lookup = _references(rows)
    selected = []
    for ref in refs:
        if not scan["complete_scan"]:
            _require("@" in ref or "#" in ref, "本次扫描不完整，请指定已读到的 句柄@occurrence。")
        group = _select(lookup, ref, expand=True)
        _require(scan["complete_scan"] or group[0]["type"] not in ("LWPOLYLINE", "POLYLINE"),
                 "本次扫描不完整，无法确认该放置下多段线的全部分段。")
        selected.extend(group)
        _require(len(selected) <= 256, "所选轮廓超过 256 个分段，请缩小范围。")
    _require(len(set(map(id, selected))) == len(selected), "同一放置的边被重复选入，请核对句柄和实例。")
    _require(len({_scope(row) for row in selected}) == 1, "一圈边须来自同一图块放置，不可跨实例拼接。")
    unit = CAD_UNITS.get(scan.get("units_code"))
    scale = unit[1] if unit else 1.0
    join = _JOIN_MM if unit else 1e-7
    edges = []
    perimeter = 0.0
    origin = selected[0]["bounds_xy"][:2]
    for row in selected:
        for index, raw in enumerate(_to_edges(row)):
            local = {k: [(v-o)*scale for v, o in zip(p, origin)] for k, p in raw.items()}
            edges.append(dict(local, handle=row["handle"], occurrence=row["occurrence"], piece=index))
        perimeter += (math.hypot(*row["cos_axis_xy"])*row["sweep_rad"] if "cos_axis_xy" in row else
                      math.dist(row["start_xy"], row["end_xy"]))
    result = {"mode":"trace_outline", "unit": unit[0] if unit else "drawing_unit",
              "join_tolerance": join/scale, "source_edges": len(selected),
              "placement": [{"handle":h, "row":r, "column":c} for h,r,c in _scope(selected[0])],
              "bounds_xy":[op(row["bounds_xy"][i] for row in selected)
                           for i, op in enumerate((min,min,max,max))],
              "perimeter_if_closed": None,
              "scope":"仅核查所选实线在当前放置的二维轮廓。零件归属、孔或凸台、厚度及三维连接需要其他视图。"}
    try:
        loop = _order_loop(edges, join)
    except ValueError as error:
        endpoints = [(i, side, e[side]) for i, e in enumerate(edges) for side in ("start", "end")]
        loose = []
        for i, side, xy in endpoints:
            adjacent = sum(math.dist(xy, other) <= join for j, _, other in endpoints if i != j)
            if adjacent != 1 and len(loose) < 12:
                loose.append({"handle":edges[i]["handle"], "occurrence":edges[i]["occurrence"],
                              "point":side, "xy":[v/scale+o for v,o in zip(xy,origin)],
                              "other_endpoints_in_tolerance":adjacent})
        result.update(status="not_one_cycle", reason=str(error), suspect_endpoints=loose)
        if len(loose) == 2 and all(p["other_endpoints_in_tolerance"] == 0 for p in loose):
            result["open_end_separation"] = math.dist(loose[0]["xy"], loose[1]["xy"])
        return result
    samples = _points(loop)
    # A crossing of straight edges is exact. For curved edges this is a sampled check.
    checked = len(samples) <= 8192
    crosses = checked and not _is_simple(_segments(samples))
    area = _area(samples) if checked and not crosses else None
    order = [{"handle":e["handle"], "occurrence":e["occurrence"], "piece":e["piece"]} for e in loop[:64]]
    result.update(status="crossing_in_sampled_outline" if crosses else "endpoint_cycle", order=order,
                  order_truncated=len(loop)>len(order), sampled_crossing_check=checked)
    if area is not None and area <= join*join:
        result.update(status="degenerate_outline", reason="所选边折返或围成的面积小于接缝容差的平方。")
    elif not crosses:
        result["perimeter_if_closed"] = perimeter
        if area is not None:
            result["sampled_area"] = area/(scale*scale)
    return result


def _span_points(row,scale):
    if row["type"]=="DIMENSION":
        text=(row.get("label_override") or "").strip()
        points=row.get("extension_points_xy",[])
        val=row.get("measurement_in_definition")
        _require(text in ("","<>") and len(points)==2 and isinstance(val,(int,float)) and
                 math.isclose(math.dist(*points),val,rel_tol=1.e-5,abs_tol=.02/scale),
                 "厚度标注须有两条界线、无覆盖文字，且读数与实量相符。")
        return points
    _require(row["type"] in ("LINE","LWPOLYLINE","POLYLINE") and "cos_axis_xy" not in row and _visible(row),
             "span 应为实际横向端边或线性尺寸。")
    return row["start_xy"],row["end_xy"]


def _resolve(lookup,side,p):
    from frame_infer_sections import _inside
    scale=side["drawing_unit_to_mm"]
    _require(scale>0 and math.isfinite(scale),"需要当前原图的长度单位与侧视配准。")
    if side.get("evidence",{}).get("revision"):
        raise ValueError("当前选中单独版次，其辅助视图尚未绑定同一版次。")
    source_rows=[];loops=[];selected=set();row_roles=[]
    for loop_index,refs in enumerate([p["outline"],*p["holes"]]):
        rows=[row for ref in refs for row in _select(lookup,ref,expand=True)]
        _require(len({id(r) for r in rows})==len(rows) and not selected.intersection(id(r) for r in rows),
                 "轮廓或孔重复引用同一条边。")
        selected.update(id(r) for r in rows)
        source_rows.extend(rows)
        row_roles.extend("outline" if loop_index==0 else "hole" for _ in rows)
        _require(len({_scope(r) for r in rows})==1,"单一环混用了不同图块放置。")
        loops.append(_order_loop(_mm([edge for row in rows for edge in _to_edges(row)],side)))
    bounds=side.get("evidence",{}).get("view_bounds")
    if bounds:
        _require(all(r["bounds_xy"][0]>=bounds[0]-.02/scale and r["bounds_xy"][1]>=bounds[1]-.02/scale and
                     r["bounds_xy"][2]<=bounds[2]+.02/scale and r["bounds_xy"][3]<=bounds[3]+.02/scale
                     for r in source_rows),"轮廓不在方案登记的主侧视范围内。")
    else:
        pts=list(side["landmarks"].values())+[q for m in side.get("members",[]) for q in m["path"]]
        margin=max(side.get("dimensions",{}).get(k,0) for k in ("head_od","seat_od","bb_od"))
        _require(all(min(q[k] for q in pts)-margin<=a[k]<=max(q[k] for q in pts)+margin
                     for a in _points(loops[0]) for k in (0,1)),"轮廓超出模型已配准侧视包络；请显式选择侧视边界。")
    outer=_points(loops[0])
    _require(all(_inside(q,outer) for hole in loops[1:] for q in _points(hole)),"内孔不在所选外环内部。")
    if 'placement' in p:
        _require(not any(key in p for key in ('axis','span','datum','datum_end','station_direction','left_in_view','hand_labels')),
                 '解释定位与独立辅助视图定位不能混用。')
        thickness=p['placement']['thickness_mm'];offset=p['placement']['y_offset_mm']
        _require(math.isfinite(thickness) and math.isfinite(offset),'横向位置及厚度须为有限数值。')
        from frame_tube_reading import require_reading
        known=[(key,value) for key,value in (side.get('dimensions') or {}).items()
               if isinstance(value,(int,float)) and any(tag in key for tag in ('od','width','height','dia','bore'))]
        reading=require_reading(p,_mm([{**edge,'handle':row['handle']} for row,role in zip(source_rows,row_roles)
                                      if role=='outline' for edge in _to_edges(row)],side),
                                thickness_mm=thickness,holes=len(loops)-1,known=known)
        refs=[{'handle':r['handle'],'occurrence':r['occurrence'],'role':role,
               'placement':[{'handle':h,'row':row,'column':col} for h,row,col in _scope(r)]}
              for r,role in zip(source_rows,row_roles)]
        item={'name':p['name'],'kind':'side_profile_extrusion','outer':loops[0],'holes':loops[1:],
              'y_min_mm':offset-thickness/2,'y_max_mm':offset+thickness/2,'thickness_mm':thickness,
              'station_mm':sum(q[0] for q in outer)/len(outer),'reason':p['reason'],
              'handles':list(dict.fromkeys(r['handle'] for r in refs)),'source_refs':refs,
              'registration':{'lateral_basis':'model_interpreted','placement':p['placement'],
                              'thickness_basis':'model_interpreted'},
              'assumptions':['附件厚度与横向站位为模型解释，须核对装配。'+p['placement']['reason']]}
        if reading:
            item['tube_reading']=reading
            item['assumptions'].append('轮廓呈等距双壁带，已按 reads_as=' + reading['chosen'] + ' 判读。')
        return item
    _require(all(key in p for key in ('axis','span','datum','datum_end','station_direction','left_in_view')),
             '请提供完整辅助视图定位，或显式placement解释厚度与横向位置。')
    axis,=_select(lookup,p["axis"]); span,=_select(lookup,p["span"])
    _require(id(axis) not in selected and id(span) not in selected and axis is not span,
             "厚度与横向定位需要独立于主视轮廓的辅助视图。")
    _require(axis["type"] in ("LINE","LWPOLYLINE","POLYLINE") and "cos_axis_xy" not in axis,
             "中面基准轴须为直线。")
    style=' '.join(str(axis.get(k,'')) for k in ('layer','effective_layer','linetype','effective_linetype')).upper()
    _require(any(tag in style for tag in ('CENTER','CENTRE','中心','中线','軸線','轴线','AXIS','ISO04')),
             "辅助视图的中面轴缺少中心线型或图层依据。")
    start,end=axis["start_xy"],axis["end_xy"]
    if p["datum_end"]=="end": start,end=end,start
    length=math.dist(start,end)
    _require(length*scale>.001,"辅助视图基准轴退化。")
    direction=[(end[i]-start[i])/length for i in (0,1)]
    normal=[-direction[1],direction[0]]
    ab=_span_points(span,scale)
    if bounds:
        def within_view(p):
            return bounds[0]<=p[0]<=bounds[2] and bounds[1]<=p[1]<=bounds[3]
        _require(not all(within_view(q) for q in [start,end,*ab]),
                 "厚度端边及其中心线全部落在已选主侧视范围内，不能作为独立横向投影。请核对视图边界和厚度来源。")
    def project(pt,d):
        return sum((c-o)*v for c,o,v in zip(pt,start,d))*scale
    stations=[project(q,direction) for q in ab]
    hand=1 if p["left_in_view"]=="left" else -1
    ys=[project(q,normal)*hand for q in ab]
    thickness=abs(ys[1]-ys[0])
    _require(thickness>.001 and abs(stations[0]-stations[1])<=max(.02,thickness*1.e-4),
             "厚度界点未沿视图横向排列。")
    _require(-.05<=sum(stations)/2<=length*scale+.05,"厚度界点超出中面轴显示的站位范围。")
    ax=0 if p["station_direction"][1]=='x' else 1
    pos=side["landmarks"][p["datum"]][ax] + (1 if p["station_direction"][0]=='+' else -1)*sum(stations)/2
    _require(min(q[ax] for q in outer)-.05<=pos<=max(q[ax] for q in outer)+.05,
             "辅助视图所量厚度的站位与主视轮廓不相交，不能将此尺寸套到该轮廓。")
    labels=[]
    if p.get("hand_labels"):
        from frame_agent_plan import _plain
        labels=[_select(lookup,ref)[0] for ref in p["hand_labels"]]
        marks=[]
        for row,allowed in zip(labels,({"L","LEFT","左","左侧","左側"},{"R","RIGHT","右","右侧","右側"})):
            _require(row["type"] in ("TEXT","MTEXT","ATTRIB") and _plain(row).strip().upper() in allowed and "anchor_xy" in row,
                     "手性标记需依次引用辅助视图实际 L、R 文字。")
            marks.append([project(row["anchor_xy"],d) for d in (direction,normal)])
        left,right=marks
        _require(hand*left[1]>0>hand*right[1] and abs(left[0]-right[0])<abs(left[1]-right[1]) and
                 all(-abs(left[1]-right[1])<=station<=length*scale+abs(left[1]-right[1]) for station,_ in marks),
                 "L/R 字标与所申报的辅助视图/安装方向不符。")
    side_basis=("centered" if abs(sum(ys))<=.02 else "source_side_labels" if labels else "model_interpreted")
    registration={k:p[k] for k in ("axis","span","datum","datum_end","station_direction","left_in_view")}
    registration.update(lateral_basis=side_basis,hand_labels=p.get("hand_labels",[]),
                        span_association="model_selected_at_matching_station")
    placed_refs=[{"handle":r["handle"],"occurrence":r["occurrence"],"role":role,
                  "placement":[{"handle":h,"row":row,"column":col} for h,row,col in _scope(r)]}
                 for r,role in zip([*source_rows,axis,span,*labels],[*row_roles,"axis","span",*(["hand_label"]*len(labels))])]
    source_handles=list(dict.fromkeys(h for ref in placed_refs for h in
                                      [ref["handle"],*[node["handle"] for node in ref["placement"]]]))
    return {"name":p["name"],"kind":"side_profile_extrusion","outer":loops[0],"holes":loops[1:],
            "y_min_mm":min(ys),"y_max_mm":max(ys),"thickness_mm":thickness,
            "station_mm":pos,"reason":p["reason"],
            "handles":source_handles,"source_refs":placed_refs,
            "registration":registration}


def resolve_extrusions(dxf,side,proposals):
    from frame_agent_plan import _schema
    _require(isinstance(proposals,list) and len(proposals)<=24,"最多提交 24 件。")
    if not proposals: return []
    _,rows=drawing_snapshot(dxf)
    lookup=_references(rows)
    result=[]
    occupied=defaultdict(list)
    for i,p in enumerate(proposals,1):
        _schema(p,PROFILE_EXTRUSION_SCHEMA,f"profiles[{i}]")
        item=_resolve(lookup,side,p)
        # A reversed contour or a different part name does not create a second
        # physical plate. Keep legitimately separate transverse installations.
        outline=[]
        for edge in item["outer"]:
            tips=sorted(tuple(round(c,5) for c in edge[key]) for key in ("start","end"))
            mid=tuple(round(c,5) for c in edge.get("mid",()))
            outline.append((*tips,mid))
        signature=tuple(sorted(outline))
        for other in occupied[signature]:
            overlap=min(item["y_max_mm"],other["y_max_mm"])-max(item["y_min_mm"],other["y_min_mm"])
            _require(overlap<=.001,"同一空间已经申报该外轮廓，请合并其内孔或核对两个实际安装位置。")
        occupied[signature].append(item)
        result.append(item)
    _require(len({p["name"] for p in result})==len(result),"构件名称重复。")
    return result
