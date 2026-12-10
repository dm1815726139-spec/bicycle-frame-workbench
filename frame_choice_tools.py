"""Compact source-evidence cards and a mechanical notation for model-authored frame plans."""
import math
import re
from collections import Counter, defaultdict

from frame_agent_evidence import _edge_style,drawing_snapshot,section_extent_pairs


def _object(properties,required=()):
    return {"type":"object","properties":properties,"required":list(required),"additionalProperties":False}


def _array(items,n=0,k=32):
    return {"type":"array","items":items,"minItems":n,"maxItems":k}


_STRING={"type":"string","minLength":1,"maxLength":1200}
_FAMILIES=("overview","axes","anchors","notes","pairs","rings","wall_runs")
CARDS_SCHEMA=_object({"family":{"type":"string","enum":list(_FAMILIES)},
                     "bounds":dict(_array({"type":"number"},4,4),description="原图世界坐标 WCS [xmin,ymin,xmax,ymax]，和 survey_drawing 的 bounds 一致。"),
                     "coordinates":{"type":"string","enum":["wcs","relative"],"description":"默认 wcs，卡片点可直接用于 bounds。relative 显示相对全图固定原点的位移。"},
                     "offset":{"type":"integer","minimum":0},"limit":{"type":"integer","minimum":1,"maximum":32}})
_FIELDS=("head_od","head_id","seat_od","seat_wall","bb_width","bb_od","bb_id","rear_spacing","dropout_thickness","dropout_slot")
_PROFILE=_object({key:_STRING for key in ("stock","oval","w","h","wall","same")} | {"round":{"type":"boolean"}})
_PROFILE["description"]="stock 读料管；成形尺寸的 w、h 按侧视方向分别选择注记 A.extent1 / A.extent2（原文顺序）。"
_END_REFS=_object({"handles":_array(_STRING,2,12),"reason":_STRING},["handles","reason"])
_TUBE=_array({"oneOf":[_STRING,_PROFILE]},3,4)
_REASON=dict(_STRING,description="用中文说明为何这些节点与管件属于所选车架。")
CHOICES_SCHEMA=_object({
    "end_evidence":_object({"seat":_END_REFS,"head":_END_REFS}),
    "reason":_REASON,"marks":dict(_array(_STRING,6,6),description="依序 bb,rear_axle,head_bottom,head_top,seat_bottom,seat_top。圆心用 .c；线段用 .s/.e/.mid；尺寸界点用 .e1/.e2。界点若落在面边角，实体横线.mid 才是该端面中点。"),
    "dims":dict(_object({key:_STRING for key in ("head","seat",*_FIELDS)}),
                description="先放 head（内外径×长度注记的裸句柄）和 seat（外径×壁厚注记的裸句柄）。它们各提供两项截面量，不可再重复提交。其余键均为可选的独立尺寸证据：仅有可靠测量时添加，例如线长 A.length、整圆 B.diameter、轮廓对 A+B.spacing。若某个附加尺寸被退回，可去掉该项重新提交并检查工具从辅助视图量得的尺寸。"),
    "tubes":dict(_array(_TUBE,1,24),description="每根 [类别,路径,截面,可选判读]。类别 top/down/curved/brace/chainstay/seatstay。头管、座管、五通已由 marks 和 dims 构造，不在 tubes 中重复列出。连续中心线用 A;B;C，按连接顺序列出直线、圆弧或多段线子段 A@0;A@1。工具对齐重合端点，-B 可指定反向。A+B 专用于同段管的两条平行或同心轮廓。arc3(A.s|B.mid|C.e) 为三点圆弧。截面 A 指圆料注记，A:oval1 或 A:oval2 从同一注记选侧视高度为第1或第2轴；A/B:oval1 指圆料 A 与单独的椭圆注记 B。"),
    "unknowns":_array(_STRING),"bounds":dict(_array({"type":"number"},4,4),description="可选侧视区域，始终使用原图 WCS [xmin,ymin,xmax,ymax]。"),
    "revision":_STRING,"revision_text":_STRING,
    "drawing_units":{"type":"string","enum":["mm","cm","m","in","ft"]},"units_text":_STRING},
    ["reason","marks","dims","tubes","unknowns"])

_HEX=re.compile(r"#?([0-9a-f]{1,32})(?:@(\d{1,3}))?",re.I)
_POINT={"s":"start","e":"end","m":"mid","c":"center","a":"anchor","e1":"extension1","e2":"extension2"}
_POINT.update({v:v for v in tuple(_POINT.values())})
_ROLES={"top":"main","down":"main","curved":"main","brace":"brace","chainstay":"chainstay","seatstay":"seatstay"}
_LABELS={"top":"Upper tube","down":"Down tube","curved":"Curved member","brace":"Diagonal brace",
         "chainstay":"Chain stays","seatstay":"Seat stays"}
_DIM_METHODS={"dimension","diameter","length","spacing","stock_od","stock_wall","head_inner","head_outer","ellipse_width","ellipse_height","extent1","extent2"}


def _require(condition,message):
    if not condition:
        raise ValueError(message)


def _entity(text):
    match=_HEX.fullmatch(text.strip()) if isinstance(text,str) else None
    _require(match,f"图元短码 {text!r} 无效。这里填写裸句柄或 句柄@出现序号；点后缀仅用于 marks、pts、arc3 等选点处。")
    h,i=match.groups()
    return h.upper() if i is None else {"handle":h.upper(),"occurrence":int(i)}


def _ref(text):
    ent=_entity(text)
    return {"handle":ent} if isinstance(ent,str) else ent


def _point(text):
    for prefix,out in (("mid(","midpoint"),("cross(","intersection")):
        if text.startswith(prefix) and text.endswith(")"):
            parts=text[len(prefix):-1].split(",")
            _require(len(parts)==2,"mid / cross 需要两个引用。")
            return {out:[(_entity(p) if out=="intersection" else _point(p.strip())) for p in parts]}
    src,sep,which=text.strip().rpartition(".")
    _require(sep and which.lower() in _POINT,f"无法识别点 {text}。线段用 .s/.e/.mid，圆心用 .c，POINT 用 .a；.e1/.e2 仅用于带两条尺寸界线的标注。")
    return {**_ref(src),"point":_POINT[which.lower()]}


def _measure(text):
    src,_,how=text.strip().rpartition(".")
    _require(how in _DIM_METHODS,f"量测 {text} 应指定 .length/.diameter/.dimension/.spacing 等方法。")
    if how=="spacing":
        pair=src.split("+")
        _require(len(pair)==2,"spacing 需要两个边界句柄。")
        return {"handles":[_entity(h) for h in pair],"measure":how}
    return {**_ref(src),"measure":how}


def _route(text):
    out=[]
    for token in text.split(";"):
        token=token.strip()
        reverse=token.startswith("-")
        body=token[1:] if reverse else token
        if body.startswith(("arc3(","pts(")) and body.endswith(")"):
            name,_,inside=body.partition("(")
            # Use | between points so their own mid/cross expressions may contain commas.
            points=inside[:-1].split("|")
            seg={"kind":"arc3" if name=="arc3" else "points","points":[_point(p) for p in points]}
        elif "+" in body:
            pair=body.split("+")
            _require(len(pair)==2,"轮廓对需要两个句柄。")
            seg={"kind":"paired_contours","handles":[_entity(k) for k in pair]}
        else:
            seg={"kind":"centerline","handles":[_entity(body)]}
        if reverse:
            seg["reverse"]=True
        out.append(seg)
    return out


def _profile(p,names):
    if isinstance(p,str):
        if p=="round":
            return {"round_from_side":True}
        base,sep,axis=p.partition(":")
        stock,divider,oval=base.partition("/")
        out={"stock_text":_entity(stock)}
        if sep:
            _require(axis in ("oval1","oval2"),"椭圆截面写成 料注句柄:oval1 或 :oval2。")
            out.update(oval_text=_entity(oval if divider else stock),oval_side_height="first" if axis=="oval1" else "second")
        else:
            _require(not divider,"提供单独的椭圆标注后应指定 :oval1 或 :oval2。")
        return out
    out={}
    for k,v in p.items():
        if k in ("w","h","wall"):
            out[{"w":"width_ref","h":"height_ref","wall":"wall_ref"}[k]]=_measure(v)
        elif k=="stock":
            out["stock_text"]=_entity(v)
        elif k=="oval":
            handle,_,axis=v.rpartition(":")
            _require(axis in ("oval1","oval2"),"oval 需要 句柄:oval1 或 :oval2。")
            out.update(oval_text=_entity(handle),oval_side_height="first" if axis=="oval1" else "second")
        elif k=="same":
            _require(v.isdigit() and 1<=int(v)<=len(names),"same 应给出此前管件序号，从 1 开始。")
            out["shared_with"]=names[int(v)-1]
        elif k=="round":
            out["round_from_side"]=v
    return out


def expand_choices(dxf_path,args):
    """Compile only choices supplied by the caller; the strict resolver then checks the original file."""
    from frame_agent_plan import _schema
    _schema(args,CHOICES_SCHEMA,"choices")
    keys=("bb","rear_axle","head_bottom","head_top","seat_bottom","seat_top")
    dims={}
    for key,val in args["dims"].items():
        if key in ("head","seat"):
            pairs=(("head_id","head_inner"),("head_od","head_outer")) if key=="head" else (
                    ("seat_od","stock_od"),("seat_wall","stock_wall"))
            for name,method in pairs:
                _require(name not in args["dims"],f"{name} 不能同时由单项和复合标注提供。")
                dims[name]={**_ref(val),"measure":method}
        else:
            try:
                dims[key]=_measure(val)
            except ValueError as exc:
                raise ValueError(f"dims.{key} 的引用有误。{exc}") from exc
    members=[]; names=[]; counts=Counter()
    for index,row in enumerate(args["tubes"],1):
        typ,route,profile=row[:3]
        _require(isinstance(typ,str) and typ in _ROLES,
                 f"tubes 第 {index} 行的类别 {typ!r} 无效。支持 {', '.join(_ROLES)}。"
                 "头管、座管、五通由 marks 和 dims 建立，请将它们的依据填入相应字段，并从 tubes 移除重复行。")
        _require(isinstance(route,str),f"tubes 第 {index} 行的路径应为图元引用字符串。")
        counts[typ]+=1
        name=_LABELS[typ]+(f" {counts[typ]}" if counts[typ]>1 else "")
        why=row[3] if len(row)>3 else f"模型将所选路线 {route} 判读为 {typ}，截面使用显式选择的图证。"
        _require(isinstance(why,str),"管件说明须为文本。")
        members.append({"name":name,"role":_ROLES[typ],"section":typ,"segments":_route(route),
                        "profile":_profile(profile,names),"interpretation":why})
        names.append(name)
    result={"topology_reasoning":args["reason"],"landmarks":dict(zip(keys,map(_point,args["marks"]))),
            "dimensions":dims,"members":members,"uncertainties":args["unknowns"]}
    if "bounds" in args:
        result["view_bounds"]=args["bounds"]
    if "revision" in args:
        result["revision"]=args["revision"]
    if "revision_text" in args:
        result["revision_text"]=_entity(args["revision_text"])
    if "drawing_units" in args:
        result["drawing_units"]=args["drawing_units"]
    if "units_text" in args:
        result["units_text"]=_entity(args["units_text"])
    if "end_evidence" in args:
        result["end_evidence"]={name:{"handles":[_entity(h) for h in item["handles"]],"reason":item["reason"]}
                                for name,item in args["end_evidence"].items()}
    return result


def _within(row,box):
    b=row["bounds_xy"]
    return not box or (b[2]>=box[0] and b[3]>=box[1] and b[0]<=box[2] and b[1]<=box[3])


def _norm(text):
    return re.sub(r"[\s.]+","",text.upper())


def _endpoints(r):
    return r["start_xy"],r["end_xy"]


def _dot(a,b):
    return a[0]*b[0]+a[1]*b[1]


def _delta(a,b):
    return a[0]-b[0],a[1]-b[1]


def _mid(a,b):
    return (a[0]+b[0])/2,(a[1]+b[1])/2


def _refname(row,repeats):
    h=row["handle"]
    return h+(f"@{row.get('occurrence',0)}" if repeats[h]>1 else "")


def _card_group(items,limit,offset):
    selected=items[offset:offset+limit]
    result={"handles":list(dict.fromkeys(h for _,hs in selected for h in hs)),
            "rows":[line for line,_ in selected],"total":len(items)}
    if offset+limit<len(items):
        result["next_offset"]=offset+limit
    return result


def _is_visible_edge(row):
    return _edge_style(row)=="edge"


def _axis_tangent(row,end):
    """Unit tangent pointing away from the selected endpoint, in placed drawing coordinates."""
    if "cos_axis_xy" in row:
        t=row["start_parameter_rad"]+end*row["sweep_rad"]
        vector=[-a*math.sin(t)+b*math.cos(t) for a,b in zip(row["cos_axis_xy"],row["sin_axis_xy"])]
    else:
        vector=_delta(row["end_xy"],row["start_xy"])
    length=math.hypot(*vector)
    if length>0:
        return tuple((1-2*end)*v/length for v in vector)
    return None


def _axis_routes(axes,tolerance):
    """Find open non-branching chains of already marked axes, without assigning a tube role."""
    from frame_agent_evidence import _distance, _edge_scope
    scopes=defaultdict(list)
    for i,row in enumerate(axes):
        scopes[(_edge_scope(row),row["effective_layer"].casefold())].append(i)
    links={}
    for indices in scopes.values():
        ends={}
        grid=defaultdict(list)
        def cell(p):
            return math.floor(p[0]/tolerance),math.floor(p[1]/tolerance)
        for i in indices:
            for end,p in enumerate(_endpoints(axes[i])):
                ends[i,end]=p
                grid[cell(p)].append((i,end))
        neighbors={}
        for key,p in ends.items():
            x,y=cell(p)
            adjacent=[k for dx in (-1,0,1) for dy in (-1,0,1) for k in grid.get((x+dx,y+dy),())
                      if k!=key and math.dist(p,ends[k])<=tolerance]
            if len(adjacent)==1 and adjacent[0][0]!=key[0]:
                neighbors[key]=adjacent[0]
        # Also reject a seam where a third marked axis crosses through its interior.
        # Sweep bounding boxes only at proposed joins; widely separated axes need no pairwise test.
        seams=[]
        events=[]
        for a,b in neighbors.items():
            if a>=b or neighbors.get(b)!=a:
                continue
            u,v=_axis_tangent(axes[a[0]],a[1]),_axis_tangent(axes[b[0]],b[1])
            if u is None or v is None:
                continue
            turn=math.degrees(math.acos(max(-1.,min(1.,-_dot(u,v)))))
            if turn<=1.:
                point=_mid(ends[a],ends[b])
                events.append((point[0],1,len(seams)))
                seams.append((a,b,point,math.dist(ends[a],ends[b]),turn))
        if not seams:
            continue
        for i in indices:
            bounds=axes[i]["bounds_xy"]
            events.extend(((bounds[0]-tolerance,0,i),(bounds[2]+tolerance,2,i)))
        active=set()
        for _,kind,index in sorted(events):
            if kind==0:
                active.add(index)
            elif kind==2:
                active.remove(index)
            else:
                a,b,p,gap,turn=seams[index]
                crossed=any(i!=a[0] and i!=b[0] and axes[i]["bounds_xy"][1]-tolerance<=p[1]<=axes[i]["bounds_xy"][3]+tolerance
                            and _distance(p,axes[i])[0]<=tolerance for i in active)
                if not crossed:
                    links[a]=(b,gap,turn)
                    links[b]=(a,gap,turn)
    chains={}
    used=set()
    starts=sorted(((i,end) for i,end in links if (i,1-end) not in links),
                  key=lambda k:_endpoints(axes[k[0]])[1-k[1]])
    for i,joined_end in starts:
        if i in used:
            continue
        route=[]
        entry=1-joined_end
        max_gap=max_turn=0.
        while i not in used:
            used.add(i)
            route.append((i,entry))
            join=links.get((i,1-entry))
            if not join:
                break
            (i,entry),gap,turn=join
            max_gap,max_turn=max(max_gap,gap),max(max_turn,turn)
        if 2<=len(route)<=16:
            chains[min(k for k,_ in route)]=(route,max_gap,max_turn)
    return chains


def _interior_hosts(row,end,axes,tolerance):
    """Other finite marked axes reached transversely by this placed endpoint in side projection."""
    from frame_agent_evidence import _distance,_edge_scope
    p=_endpoints(row)[end]
    tangent=_axis_tangent(row,end)
    if tangent is None:
        return []
    found=[]
    for host in axes:
        if host is row:
            continue
        x,y,x2,y2=host["bounds_xy"]
        if not (x-tolerance<=p[0]<=x2+tolerance and y-tolerance<=p[1]<=y2+tolerance):
            continue
        if _edge_scope(host)!=_edge_scope(row) or min(math.dist(p,v) for v in _endpoints(host))<=tolerance*2:
            continue
        if _distance(p,host)[0]>tolerance:
            continue
        if "cos_axis_xy" in host:
            # Derivative of the placed parametric ellipse at the contact.
            u,v=host["cos_axis_xy"],host["sin_axis_xy"]
            dx,dy=_delta(p,host["center_xy"])
            co=dx*v[1]-dy*v[0]
            si=u[0]*dy-u[1]*dx
            direction=[b*co-a*si for a,b in zip(u,v)]
        else:
            direction=_delta(host["end_xy"],host["start_xy"])
        length=math.hypot(*direction)
        if length and abs(_dot(tangent,direction))<math.cos(math.radians(2))*length:
            found.append(host)
            if len(found)==2:
                break
    return found


def _wall_runs(axes,pairs,rows,scale):
    """Project measured wall endpoints and their connecting cuts onto the marked line.

    Stations use native drawing units from the marked axis's start. Dimensions,
    neighboring geometry and the axis endpoints themselves cannot supply a cut.
    """
    key=lambda r:(r["handle"],r.get("occurrence",0))
    by_key={key(r):r for r in rows}
    lines={key(r):r for r in axes if r["source_type"]=="LINE"}
    tolerance=.3/scale
    def cell(p):
        return math.floor(p[0]/tolerance),math.floor(p[1]/tolerance)
    index={}
    for row in rows:
        if row["type"]=="LINE" and _is_visible_edge(row):
            a,b=_endpoints(row)
            for p,q in ((a,b),(b,a)):
                index.setdefault(cell(p),[]).append((row,p,q))
    found={}
    for pair in pairs:
        owner=pair.get("axis_ref")
        axis=lines.get(key(owner)) if owner else None
        if not axis or pair["geometry_kind"]!="lines":
            continue
        walls=[by_key.get((h,i)) for h,i in zip(pair["handles"],pair["occurrences"])]
        if any(w is None for w in walls):
            continue
        a,b=_endpoints(axis)
        length=math.dist(a,b)
        if length==0:
            continue
        unit=tuple(v/length for v in _delta(b,a))
        def station(p):
            return _dot(_delta(p,a),unit)
        extents=[sorted(station(p) for p in _endpoints(w)) for w in walls]
        common=(max(v[0] for v in extents),min(v[1] for v in extents))
        cuts={}
        for w1 in _endpoints(walls[0]):
            cx,cy=cell(w1)
            for i in range(cx-1,cx+2):
                for j in range(cy-1,cy+2):
                    for edge,p,q in index.get((i,j),[]):
                        if key(edge) in (key(walls[0]),key(walls[1])):
                            continue
                        err1=math.dist(p,w1)
                        err2=min(math.dist(q,w2) for w2 in _endpoints(walls[1]))
                        if max(err1,err2)>tolerance:
                            continue
                        m=_mid(p,q)
                        cuts[key(edge)]=(edge,station(m),m,err1,err2)
        if common[1]>common[0]:
            found.setdefault(key(axis),[]).append((pair,walls,extents,common,list(cuts.values())))
    for runs in found.values():
        runs.sort(key=lambda v:v[3][0])
    return found


def _dimension_matches(label,rows,scale,ref,xy):
    """Identify literal source point coincidences; a dimension witness may touch an end corner."""
    ends=label.get("extension_points_xy",[])
    if len(ends)!=2 or label["category"] not in ("named dimension","diameter series"):
        return [],[]
    direction=_delta(ends[1],ends[0])
    length=math.hypot(*direction)
    if not length:
        return [],[]
    diameters=[float(v) for v in re.findall(r"[ØΦ⌀]\s*(\d+(?:\.\d+)?)",label.get("text",""),re.I)]
    matches,handles=[],[]
    tol=.12/scale
    for index,p in enumerate(ends,1):
        circles=[]
        edges=[]
        for row in rows:
            if row["type"]=="CIRCLE" and math.dist(p,row["center_xy"])<=tol:
                u,v=row["cos_axis_xy"],row["sin_axis_xy"]
                ru,rv=math.hypot(*u),math.hypot(*v)
                if abs(ru-rv)<=tol and abs(_dot(u,v))<=tol*ru:
                    circles.append((2*ru,row))
            if row["type"]!="LINE" or not diameters or not _is_visible_edge(row):
                continue
            a,b=_endpoints(row)
            width=math.dist(a,b)
            if not width or not any(abs(width-d)<=tol for d in diameters):
                continue
            if abs(_dot(direction,_delta(b,a)))/(length*width)>.035:
                continue
            mid=_mid(a,b)
            distance,token=min((math.dist(p,q),key) for q,key in ((a,"s"),(b,"e"),(mid,"mid")))
            if distance<=tol:
                edges.append((width,row,token,mid))
        if circles:
            selected=sorted(circles,key=lambda entry:-entry[0])[:2]
            matches.append(f"e{index}≈"+"/".join(f"{ref(r)}.c(Ø{diam:.2f})" for diam,r in selected))
            handles.extend(r["handle"] for _,r in selected)
        if edges:
            for width,r,token,mid in sorted(edges,key=lambda v:-v[0])[:2]:
                match=f"e{index}≈{ref(r)}.{token}"
                if token!="mid":
                    match+=f", {ref(r)}.mid={xy(mid)} (Δ{math.dist(p,mid):.2f})"
                matches.append(match)
                handles.append(r["handle"])
    return matches,handles


def _crossing_edges(rows,axes,axis_rank,scale):
    """List short transverse lines crossing a source axis near the transverse segment midpoint."""
    crosses={}
    linear=[r for r in axes if r["source_type"]=="LINE" and r["span"]*scale>10.]
    if not linear:
        return []
    extents=[r["bounds_xy"] for r in linear]
    span=max(max(b[i+2] for b in extents)-min(b[i] for b in extents) for i in (0,1))
    cell=max(80./scale,span/36.)
    nearby={}
    for axis in linear:
        x,y,X,Y=axis["bounds_xy"]
        pad=.035*axis["span"]+8./scale
        for i in range(math.floor((x-pad)/cell),math.floor((X+pad)/cell)+1):
            for j in range(math.floor((y-pad)/cell),math.floor((Y+pad)/cell)+1):
                nearby.setdefault((i,j),[]).append(axis)
    for edge in rows:
        if edge["type"]!="LINE" or not _is_visible_edge(edge):
            continue
        a,b=_endpoints(edge);d=_delta(b,a);length=math.hypot(*d)
        if not 2.<=length*scale<=120.:
            continue
        m=_mid(a,b)
        for axis in nearby.get((math.floor(m[0]/cell),math.floor(m[1]/cell)),[]):
            if axis["handle"]==edge["handle"]:
                continue
            p,q=_endpoints(axis);v=_delta(q,p);l=math.hypot(*v)
            if l<length*1.4:
                continue
            cosine=abs(_dot(v,d)/(l*length))
            if cosine>.72:
                continue
            dm=_delta(m,p);t=_dot(dm,v)/(l*l)
            if not -.035<=t<=1.035:
                continue
            separation=abs(dm[0]*v[1]-dm[1]*v[0])/l
            if separation>max(.55/scale,.065*length):
                continue
            k=(edge["handle"],edge["occurrence"])
            # Sorting only affects display. A cut touching several axes is not thereby assigned to a tube.
            score=axis_rank[id(axis)]+(8 if -0.015<t<1.015 else 0)+(7 if min(abs(t),abs(1-t))<.14 else 0)-cosine
            if k not in crosses or score>crosses[k][0]:
                crosses[k]=(score,edge,axis,m,length)
    return sorted(crosses.values(),key=lambda x:-x[0])


def cards(dxf_path,args=None,*,unit_info=None):
    """Show alternatives and measured geometry. No map from a candidate to a frame role is emitted."""
    from frame_agent_evidence import drawing_features
    from frame_agent_plan import _schema
    args={} if args is None else args
    _schema(args,CARDS_SCHEMA,"cards")
    mode=args.get("family","overview");limit=args.get("limit",24);offset=args.get("offset",0)
    box=args.get("bounds")
    _require(not box or (box[0]<box[2] and box[1]<box[3]),"bounds 需使用原图 WCS 的 xmin,ymin,xmax,ymax。")
    scan,raw=drawing_snapshot(dxf_path)
    _require(scan.get("complete_scan"),"DXF 图元扫描未完成，无法生成可靠的候选字典。")
    repeats=Counter(r["handle"] for r in raw)
    rows=[r for r in raw if _within(r,box)]
    scale=(unit_info or {}).get("mm_per_unit") or {1:25.4,2:304.8,4:1.,5:10.,6:1000.}.get(scan.get("units_code"),1.)
    all_labels=drawing_features(dxf_path,"callouts")
    labels=[r for r in all_labels if _within(r,box)]
    axes=[r for r in drawing_features(dxf_path,"centerlines") if _within(r,box)]
    ordered=[r for r in all_labels if r.get("extension_points_xy") and re.search(r"(?:^|\b)(?:RC|REAR[- ]?CENT(?:RE|ER))\s*[:=]",_norm(r["text"]))]
    model_bounds=([min(r["bounds_xy"][0] for r in raw),min(r["bounds_xy"][1] for r in raw),
                   max(r["bounds_xy"][2] for r in raw),max(r["bounds_xy"][3] for r in raw)] if raw else None)
    coordinates=args.get("coordinates","wcs")
    display_origin=[0.,0.]
    if coordinates=="relative":
        if len(ordered)==1:
            display_origin=ordered[0]["extension_points_xy"][0]
        elif model_bounds:
            display_origin=model_bounds[:2]
    places=max(1,min(7,math.ceil(math.log10(scale))+1))
    def xy(p):
        return ",".join(f"{x-y:.{places}f}" for x,y in zip(p,display_origin))
    def ref(r):
        return _refname(r,repeats)
    def near_refs(r,key):
        return ",".join(_refname(k,repeats) for k in r.get(key,[])[:2])
    def rank_label(r):
        if r in ordered:
            return 0
        return {"diameter series":1,"stock":2,"oval":3,"section extents":3,"named dimension":4}.get(r.get("category"),5)
    labels.sort(key=rank_label)
    pairs=drawing_features(dxf_path,"parallel_edges") if mode in ("overview","axes","anchors","pairs","wall_runs") else []
    runs=_wall_runs(axes,pairs,raw,scale) if mode in ("overview","axes","anchors","wall_runs") else {}
    def axis_runs(r):
        return runs.get((r["handle"],r.get("occurrence",0)),[])
    joined={}
    for axis_key,entries in runs.items():
        for _,walls,_,_,caps in entries:
            for edge,station,m,err1,err2 in caps:
                k=(edge["handle"],edge.get("occurrence",0))
                joined.setdefault(k,[]).append((walls,err1,err2))
    supports={}
    for pair in pairs:
        owner=pair.get("axis_ref")
        if owner and _within(pair,box):
            key=(owner["handle"],owner.get("occurrence",0))
            if pair["overlap"]>supports.get(key,{}).get("overlap",0):
                supports[key]=pair
    def support(r):
        return supports.get((r["handle"],r.get("occurrence",0)))
    # Give long marked axes near actual material notes and two referenced dimension ends priority.
    datums=[p for r in labels if r in ordered or r["category"]=="diameter series" for p in r.get("extension_points_xy",[])]
    def rank_axis(r):
        a,b=_endpoints(r)
        near=min((math.dist(p,e)*scale for p in datums for e in (a,b)),default=1.e5)
        stock=r.get("near_callouts") or []
        proximity=min((s["distance"]*scale for s in stock),default=1000.)
        pair=support(r)
        paired=0 if not pair else 12.+18.*min(1.,pair["overlap"]/max(r["span"],1.e-8))
        return ((20 if not r.get("insert_path") else 0)+min(r["span"]*scale,350.)/13.
                +max(0.,22.-near*.55)+max(0.,25.-.65*proximity)+paired)
    scores={id(r):rank_axis(r) for r in axes}
    axes.sort(key=lambda r:-scores[id(r)])
    groups={}
    if mode in ("overview","notes"):
        notes=[]
        for r in labels:
            ends=r.get("extension_points_xy",[])
            loc=(" e1="+xy(ends[0])+" e2="+xy(ends[1])) if len(ends)==2 else (" @"+xy(r["anchor_xy"]))
            neighbors=near_refs(r,"near_axes")
            msg=ref(r)+" "+r["text"][:110]+loc+(" ~"+neighbors if neighbors else "")
            if r["category"]=="diameter series":
                msg+=" | 管径用 .head_inner/.head_outer，核对管口轴长及尺寸界点"
            pairs_in_note=section_extent_pairs(r["text"])
            if len(pairs_in_note)==1:
                first,second=pairs_in_note[0]
                msg+=f" | 成形轴 .extent1={first:g},.extent2={second:g}（按侧视定 w/h）"
                if r["category"]=="stock" or re.search(r"[ØΦ⌀].*?\)\s*[*×x]\s*[\d.]+\s*T\b",r["text"],re.I):
                    msg+="；料管 .stock_od/.stock_wall"
            matches,hs=_dimension_matches(r,rows,scale,ref,xy)
            if matches:
                msg+=" | "+"; ".join(matches)
            notes.append((msg,[r["handle"],*[v["handle"] for v in r.get("near_axes",[])[:2]],*hs]))
        groups["notes"]=_card_group(notes, min(16,limit) if mode=="overview" else limit,offset)
    if mode in ("overview","axes"):
        table=[]
        known_scale=(unit_info or {}).get("mm_per_unit") or {1:25.4,2:304.8,4:1.,5:10.,6:1000.}.get(scan.get("units_code"))
        tolerance=.001/known_scale if known_scale else 1e-6
        routes=_axis_routes(axes,tolerance)
        page_size=min(16,limit) if mode=="overview" else limit
        for index,r in enumerate(axes):
            a,b=_endpoints(r)
            kind=str(r["source_type"])
            d=(f" R{math.hypot(*r['cos_axis_xy']):.1f}" if kind=="ARC" else "")
            neighbors=near_refs(r,"near_callouts")
            msg=f"{ref(r)} {kind}{d} {xy(a)} > {xy(b)}"+(f" ~{neighbors}" if neighbors else "")
            hs=[r["handle"],*[v["handle"] for v in r.get("near_callouts",[])[:2]]]
            pair=support(r)
            if pair:
                tags=[ref({"handle":h,"occurrence":i}) for h,i in zip(pair["handles"],pair["occurrences"])]
                msg+=f" | edges={'+'.join(tags)} gap={pair['gap']:.2f} span={pair['overlap']:.1f}/{r['span']:.1f}"
                hs.extend(pair["handles"])
            entries=axis_runs(r)
            if entries:
                covered=sorted(set((round(v[3][0],places),round(v[3][1],places)) for v in entries))
                msg+=" | wall_s="+",".join(f"{a:g}..{b:g}" for a,b in covered[:4])
                if len(covered)>4:
                    msg+=f",+{len(covered)-4}"
                caps={}
                for _,_,_,_,cuts in entries:
                    for edge,station,m,err1,err2 in cuts:
                        caps[ref(edge)]=(edge,station)
                if caps:
                    selected=sorted(caps.values(),key=lambda v:v[1])[:4]
                    msg+=" join="+",".join(f"{ref(edge)}.mid@{s:.{places}f}" for edge,s in selected)
                    hs.extend(edge["handle"] for edge,s in selected)
            if index in routes:
                route,gap,turn=routes[index]
                chain=";".join(("-" if entry else "")+ref(axes[j]) for j,entry in route)
                first,first_end=route[0]
                last,last_end=route[-1]
                measure=f"{gap*known_scale:.4g}mm" if known_scale else f"{gap:.4g}原图单位"
                msg+=f" | chain={chain} [{xy(_endpoints(axes[first])[first_end])} > {xy(_endpoints(axes[last])[1-last_end])}] Δ={measure}, ∠={turn:.2f}°"
                hs.extend(axes[j]["handle"] for j,_ in route)
            if offset<=index<offset+page_size:
                ends=((r,0),(r,1))
                if index in routes:
                    ends=((axes[first],first_end),(axes[last],1-last_end))
                hits=[]
                for leaf,end in ends:
                    hosts=_interior_hosts(leaf,end,axes,tolerance)
                    if hosts:
                        hits.append(f"{ref(leaf)}.{('start','end')[end]}→"+"/".join(ref(v) for v in hosts))
                        hs.extend(v["handle"] for v in hosts)
                if hits:
                    msg+=" | 端点落在有限轴中段="+", ".join(hits)
            table.append((msg,hs))
        groups["axes"]=_card_group(table,page_size,offset)
    if mode in ("overview","anchors"):
        table=[]
        for score,edge,axis,m,length in _crossing_edges(rows,axes,scores,scale):
            msg=f"{ref(edge)}.mid {xy(m)} len={length:.1f} near axis {ref(axis)}"
            hs=[edge["handle"],axis["handle"]]
            connected=joined.get((edge["handle"],edge.get("occurrence",0)))
            if connected:
                walls,err1,err2=min(connected,key=lambda v:max(v[1:]))
                msg+=f" joins {ref(walls[0])}/{ref(walls[1])} Δ={err1:.2f}/{err2:.2f}"
                hs.extend(w["handle"] for w in walls)
            table.append((msg,hs))
        for r in rows:
            if r["type"]=="POINT":
                table.append((f"{ref(r)}.a {xy(r['anchor_xy'])}",[r["handle"]]))
        groups["anchors"]=_card_group(table,min(16,limit) if mode=="overview" else limit,offset)
    if mode=="wall_runs":
        table=[]
        for axis in axes:
            for pair,walls,extents,common,cuts in axis_runs(axis):
                spans=", ".join(f"{ref(w)}=[{a:.{places}f},{b:.{places}f}]" for w,(a,b) in zip(walls,extents))
                msg=(f"{ref(axis)} len={axis['span']:.{places}f} gap={pair['gap']:.2f} | {spans}"
                     f" | common=[{common[0]:.{places}f},{common[1]:.{places}f}]")
                hs=[axis["handle"],*pair["handles"]]
                for edge,station,m,err1,err2 in sorted(cuts,key=lambda v:v[1]):
                    msg+=f" | {ref(edge)}.mid={xy(m)} station={station:.{places}f} joined Δ={err1:.2f}/{err2:.2f}"
                    hs.append(edge["handle"])
                table.append((msg,hs))
        groups["wall_runs"]=_card_group(table,limit,offset)
    for family in (("pairs","rings") if mode=="overview" else ((mode,) if mode in ("pairs","rings") else ())):
        table=[]
        feat="parallel_edges" if family=="pairs" else "concentric"
        for r in (pairs if family=="pairs" else drawing_features(dxf_path,feat)):
            if not _within(r,box):
                continue
            hs=r["handles"]
            occ=r.get("occurrences") or [0]*len(hs)
            tags=[_refname({"handle":h,"occurrence":i},repeats) for h,i in zip(hs,occ)]
            if family=="pairs":
                path=r.get("axis_xy",[])
                extra=" > ".join(map(xy,path))
                msg=f"{'+'.join(tags)} gap={r['gap']:.2f} {extra}"
            else:
                ds="/".join(f"{n:.2f}" for n in r["diameters"])
                msg=f"{'/'.join(tags)} ctr={xy(r['center_xy'])} diam={ds}"
            table.append((msg,hs))
        groups[family]=_card_group(table,min(limit,5) if mode=="overview" else limit,offset)
    result={"units":scan.get("units"),"coordinates":coordinates,"origin_xy_wcs":display_origin,
            "drawing_bounds_wcs":model_bounds,"groups":groups,
            "legend":("xy=WCS，可直接使用 bounds。" if coordinates=="wcs" else
                      "xy=WCS减全图固定原点。bounds 一律用 WCS，须先加 origin_xy_wcs。")+
                     "> 为 .s 到 .e；≈ 为实测重合；.c=圆心；.mid=线段中点或弧中点；@ 是注记位置，文字插入点不能选作车架节点。"
                     ".e1/.e2 是尺寸界线的原始顺序，可能落在面边角。~ 是空间邻近。edges 为轴中线两侧实际轮廓；span 为轮廓重叠长/所示轴长。"
                     "wall_s 是从该轴.s起算的成对壁覆盖区间，join 是连接两侧壁端的原图横边中点及其站位，详查 family=wall_runs（Δ 为两端接合残差）。"
                     "轴线可能延伸至参考位置。路线 A=原轴，A+B=两轮廓重叠段的中线。chain 是同层同实例的连续中心线候选（分号分段、负号反向），附最大端点间隙及切向偏角。"}
    if box and not rows:
        result["filter_hint"]="此 WCS 范围未命中可读图元。请对照 drawing_bounds_wcs 调整 bounds。"
    return result


def _station_intersections(row,station,uv,axis,normal):
    """Signed wall offsets at this station of a placed native line or conic."""
    if "start_xy" not in row or "end_xy" not in row:
        return []
    if "cos_axis_xy" not in row:
        p,q=uv(row["start_xy"]),uv(row["end_xy"])
        if abs(q[0]-p[0])<1e-10:
            return []
        t=(station-p[0])/(q[0]-p[0])
        return [p[1]+t*(q[1]-p[1])] if 0<=t<=1 else []
    c=uv(row["center_xy"])
    u,v=row["cos_axis_xy"],row["sin_axis_xy"]
    a,b=_dot(u,axis),_dot(v,axis)
    radius=math.hypot(a,b)
    if radius<=1e-10 or abs(station-c[0])>radius:
        return []
    phi=math.atan2(b,a)
    angle=math.acos(max(-1.,min(1.,(station-c[0])/radius)))
    return [c[1]+_dot(u,normal)*math.cos(t)+_dot(v,normal)*math.sin(t)
            for t in (phi-angle,phi+angle)
            if (t-row["start_parameter_rad"])%math.tau<=row["sweep_rad"]+1e-8]


def measure_tube_end_evidence(dxf_path,start_xy,end_xy,od,*,wall=None,view_bounds=None,extra_wall_handles=None):
    """Check a selected straight tube against real wall endpoints in drawing WCS.

    od and all returned distances are in native drawing units. A conflict requires
    two distinct, opposing closure edges joining the same-diameter walls, including a
    continuous wall between them. A merely overlapping pair of lines does not suffice.
    """
    result={"status":"no_conflict","reason":"","candidates":[],"extension_length":0.}
    if (not all(len(p)==2 and all(math.isfinite(float(v)) for v in p) for p in (start_xy,end_xy))
            or not math.isfinite(od) or od<=0):
        result.update(status="review",reason="轴端点或外径无法测量。")
        return result
    length=math.dist(start_xy,end_xy)
    tol=max(1e-6,.009*od)
    if length<=2*tol:
        result.update(status="review",reason="所选两端点过近，无法建立轴向站位。")
        return result
    direction=tuple(v/length for v in _delta(end_xy,start_xy))
    normal=(-direction[1],direction[0])
    def uv(p):
        d=_delta(p,start_xy)
        return _dot(d,direction),_dot(d,normal)
    def source_key(r):
        return r["handle"].upper(),r.get("occurrence",0)
    def scope(r):
        return tuple((p["handle"],p["row"],p["column"]) for p in r.get("insert_path",[]))
    def ref(r):
        return {"handle":r["handle"],"occurrence":r.get("occurrence",0)}
    scan,all_rows=drawing_snapshot(dxf_path)
    if not scan.get("complete_scan"):
        result.update(status="review",reason="原图几何未完整读取。")
        return result
    padding=od+tol
    box=[min(start_xy[0],end_xy[0])-padding,min(start_xy[1],end_xy[1])-padding,
         max(start_xy[0],end_xy[0])+padding,max(start_xy[1],end_xy[1])+padding]
    if view_bounds:
        if any(not(view_bounds[0]-tol<=p[0]<=view_bounds[2]+tol and
                   view_bounds[1]-tol<=p[1]<=view_bounds[3]+tol) for p in (start_xy,end_xy)):
            result.update(status="review",reason="所选端点超出所给视图 WCS 范围。")
            return result
    native_types={"LINE","LWPOLYLINE","POLYLINE","ARC","CIRCLE","ELLIPSE"}
    rows=[r for r in all_rows if r["type"] in native_types and _within(r,box) and "start_xy" in r]
    straights=[r for r in rows if "cos_axis_xy" not in r and _is_visible_edge(r)]
    # Positive wall evidence must stay at the nominal outside radius on the same
    # side of the axis across a finite length. Keep the raw endpoints to test joins.
    walls={-1:[],1:[]}
    for r in straights:
        a,b=_endpoints(r)
        x,y=uv(a),uv(b)
        if abs(x[0]-y[0])<od*.22:
            continue
        sign=1 if x[1]>=0 else -1
        if max(abs(x[1]-sign*od/2),abs(y[1]-sign*od/2))<=tol:
            walls[sign].append((r,min(x[0],y[0]),max(x[0],y[0])))
    caps=[]
    for cap in straights:
        a,b=sorted(_endpoints(cap),key=lambda p:uv(p)[1])
        station_a,side_a=uv(a)
        station_b,side_b=uv(b)
        if max(abs(side_a+od/2),abs(side_b-od/2))>tol:
            continue
        # Very oblique sections or longitudinal diagonals merit individual inspection.
        if abs(station_a-station_b)>1.5*od:
            continue
        mid=_mid(a,b)
        station,offset=uv(mid)
        if not -tol<=station<=length+tol or abs(offset)>tol:
            continue
        linked=[]
        for point,sign in ((a,-1),(b,1)):
            sides=[]
            for w,_,_ in walls[sign]:
                if scope(w)!=scope(cap):
                    continue
                near,far=sorted(_endpoints(w),key=lambda p:math.dist(p,point))
                error=math.dist(point,near)
                if error<=tol and abs(uv(far)[0]-uv(near)[0])>=od*.22:
                    sides.append((1 if uv(far)[0]>uv(near)[0] else -1,error,w))
            linked.append(sides)
        for inward in (-1,1):
            matches=[min((item for item in side if item[0]==inward),key=lambda item:item[1],default=None)
                     for side in linked]
            if not all(matches):
                continue
            cap_record={**ref(cap),"mid_xy":list(mid),"station":station,"wall_stations":[station_a,station_b],
                        "observed_od":side_b-side_a,"wall_handles":[item[2]["handle"] for item in matches],
                        "wall_refs":[ref(item[2]) for item in matches],"endpoint_errors":[item[1] for item in matches],
                        "inward_direction":inward}
            result["candidates"].append(cap_record)
            caps.append((station,inward,scope(cap),cap_record))
    if len(caps)<2:
        result["reason"]="未找到两处同径双壁端点均接合的独立管口。"
        return result
    if len(caps)!=2:
        result.update(status="review",reason="同轴有多个可解释的端面或贯穿端面的壁段，需核对构件范围。")
        return result
    low,high=sorted(caps,key=lambda t:t[0])
    if (low[1],high[1])!=(1,-1) or low[2]!=high[2] or high[0]-low[0]<=.5*od:
        result.update(status="review",reason="两端面所属实例、指向或轴向分离程度不足以确定同一段管。")
        return result
    lo_ok=math.dist(low[3]["mid_xy"],start_xy)<=tol
    hi_ok=math.dist(high[3]["mid_xy"],end_xy)<=tol
    if lo_ok and hi_ok:
        result["reason"]="两个所选端点均与双壁支持的管口中点重合。"
        return result
    if lo_ok==hi_ok:
        result.update(status="review",reason="所选两端都未与管口中点重合，需要另外定位。")
        return result
    disputed=low if hi_ok else high
    excess=disputed[0] if hi_ok else length-disputed[0]
    result["extension_length"]=excess
    if excess<max(od*.75,length*.12):
        result.update(status="review",reason="轴线仅略超出管口，需区分端面、切口及搭接。")
        return result
    # At least one side must form a nearly continuous visible contour all the way
    # from its corner on one cap to its corner on the other cap.
    continuous=[]
    for i,sign in enumerate((-1,1)):
        reach=low[3]["wall_stations"][i]
        target=high[3]["wall_stations"][i]
        if target<=reach:
            continue
        backing=[]
        for r,a,b in sorted(walls[sign],key=lambda entry:entry[1]):
            if scope(r)==low[2] and a<=reach+tol and b>reach:
                reach=b
                backing.append(ref(r))
        if reach>=target-tol:
            continuous.extend(backing)
    if not continuous:
        result.update(status="review",reason="两管口之间缺少至少一侧可追溯的连续同径壁。")
        return result
    result["continuous_wall_refs"]=continuous
    corners=disputed[3]["wall_stations"]
    outside=(0.,min(corners)-tol) if hi_ok else (max(corners)+tol,length)
    # Hidden edges can contradict a termination even though they cannot establish
    # a visible end face. A pair at the selected stock's inner diameter is also
    # reason to retain the longer interpretation for review.
    opposite=[]
    inside={-1:[],1:[]}
    inner_radius=(od/2-wall if isinstance(wall,(float,int)) and 0<wall<od/2 else None)
    for r in rows:
        if "cos_axis_xy" in r:
            continue
        style=" ".join((r.get("effective_layer",""),r.get("effective_linetype",""))).upper()
        if any(s in style for s in ("CENTER","CENTRE","ISO04W","中心")):
            continue
        p,q=map(uv,_endpoints(r))
        a=max(outside[0],min(p[0],q[0]))
        b=min(outside[1],max(p[0],q[0]))
        if b-a<od*.22:
            continue
        sign=1 if p[1]>=0 else -1
        if max(abs(p[1]-sign*od/2),abs(q[1]-sign*od/2))<=tol:
            opposite.append(ref(r))
        elif inner_radius and max(abs(p[1]-sign*inner_radius),abs(q[1]-sign*inner_radius))<=tol:
            inside[sign].append((r,a,b))
    if not opposite:
        for left,a,b in inside[-1]:
            for right,c,d in inside[1]:
                if scope(left)==scope(right) and min(b,d)-max(a,c)>=od*.22:
                    opposite=[ref(left),ref(right)]
                    break
            if opposite:
                break
    if opposite:
        result.update(status="review",reason="争议延长段内还有与外径或标注内径相符的壁线，不能判定轴线多出。",
                      contrary_wall_refs=opposite)
        return result
    # Check true intersections on both sides of the slanted cap; a curved or
    # polyline profile can cross it even where there is no parallel straight edge.
    step=min(od*.24,excess*.18,(high[0]-low[0])*.18)
    stations=[min(corners)-step,max(corners)+step]
    extras={(h.upper(),None) if isinstance(h,str) else (h["handle"].upper(),h.get("occurrence"))
            for h in (extra_wall_handles or [])}
    crossing={-1:[],1:[]}
    for r in rows:
        k=source_key(r)
        explicitly_selected=k in extras or (k[0],None) in extras
        if not _is_visible_edge(r):
            style=" ".join((r.get("effective_layer",""),r.get("effective_linetype",""))).upper()
            if not explicitly_selected or any(s in style for s in ("CENTER","CENTRE","ISO04W","中心")):
                continue
        offsets=[_station_intersections(r,s,uv,direction,normal) for s in stations]
        for sign in (-1,1):
            if all(any(abs(v-sign*od/2)<=tol for v in values) for values in offsets):
                crossing[sign].append(r)
    for left in crossing[-1]:
        for right in crossing[1]:
            if source_key(left)!=source_key(right) and scope(left)==scope(right):
                result.update(status="review",reason="两条真实轮廓在争议管口的两侧站位均保持选定外径。",
                              contrary_wall_refs=[ref(left),ref(right)],probe_stations=stations)
                return result
    result.update(status="conflict",reason="两管口均接合原图双侧外壁，其中一侧连续至另一管口；所选轴明显超出其中一端，延长段缺乏同径侧壁。",
                  replace_end="start" if hi_ok else "end",candidate_ref=ref(disputed[3]))
    return result
