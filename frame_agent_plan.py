"""Validate a model-authored side-view interpretation against the selected DXF."""
import math
import re

import numpy as np

from frame_drawing_evidence import query_geometry
from frame_agent_evidence import _edge_style,dimensioned_diameter_tuple,section_extent_pairs
from frame_drawing_guide import POINTS, ROLES
from frame_units import CAD_UNITS, drawing_unit_info
from frame_route_witness import RouteWitness
from frame_section_axes import SectionAxisCheck


def _obj(properties, required=(), description=None):
    schema = {"type":"object", "properties":properties, "required":list(required), "additionalProperties":False}
    if description:
        schema["description"] = description
    return schema


def _arr(items, minimum=0, maximum=32):
    return {"type":"array", "items":items, "minItems":minimum, "maxItems":maximum}


def _enum(*items):
    return {"type":"string", "enum":list(items)}


_TEXT = {"type":"string", "minLength":1, "maxLength":1200}
_HEX = {"type":"string", "pattern":"^[0-9A-Fa-f]{1,32}$"}
_OCC = {"type":"integer","minimum":0,"maximum":255}
_ENT = {"oneOf":[_HEX, _obj({"handle":_HEX,"occurrence":_OCC}, ["handle"])]}
_LEAF = _obj({"handle":_HEX,"occurrence":_OCC,"point":_enum(*POINTS)},["handle","point"])
_POINT = {"oneOf":[_LEAF, _obj({"midpoint":_arr(_LEAF,2,2)},["midpoint"]),
                   _obj({"intersection":_arr(_ENT,2,2)},["intersection"])]}
_MEASURES = ("length","diameter","dimension","head_inner","head_outer","stock_od","stock_wall",
             "ellipse_width","ellipse_height","extent1","extent2")
_DIM = {"oneOf":[_obj({"handle":_HEX,"occurrence":_OCC,"measure":_enum(*_MEASURES)},["handle","measure"]),
                 _obj({"handles":_arr(_ENT,2,2),"measure":_enum("spacing")},["handles","measure"])]}
_SEGMENT = _obj({"kind":_enum("centerline","paired_contours","arc3","points"),"handles":_arr(_ENT,1,2),
                 "points":_arr(_POINT,2,32),"reverse":{"type":"boolean"}},["kind"],
                "centerline 引用一条线或圆弧，paired_contours 引用两条平行直线或同心圆弧。points 和 arc3 使用原图点。")
_PROFILE = _obj({"stock_text":_ENT,"oval_text":_ENT,"oval_side_height":_enum("first","second"),
                 "height_ref":_DIM,"width_ref":_DIM,"wall_ref":_DIM,"round_from_side":{"type":"boolean"},
                 "shared_with":_TEXT},
                description="引用管料文字、三视图轮廓或尺寸。若仅能测得侧视外形，可声明 round_from_side 待确认。")
_LANDMARKS = ("bb","rear_axle","head_bottom","head_top","seat_bottom","seat_top")
_END_REFS = _obj({"handles":_arr(_ENT,2,12),"reason":_TEXT},["handles","reason"])
_MEMBER = _obj({"name":_TEXT,"role":_enum(*ROLES),"section":_enum("top","down","brace","curved","chainstay","seatstay"),
               "y_offset_mm":{"type":"number","description":"相对车架中面的横向位置，单位mm，正向沿模型Y。须在interpretation解释来源。"},
               "standalone":{"type":"boolean","description":"独立附件管，不按车架节点管自动裁切宿主。交叠与装配仍须独立核查。"},
               "side_walls":_obj({"first":_arr(_ENT,1,48),"second":_arr(_ENT,1,48)},['first','second'],
                   '可选的两侧成形外壁。各自按可见 LINE/ARC 图元选择，工具实测逐站高度与中线，按已选横宽放样。仅主梁或撑杆可用。'),
               "segments":_arr(_SEGMENT,1,16),"profile":_PROFILE,"interpretation":_TEXT},
              ["name","role","section","segments","profile","interpretation"])
_UNITS = CAD_UNITS
AGENT_TOOL_SCHEMA = _obj({
    "assembly_cuts":_arr(_obj({'target':_TEXT,'tool':_TEXT,'use_outer_envelope':{'type':'boolean'},
                              'handles':_arr(_ENT,1,24),'reason':_TEXT},['target','tool','handles','reason'],
        '由模型按图选择宿主开孔：target/tool 为 base-head/base-seat/base-bb、member-N 或 profile-N。use_outer_envelope 可用管外包络开安装孔。原件均保留。'),0,32),
    "topology_reasoning":dict(_TEXT,description="请用中文说明你如何区分侧视和辅助视图、节点、主梁及其他支撑。"),
    "landmarks":_obj({k:_POINT for k in _LANDMARKS},_LANDMARKS),
    "end_evidence":_obj({"seat":_END_REFS,"head":_END_REFS},
                        description="可选。若所选轴段穿过疑似管口，请提供实际延续到管口两边的管壁轮廓句柄和判读依据。"),
    "dimensions":_obj({k:_DIM for k in ("head_od","head_id","seat_od","seat_wall","bb_width",
                                          "bb_od","bb_id","rear_spacing","dropout_thickness","dropout_slot")},["head_od","head_id","seat_od"]),
    "members":_arr(_MEMBER,1,24),"uncertainties":_arr(_TEXT,0,32),
    "view_bounds":_arr({"type":"number"},4,4),"revision":_TEXT,"revision_text":_ENT,
    "drawing_units":_enum(*(u for u,_ in _UNITS.values())),"units_text":_ENT},
    ["topology_reasoning","landmarks","dimensions","members","uncertainties"],
    "提交你从原图读出的结构方案。view_bounds 可限制侧视图，单位为原图坐标；辅助视图的尺寸引用仍可在范围之外。")


def agent_tool_arguments_schema():
    """Return a compact standalone MCP inputSchema, with all pointers relative to its own root."""
    definitions={"handle":_HEX,"entity":_ENT,"pointLeaf":_LEAF,"point":_POINT,"measure":_DIM,
                 "segment":_SEGMENT,"profile":_PROFILE,"member":_MEMBER}
    aliases={id(schema):key for key,schema in definitions.items()}
    def compact(value,own=None):
        target=aliases.get(id(value))
        if target and target!=own:
            return {"$ref":"#/$defs/"+target}
        if isinstance(value,dict):
            return {k:compact(v) for k,v in value.items()}
        if isinstance(value,list):
            return [compact(item) for item in value]
        return value
    schema=_obj({"proposal":compact(AGENT_TOOL_SCHEMA)},["proposal"])
    schema["$defs"]={name:compact(body,name) for name,body in definitions.items()}
    return schema


def _check(condition, message):
    if not condition:
        raise ValueError(message)


def _schema(value, schema, field):
    """Check the actual public schema even when a caller bypasses the MCP client."""
    if "oneOf" in schema:
        for option in schema["oneOf"]:
            try:
                _schema(value,option,field)
                return
            except ValueError:
                continue
        raise ValueError(f"{field} 不符合图元引用格式。")
    kind=schema["type"]
    if kind=="object":
        _check(isinstance(value,dict),f"{field} 需要对象。")
        missing=set(schema["required"])-value.keys()
        extra=value.keys()-schema["properties"].keys()
        _check(not missing and not extra,f"{field} 缺少 {sorted(missing)} 或含未知字段 {sorted(extra)}。")
        for key,item in value.items():
            _schema(item,schema["properties"][key],f"{field}.{key}")
    elif kind=="array":
        _check(isinstance(value,list) and schema.get("minItems",0)<=len(value)<=schema.get("maxItems",math.inf),f"{field} 数量无效。")
        for i,item in enumerate(value):
            _schema(item,schema["items"],f"{field}[{i}]")
    elif kind=="string":
        _check(isinstance(value,str) and value.strip() and len(value)<=schema.get("maxLength",1200)
               and ("enum" not in schema or value in schema["enum"])
               and ("pattern" not in schema or re.fullmatch(schema["pattern"],value)),f"{field} 文本或选项无效。")
    elif kind=="boolean":
        _check(type(value) is bool,f"{field} 需要布尔值。")
    elif kind in ("integer","number"):
        numeric=type(value) is int or (kind=="number" and type(value) is float and math.isfinite(value))
        _check(numeric,f"{field} 需要有效的{ '整数' if kind=='integer' else '数值' }。")
        _check(schema.get("minimum",-math.inf)<=value<=schema.get("maximum",math.inf)
               and schema.get("exclusiveMinimum",-math.inf)<value<schema.get("exclusiveMaximum",math.inf),
               f"{field} 超出允许范围。")
    else:
        raise ValueError(f"{field} 含不支持的类型 {kind}。")


def _handles(value):
    """Collect references only from reference-bearing fields, never from free text."""
    if isinstance(value,dict):
        for key,item in value.items():
            if key in ("handle","units_text","revision_text","stock_text","oval_text"):
                yield (item if isinstance(item,str) else item["handle"]).upper()
            elif key in ("handles","intersection","first","second"):
                for ref in item:
                    yield (ref if isinstance(ref,str) else ref["handle"]).upper()
            else:
                yield from _handles(item)
    elif isinstance(value,list):
        for item in value:
            yield from _handles(item)


def _at(row,key):
    return np.asarray(row[key],dtype=float)


def _length(v):
    return float(np.linalg.norm(v))


def _cross(a,b):
    return float(a[0]*b[1]-a[1]*b[0])


def _plain(row):
    label=row.get("text_excerpt") or row.get("label_override","")
    label=re.sub(r"\\[fF][^;]*;|\\[cC]\d+;","",label)
    return re.sub(r"%%c","Ø",label,flags=re.I).replace("{","").replace("}","").replace("\\P"," ")


def _uses_dimension_value(label):
    """DXF <> displays the true measured value, including after a descriptive prefix."""
    if label in ("","<>"):
        return True
    # A prefix may name the feature. Embedded numbers, a replacement value, dimensional
    # formulas and typed diameter/radius designations cannot serve as a linear dimension.
    prefix,token,suffix=label.partition("<>")
    if not token or not re.fullmatch(r"[\w\s.：:()\-]*",prefix) or re.search(r"\d|[ØøΦφ⌀]",prefix):
        return False
    if prefix.strip().lower() in ("r","dia","diameter","radius","直径","半径"):
        return False
    return not suffix.strip()


_N=r"(\d+(?:\.\d+)?)"
_AXIS_PAIR=r"\d+(?:\.\d+)?\s*[*×X]\s*\d+(?:\.\d+)?"
_PAREN_AXES=rf"(?:\(\s*{_AXIS_PAIR}\s*\)|（\s*{_AXIS_PAIR}\s*）)"
# Some tube notes give two finished extents between the stock OD and the wall.
# Only the OD and wall are captured here. Extents alone do not establish an ellipse.
_STOCK=re.compile(r"[ØΦφ?⌀]\s*"+_N+rf"\s*(?:{_PAREN_AXES}\s*)?[*×X]\s*"+_N+r"\s*T\b",re.I)
_OVAL=re.compile(r"(?:OVAL|ELLIPSE|椭圆|橢圓)\s*[:：]?\s*[（(]?\s*"+_N+r"\s*[*×X]\s*"+_N,re.I)
_HEAD=re.compile(r"[ØΦφ?⌀]\s*"+_N+r"\s*[*×X]\s*[ØΦφ?⌀]\s*"+_N+r"\s*[*×X]\s*(<>|\d+(?:\.\d+)?)",re.I)


class _Sources:
    def __init__(self,path,proposal,unit_info):
        self.path=path
        handles=list(dict.fromkeys(_handles(proposal)))
        self.by_handle={h:[] for h in handles}
        self.used=set()
        for start in range(0,len(handles),24):
            batch=handles[start:start+24]
            offset=0
            while offset is not None:
                result=query_geometry(path,handles=batch,offset=offset,limit=32)
                _check(result.get("status")=="ok","图元读取不完整，请检查图纸。")
                _check(result["matched_count"]<=1024,"引用展开的图元过多，请用叶图元句柄。")
                for row in result["geometry"]:
                    h=row["handle"].upper()
                    if h in batch:
                        self.by_handle[h].append(row)
                offset=result["next_offset"]
        _check(unit_info["status"]=="resolved",unit_info.get("detail","原图单位未确定。"))
        self.units,self.scale,self.unit_source=unit_info["unit"],unit_info["mm_per_unit"],unit_info["source"]
        _check(proposal.get("drawing_units",self.units)==self.units,
               f"方案的 drawing_units 与已核实的单位 {self.units}（{self.unit_source}）冲突。请按该单位提交。")
        if self.unit_source=="drawing_note":
            self.used.add(unit_info["note_handles"][self.units].upper())
        elif self.unit_source=="drawing_value_unit":
            for witness in unit_info.get("value_witnesses",[])[:2]:
                self.used.add(str(witness["handle"]).upper())
        self.bounds=proposal.get("view_bounds")
        if self.bounds:
            x,y,h,k=self.bounds
            _check(x<h and y<k,"view_bounds 范围无效。")

    def row(self,ref):
        ref={"handle":ref} if isinstance(ref,str) else ref
        h=ref["handle"].upper()
        rows=self.by_handle[h]
        _check(rows,f"未找到叶图元 {h}。")
        _check(len(rows)==1 or "occurrence" in ref,f"图元 {h} 在多个位置出现，请指定 occurrence。")
        i=ref.get("occurrence",0)
        _check(i<len(rows),f"图元 {h} 没有 occurrence={i}。")
        self.used.add(h)
        return rows[i]

    def point(self,ref):
        if "midpoint" in ref:
            a,b=map(self.point,ref["midpoint"])
            return (a+b)/2
        if "intersection" in ref:
            a,b=map(lambda r:_line(self.row(r)),ref["intersection"])
            span=b[0]-a[0];v=a[1]-a[0];w=b[1]-b[0];cross=_cross(v,w)
            _check(abs(cross)>1.e-7*_length(v)*_length(w),"平行线或零长线没有唯一交点。")
            t,u=_cross(span,w)/cross,_cross(span,v)/cross
            _check(-.15<=t<=1.15 and -.15<=u<=1.15,"交点远离图示线段，请检查中心线引用。")
            return a[0]+t*v
        row=self.row(ref);key=ref["point"]
        if key in ("extension1","extension2"):
            pts=row.get("extension_points_xy",[])
            _check(len(pts)==2,"该图元没有两条尺寸界线。")
            return np.array(pts[int(key[-1])-1])
        if key=="mid":
            if "cos_axis_xy" in row:
                return _curve(row,.5)
            a,b=_line(row)
            return (a+b)/2
        _check(key+"_xy" in row,f"图元 {row['handle']} 没有 {key} 点。")
        _check(not (key=="anchor" and row["type"] in ("TEXT","MTEXT")),"注释的插入点不能作为管件或车架基准。")
        return _at(row,key+"_xy")

    def in_view(self,point):
        if self.bounds:
            x,y,h,k=self.bounds
            _check(x-.001<=point[0]<=h+.001 and y-.001<=point[1]<=k+.001,"建模点落在所选侧视图或版次范围之外。")
        return point

    def measure(self,ref):
        how=ref["measure"]
        if how=="spacing":
            _,spacing=_pair(*(self.row(r) for r in ref["handles"]))
            return spacing*self.scale
        row=self.row(ref)
        if how=="length":
            a,b=_line(row)
            return _length(a-b)*self.scale
        if how=="diameter":
            _check(row["type"]=="CIRCLE","diameter 需要圆实体。")
            return 2*_radius(row)*self.scale
        if how.startswith("ellipse_"):
            _check(row["type"]=="ELLIPSE" and abs(row["sweep_rad"]-math.tau)<.001,"截面宽高需要完整椭圆。")
            i=0 if how=="ellipse_width" else 1
            return 2*math.hypot(row["cos_axis_xy"][i],row["sin_axis_xy"][i])*self.scale
        if how in ("extent1","extent2"):
            label=_plain(row)
            pairs=section_extent_pairs(label)
            _check(len(pairs)==1,f"{row['handle']} 原文「{label[:96]}」须有唯一一组成形截面尺寸，"
                   "可读取料管直径后的括号尺寸或带截面标识的两轴。请勿用两处截面或未注明用途的数字推断。")
            return pairs[0][int(how[-1])-1]*self.scale
        if how=="dimension":
            pts=row.get("extension_points_xy",[]);v=row.get("measurement_in_definition")
            _check(row["type"]=="DIMENSION",f"图元是 {row['type']}；dimension 只读线性尺寸标注。")
            label=_plain(row).strip()
            if not _uses_dimension_value(label):
                if _HEAD.search(label) or dimensioned_diameter_tuple(row,label):
                    hint="复合头管标注请用 head_inner / head_outer（短格式 dims.head）；轴长按所选两端计算。"
                elif _STOCK.search(label):
                    hint="管料复合标注请用 stock_od / stock_wall（座管短格式 dims.seat）。"
                else:
                    hint="请核对所标对象：直径引用圆实体的 diameter，宽度可引用端面的 length 或相对边的 spacing。"
                raise ValueError(f"标注显示覆盖文字“{label[:96]}”；不能将它按无覆盖的线性尺寸读取。{hint}")
            _check(len(pts)==2 and v is not None and v>0,"该标注缺少两个尺寸界点或有效的标注测量值。")
            distance=math.dist(*pts)
            _check(math.isclose(v,distance,rel_tol=1.e-4,abs_tol=.05/self.scale),
                   f"标注测量值为 {v*self.scale:g} mm，两界点距离为 {distance*self.scale:g} mm，不能作为同一长度。")
            return v*self.scale
        label=_plain(row)
        match=(_HEAD.search(label) or dimensioned_diameter_tuple(row,label)) if how.startswith("head_") else _STOCK.search(label)
        _check(match,f"图元 {row['handle']} 没有 {how} 所需的管件标注。")
        a,b=map(float,match.groups()[:2])
        value={"head_inner":min(a,b),"head_outer":max(a,b),"stock_od":a,"stock_wall":b}[how]
        return value*self.scale


def _line(row):
    _check(row["type"]=="LINE" or (row["type"] in ("LWPOLYLINE","POLYLINE") and "cos_axis_xy" not in row),
           f"图元 {row['handle']} 不是直线段。")
    return _at(row,"start_xy"),_at(row,"end_xy")


def _curve(row,t):
    angle=row["start_parameter_rad"]+t*row["sweep_rad"]
    return _at(row,"center_xy")+math.cos(angle)*_at(row,"cos_axis_xy")+math.sin(angle)*_at(row,"sin_axis_xy")


def _radius(row):
    u,v=_at(row,"cos_axis_xy"),_at(row,"sin_axis_xy")
    r=_length(u)
    _check(r>0 and math.isclose(r,_length(v),rel_tol=1.e-5) and abs(u@v)<1.e-5*r*r,"变换后的曲线不是圆。")
    return r


def _pair(left,right):
    _check(left["handle"]!=right["handle"] or left!=right,"两条轮廓不能引用同一实体位置。")
    if "cos_axis_xy" in left or "cos_axis_xy" in right:
        _check(all("cos_axis_xy" in r and 0<r["sweep_rad"]<math.tau-.001 for r in (left,right)),"需引用两条非闭合圆弧。")
        r1,r2=_radius(left),_radius(right)
        _check(_length(_at(left,"center_xy")-_at(right,"center_xy"))<max(r1,r2)*.001,
               "配对轮廓必须是同一段管的同心两边；若所选圆弧是连续中心线，请分段并按连接顺序提交。")
        from frame_agent_evidence import _arc_overlap
        start,end=_arc_overlap(left,right)
        _check(end-start>max(1.e-5,.10*min(left["sweep_rad"],right["sweep_rad"])),"两条圆弧没有足够的共同角范围。")
        center=(_at(left,"center_xy")+_at(right,"center_xy"))/2
        mid_radius=(r1+r2)/2
        points=[center+mid_radius*np.array([math.cos(t),math.sin(t)]) for t in (start,(start+end)/2,end)]
        if _cross(_at(left,"cos_axis_xy"),_at(left,"sin_axis_xy"))<0:
            points.reverse()
        return points,abs(r1-r2)
    (a,b),(c,d)=_line(left),_line(right)
    v=b-a;w=d-c
    _check(_length(v)>0 and _length(w)>0,"轮廓线长度为零。")
    axis=v/_length(v)
    _check(abs(_cross(axis,w/_length(w)))<.025,"两轮廓不平行。")
    t,u=sorted([float((p-a)@axis) for p in (c,d)])
    lo=max(0.,t);hi=min(_length(v),u)
    _check(hi-lo>.25*min(_length(v),_length(w)),"两边轮廓没有足够的投影重合区。")
    normal=np.array([-axis[1],axis[0]])
    gap=float(((c+d)/2-a)@normal)
    start=a+gap/2*normal
    return [start+lo*axis,start+hi*axis],abs(gap)


def _arc3(points):
    """Sample the unique directed arc from A to C through B, including both endpoints."""
    a,b,c=points
    ab=b-a;ac=c-a
    den=2*_cross(ab,ac)
    _check(abs(den)>1.e-6*_length(ab)*_length(ac),"三点不能重复或共线。")
    middle=a+np.array([ac[1]*(ab@ab)-ab[1]*(ac@ac), ab[0]*(ac@ac)-ac[0]*(ab@ab)])/den
    radius=_length(a-middle)
    t0,t1,t2=(math.atan2((p-middle)[1],(p-middle)[0]) for p in (a,b,c))
    sweep=(t2-t0)%math.tau
    if (t1-t0)%math.tau>sweep:
        sweep-=math.tau
    n=max(2, int(math.ceil(abs(sweep)/math.radians(5))))
    if n%2:
        n+=1
    return [middle+radius*np.array([math.cos(t),math.sin(t)]) for t in np.linspace(t0,t0+sweep,n+1)],radius


def _segment(src,s):
    kind=s["kind"]
    gap=radius=None
    if kind in ("centerline","paired_contours"):
        n=1 if kind=="centerline" else 2
        _check("points" not in s and len(s.get("handles",[]))==n,f"{kind} 需要 {n} 个叶图元句柄。")
        rows=[src.row(ref) for ref in s["handles"]]
        for row in rows:
            role=_edge_style(row)
            _check(role!="annotation",
                   f"图元 {row['handle']} 是标注、引线或投影构造图元，不能作为构件路径。请查找有实体轮廓佐证的轴线。")
            if n==2:
                _check(role=="edge",f"图元 {row['handle']} 不是可见实体边，不能用于成对轮廓。")
        if n==2:
            points,gap=_pair(*rows)
            _check(gap*src.scale>.05,"两轮廓间距为零或过小。")
            if len(points)==3:
                points,radius=_arc3(points)
        elif "cos_axis_xy" in rows[0]:
            _check(rows[0]["sweep_rad"]<math.tau-.001,"完整圆不能直接作为管路。")
            _radius(rows[0])
            points,radius=_arc3([_curve(rows[0],t) for t in (0,.5,1)])
        else:
            points=list(_line(rows[0]))
    else:
        _check("handles" not in s and len(s.get("points",[]))>=2,f"{kind} 需要逐点引用。")
        points=[src.point(ref) for ref in s["points"]]
        if kind=="arc3":
            _check(len(points)==3,"arc3 需要起点、弧上点和终点。")
            points,radius=_arc3(points)
    if s.get("reverse"):
        points.reverse()
    return [src.in_view(p) for p in points],None if gap is None else gap*src.scale, None if radius is None else radius*src.scale


def _dist_to_path(p,points):
    distances=[]
    for a,b in zip(points,points[1:]):
        v=b-a
        t=max(0.,min(1.,float((p-a)@v)/max(float(v@v),1.e-12)))
        distances.append(_length(p-a-t*v))
    return min(distances)


def _assemble_path(src,m,local):
    segments=[];gaps=[];radius=None
    # CAD stores arc winding independently of the route through a tube. Only
    # identify coincident ends, keeping the model's sequence and any explicit directions.
    alternatives={False: ()}
    for s in m["segments"]:
        points,gap,radius=_segment(src,s)
        pts=[local(p) for p in points]
        directions=(False,True) if "reverse" not in s and s["kind"] in ("centerline","paired_contours") else (False,)
        joined={}
        for flip in directions:
            start=pts[-1] if flip else pts[0]
            for previous_flip,choices in alternatives.items():
                if segments:
                    prev=segments[-1][0 if previous_flip else -1]
                    if _length(prev-start)>.5:
                        continue
                candidate=choices+(flip,)
                if flip not in joined or sum(candidate)<sum(joined[flip]):
                    joined[flip]=candidate
        _check(joined,f"{m['name']} 的第 {len(segments)+1} 段与上段端点未在 0.5 mm 内连接，请核对图元、排列顺序及指定方向。")
        alternatives=joined
        segments.append(pts)
        if gap is not None:
            gaps.append(gap)
    path=[];spans=[]
    for pts,flip in zip(segments,min(alternatives.values(),key=sum)):
        oriented=pts[::-1] if flip else pts
        spans.append(oriented)
        path.extend(oriented[1:] if path else oriented)
    _check(all(_length(b-a)>.01 for a,b in zip(path,path[1:])),"中心线路径包含重复点。")
    _check(not gaps or max(gaps)-min(gaps)<=max(2.,.1*min(gaps)),"不同段的轮廓间距不一致，须确认变径截面。")
    return path,gaps,radius if len(m["segments"])==1 else None,spans


def _member_junctions(members,routes):
    """Find side-view contacts of finite CAD runs with the interior of a measured member."""
    def measured(segment):
        return segment["kind"] in ("centerline","paired_contours")

    contacts=[]
    for i,(segments,spans) in enumerate(routes):
        # A tail drawn solely between picked points can run past a real junction.
        # Examine both ends in proposal order, after DXF winding has been resolved.
        for end,step in (("first",1),("last",-1)):
            indices=list(range(len(spans)))[::step]
            source=next((k for k in indices if measured(segments[k])),None)
            if source is None:
                continue
            point=spans[source][0 if step==1 else -1]
            tail=indices[:indices.index(source)]
            extra=sum(_length(b-a) for k in tail for a,b in zip(spans[k],spans[k][1:]))
            for j,(host_segments,host_spans) in enumerate(routes):
                if j==i:
                    continue
                host=members[j]
                section=max(host["height_mm"],members[i]["height_mm"])
                if min(_length(point-p) for p in (host_spans[0][0],host_spans[-1][-1]))<=section/2:
                    continue
                # Only exact axis contact within CAD join/sampling tolerance is conclusive.
                # Regions that merely overlap in a side projection need other views.
                matched=[(k,_dist_to_path(point,span)) for k,span in enumerate(host_spans)
                         if measured(host_segments[k])]
                if not matched:
                    continue
                k,gap=min(matched,key=lambda match:match[1])
                if gap>.5:
                    continue
                name=members[i]["name"]
                handles=segments[source]["handles"]
                host_handles=host_segments[k]["handles"]
                contact={"member":name,"end_in_proposal_order":end,"at_model_xz_mm":_arr2(point),
                         "source_handles":handles,"host":host["name"],"host_handles":host_handles,
                         "axis_gap_mm":round(gap,4),"point_extension_mm":round(extra,4)}
                contacts.append(contact)
                _check(extra<=section,
                       f"{name} 的有限图元 {handles} 已在 {host['name']} 的图元 {host_handles} 中段相接"
                       f"（侧视轴距 {gap:.2f} mm），随后仅凭选点又延伸 {extra:.2f} mm。"
                       "可直接在该接点终止路径；若原管仍在延续，请选覆盖延伸段的实际中心线或成对轮廓。")
    return contacts


def _profile(src,member,gaps,previous,notes,local,path):
    p=member["profile"];name=member["name"]
    values={};pending=[]
    if "shared_with" in p:
        target=previous.get(p["shared_with"])
        _check(target and len(p)==1,"共享截面必须独立指定此前已判读的构件名。")
        notes.append(f"{name} 与 {target['name']} 的管料规格由模型判读为共用，需要核对原图共用说明。")
        pending.append(notes[-1])
        values={k:target[k] for k in ("width_mm","height_mm","wall_mm","stock_od_mm") if k in target}
        values["section_source"]="model_selected_shared_profile"
    if "stock_text" in p:
        row=src.row(p["stock_text"]);label=_plain(row);match=_STOCK.search(label)
        _check(match,f"{name} 的 stock_text 引用 {row['handle']}（{row['type']}，原文“{label[:96]}”），"
               "未读到带直径符号的外径和带 T 的壁厚。可在 frame_evidence_cards(family=notes) 核对本管注记；"
               "没有相应注记可省略 stock，分别用 w、h 引用实测截面尺寸。只有侧视高度时可用 h 和 round=true 暂估，记录宽度和壁厚待核。")
        od,wall=(float(v)*src.scale for v in match.groups())
        _check(0<wall<od/2,"管料壁厚与外径冲突。")
        values.update(width_mm=od,height_mm=od,wall_mm=wall,stock_od_mm=od,section_source="model_selected_stock")
    if "oval_text" in p or "oval_side_height" in p:
        oval_ref=p.get("oval_text",p.get("stock_text"))
        _check(oval_ref and "oval_side_height" in p,"椭圆注记需引用 OVAL 原文并声明与侧视高度对应的轴。")
        row=src.row(oval_ref);label=_plain(row);match=_OVAL.search(label)
        _check(match,f"{name} 的 oval_text 引用 {row['handle']}（{row['type']}，原文“{label[:96]}”），"
               "缺少明确的 OVAL 标注。两轴尺寸仍须核对外轮廓；短格式可去掉 :oval1/:oval2，"
               "分别用 w、h 引用对应尺寸。若为料径后的括号尺寸，可用原注句柄.extent1 / .extent2，"
               "按侧视轮廓判定两轴方向；stock 只用于原料外径和壁厚。")
        h,w=(float(v)*src.scale for v in match.groups())
        if p["oval_side_height"]=="second":
            w,h=h,w
        values.update(width_mm=w,height_mm=h,section_source="model_selected_oval_stock")
    for key in ("width","height","wall"):
        if key+"_ref" in p:
            value=src.measure(p[key+"_ref"])
            prev=values.get(key+"_mm")
            if "oval_side_height" in p or key=="wall":
                _check(prev is None or abs(value-prev)<=max(.1,.03*value),f"{name} 的 {key} 图证互相冲突。")
            values[key+"_mm"]=value
            values["section_source"]="model_selected_dimension"
    width_ref=p.get("width_ref",{})
    height_ref=p.get("height_ref",{})
    _check(width_ref!=height_ref or width_ref.get("measure") not in ("extent1","extent2"),
           f"{name} 在两个方向重复使用了同一成品轴。请分别引用 extent1、extent2，并核对侧视方向。")
    if gaps:
        height=sum(gaps)/len(gaps)
        if "height_mm" in values:
            _check(abs(height-values["height_mm"])<=max(2.,.12*height),f"{name} 的管料截面高度与两侧外轮廓间距冲突。")
        else:
            values["height_mm"]=height
            values["section_source"]="model_selected_side_contours"
    if p.get("round_from_side"):
        _check("height_mm" in values,"侧视推圆缺少可测的侧视高度，请引用两侧轮廓。")
        _check("width_mm" not in values or math.isclose(values["width_mm"],values["height_mm"],abs_tol=.2),
               "圆截面假定与实测宽高冲突。")
        if "width_mm" not in values:
            values["width_mm"]=values["height_mm"]
            pending.append(f"{name} 仅有侧视高度 {values['height_mm']:.3g} mm，宽度按圆截面暂估，需要确认。")
            notes.extend(pending)
    _check(all(values.get(k,0)>.05 for k in ("width_mm","height_mm")),f"{name} 缺少截面宽高；请查询截面或给出明确待确认的侧视推圆。")
    _check(0<2*values.get("wall_mm",.001)<min(values["width_mm"],values["height_mm"]),f"{name} 壁厚与实测截面不一致。")
    if "wall_mm" not in values:
        pending.append(f"{name} 的壁厚未提供独立图证，需要确认。")
        notes.append(pending[-1])
    # The diameter of a blank is not an independent measurement of a formed section.
    od=values.get("stock_od_mm")
    if od and "stock_text" in p and "oval_side_height" not in p:
        for axis,other,label in (("width","height","横向宽度"),("height","width","侧视高度")):
            ref=p.get(axis+"_ref",{})
            if axis=="height" and gaps:
                continue
            if (not ref or ref.get("measure")=="stock_od") and abs(values[other+"_mm"]-od)>max(.5,.03*od):
                values.setdefault("unverified_finished_axes",[]).append(axis)
                pending.append(f"{name} 的成形截面{label}暂用料管外径 {values[axis+'_mm']:g} mm；另一方向的截面尺寸"
                               f"为 {values[other+'_mm']:g} mm。请核对截面图、正交视图或成形尺寸标注。")
                notes.append(pending[-1])
        stock_row=src.row(p["stock_text"])
        pairs=section_extent_pairs(_plain(stock_row))
        if len(pairs)==1 and not (width_ref or height_ref or gaps):
            handle=stock_row["handle"]
            pending.append(f"{name} 的原料注记还有截面尺寸 {pairs[0][0]:g} × {pairs[0][1]:g}；"
                           f"现取料管外径暂估。请结合侧视轮廓为 w、h 分别指定 {handle}.extent1、{handle}.extent2。")
            notes.append(pending[-1])
    if any(ref.get("measure") in ("extent1","extent2") and not _OVAL.search(_plain(src.row(ref)))
           for ref in (width_ref,height_ref)):
        pending.append(f"{name} 的成对外形尺寸给出了截面范围，实际轮廓形状仍需截面图确认。")
        notes.append(pending[-1])
    # A note attached to a different part of the same side view cannot justify this member's section.
    for key in ("stock_text","oval_text"):
        if key in p:
            row=src.row(p[key])
            if "anchor_xy" in row:
                anchor=local(_at(row,"anchor_xy"))
                dist=_dist_to_path(anchor,path)
                _check(dist<=max(values["height_mm"]*1.8,85.),
                       f"{name} 引用的管料文字远离此管；请查询对应截面尺寸或带尺寸的引线图证。")
    return values,pending


def _arr2(point):
    return [round(float(x),6) for x in point]


def _dimension_source(key,ref):
    def identifier(r):
        if isinstance(r,str):
            return r
        return r["handle"]+(f"@{r['occurrence']}" if "occurrence" in r else "")
    entities=ref["handles"] if "handles" in ref else [ref]
    return f"{key} / {'+'.join(map(identifier,entities))}.{ref['measure']}"


def _tube_end_checks(path,src,raw,dims,proposal):
    from frame_choice_tools import measure_tube_end_evidence
    checks={};pending=[];errors=[]
    for tube,label in (("head","头管"),("seat","座管")):
        bottom=tube+"_bottom";top=tube+"_top";attached=proposal.get("end_evidence",{}).get(tube)
        extra=attached["handles"] if attached else []
        for ref in extra:
            src.row(ref)  # Occurrences must identify real entities, including references offered as counterevidence.
        wall=(dims["head_od"]-dims["head_id"])/2 if tube=="head" else dims.get("seat_wall")
        result=measure_tube_end_evidence(path,raw[bottom].tolist(),raw[top].tolist(),dims[tube+"_od"]/src.scale,
                     wall=wall/src.scale if wall else None,view_bounds=src.bounds,extra_wall_handles=extra)
        checks[tube]=result
        if result["status"]=="conflict":
            end=bottom if result["replace_end"]=="start" else top
            alternatives=[]
            for row in result.get("candidates",[])[:4]:
                h=row["handle"]
                candidate=result.get("candidate_ref")
                if candidate and (candidate["handle"],candidate.get("occurrence",0))!=(h,row.get("occurrence",0)):
                    continue
                if "occurrence" in row:
                    h+=f"@{row['occurrence']}"
                walls=", ".join(str(v) for v in row.get("wall_handles",[]))
                alternatives.append(f"{h}.mid（相接管壁 {walls}）")
            length=result["extension_length"]*src.scale
            errors.append(f"{end}：所选{label}定位轴穿过受实体管壁支持的端面后又延长 {length:.2f} mm。"
                          f"{result['reason']} 可复核管口候选：{'；'.join(alternatives)}。"
                          "请自行核对并重选端点；有跨端延续的管壁，请在 end_evidence 中引用两侧实际轮廓及判读理由。")
        elif attached and result["status"]=="review":
            pending.append(f"{label}端部有另外提交的轮廓图证，需人工复核。{attached['reason']}；{result['reason']}")
    if errors:
        raise ValueError("\n".join(errors))
    return checks,pending


def _check_bb_bore(path,src,ref,origin,diameters):
    """A circle away from the registered bottom bracket needs a corresponding section rim."""
    if ref.get("measure")!="diameter":
        return
    row=src.row(ref)
    center=row["center_xy"]
    def concentric(point,other):
        return math.dist(point,other)*src.scale<=.05
    if concentric(center,origin):
        return
    from frame_agent_evidence import drawing_snapshot
    circles=[]
    for ring in drawing_snapshot(path)[1]:
        if ring["type"]=="CIRCLE" and (concentric(center,ring["center_xy"]) or concentric(origin,ring["center_xy"])):
            try:
                circles.append((ring,2*_radius(ring)*src.scale))
            except ValueError:
                continue
    bore=2*_radius(row)*src.scale
    design_ods=[v for v in diameters if v is not None and v>bore]
    if not design_ods:
        design_ods=[v for ring,v in circles if v>bore and concentric(origin,ring["center_xy"])]
    rims=[ring for ring,v in circles if concentric(center,ring["center_xy"]) and
          any(abs(v-od)<=.05 for od in design_ods)]
    if rims:
        src.used.update(rim["handle"] for rim in rims)
        return
    raise ValueError(f"bb_id 圆 {row['handle']} 的圆心不在五通基准，且其所在截面缺少与五通外径相符的同心外圆。"
                     "请选用五通本身的内圆或可配准截面的孔径图证，也可引用真实内径标注或沿用用户确认尺寸。")


def _revision_conflict(path,revision,ref,row,bounds):
    """Describe the actual cited mark, without choosing a revision for the model."""
    def placed(record,occurrence=None):
        name=record["handle"]+(f"@{occurrence}" if occurrence is not None else "")
        point=record.get("anchor_xy")
        if not point:
            return name
        x,y=point
        location=f"({x:g}, {y:g})"
        if bounds:
            within=bounds[0]<=x<=bounds[2] and bounds[1]<=y<=bounds[3]
            location+="，在所选侧视窗口"+("内" if within else "外")
        return f"{name} [{location}]"

    at=placed(row,ref.get("occurrence") if isinstance(ref,dict) else None)
    excerpt=_plain(row).strip()[:180] or "无可读文字"
    message=f"所选版次与引用的图签不符。revision 提交“{revision[:180]}”，revision_text 引用 {at}（{row['type']}），原文“{excerpt}”。"
    # Only an exact text match can be listed as a possible mark elsewhere.
    # Its location does not prove that it belongs to the chosen side view.
    if len(revision)<=48:
        from frame_agent_evidence import drawing_snapshot
        exact=[placed(r,r["occurrence"]) for r in drawing_snapshot(path)[1]
               if r["type"] in ("TEXT","MTEXT","ATTRIB","ATTDEF")
               and _plain(r).strip().casefold()==revision.casefold()][:4]
        if exact:
            message+=" 本图另有与提交文字完全相同的标记："+"；".join(exact)+"。请复核各自所属视图。"
    return message+" revision 请逐字摘取适用图签或修订标记中的版次文字；把改版原因、尺寸推断和选图依据写入 topology_reasoning。"


def resolve_model_plan(path,proposal,*,unit_info=None,bb_outer_mm=None):
    """Independently remeasure all references supplied by the model; no automatic layout is consulted."""
    _schema(proposal,AGENT_TOOL_SCHEMA,"proposal")
    _check(proposal["topology_reasoning"].strip(),"topology_reasoning 需要说明模型从图中判断的车架结构。")
    src=_Sources(path,proposal,unit_info or drawing_unit_info(path))
    if "revision" in proposal or "revision_text" in proposal:
        _check("revision" in proposal and "revision_text" in proposal,"版次需要同时提交 revision 和原图标记 revision_text。")
        ref=proposal["revision_text"]
        row=src.row(ref)
        if proposal["revision"].casefold() not in _plain(row).casefold():
            raise ValueError(_revision_conflict(path,proposal["revision"],ref,row,src.bounds))
    raw={k:src.in_view(src.point(ref)) for k,ref in proposal["landmarks"].items()}
    origin=raw["bb"]
    sign=1 if raw["head_bottom"][0]>origin[0] else -1
    def local(p):
        return (p-origin)*np.array([sign,1.])*src.scale
    witness=RouteWitness(path,src,origin,sign)
    section_check=SectionAxisCheck(path,src)
    lm={k:local(v) for k,v in raw.items()}
    _check(lm["rear_axle"][0]<0<lm["head_bottom"][0] and lm["seat_top"][1]>lm["seat_bottom"][1]>=-.5
           and lm["head_top"][1]>lm["head_bottom"][1],"基准点在侧视图中的相对位置不一致，请检查五通、后轴、头管、座管位置。")
    dim_refs=proposal["dimensions"]
    dims={};errors=[]
    required=AGENT_TOOL_SCHEMA["properties"]["dimensions"]["required"]
    for key,ref in dim_refs.items():
        try:
            value=src.measure(ref)
            _check(math.isfinite(value) and value>.05,f"实测值 {value:g} mm 不是有效尺寸。")
            dims[key]=value
        except ValueError as error:
            instruction=("这是必填引用，请从本图选择与该尺寸对应的图元。"
                         if key in required else
                         "这是可选覆盖项。可更换图证，或移除此项后由辅助视图复核；若缺少必要图证，提交仍会被拒绝。")
            errors.append(f"{_dimension_source(key,ref)}：{error} {instruction}")
    if errors:
        raise ValueError("\n".join(errors))
    if "bb_id" in dim_refs:
        _check_bb_bore(path,src,dim_refs["bb_id"],origin,[dims.get("bb_od"),bb_outer_mm])
    dims.update(head_length=_length(lm["head_top"]-lm["head_bottom"]),seat_length=_length(lm["seat_top"]-lm["seat_bottom"]),
                seat_axis_from_bb=_length(lm["seat_top"]))
    _check(dims["head_od"]>dims["head_id"],
           f"{_dimension_source('head_od',dim_refs['head_od'])} 与 {_dimension_source('head_id',dim_refs['head_id'])}：头管外径须大于内径。")
    _check(all(math.isfinite(dims[k]) and dims[k]>.05 for k in ("head_length","seat_length","seat_axis_from_bb")),
           "所选头管、座管端点或五通基准过近，缺少可测长度。")
    if "bb_id" in dims and "bb_od" in dims:
        _check(dims["bb_id"]<dims["bb_od"],f"{_dimension_source('bb_id',dim_refs['bb_id'])} 与 {_dimension_source('bb_od',dim_refs['bb_od'])}：五通内外径冲突。")
    if "seat_wall" in dims:
        _check(2*dims["seat_wall"]<dims["seat_od"],f"{_dimension_source('seat_wall',dim_refs['seat_wall'])} 与 {_dimension_source('seat_od',dim_refs['seat_od'])}：座管壁厚和外径冲突。")
    # If a selected head diameter is from a composite callout, check its third (axial length) field independently.
    for key in ("head_id","head_od"):
        ref=dim_refs[key]
        if ref["measure"] in ("head_inner","head_outer"):
            row=src.row(ref);label=_plain(row)
            match=_HEAD.search(label)
            if not match:
                match=dimensioned_diameter_tuple(row,label)
                # The same axial length elsewhere on a sheet cannot register a diameter label.
                vector=raw["head_top"]-raw["head_bottom"]
                unit=vector/_length(vector)
                ends=[np.asarray(p)-raw["head_bottom"] for p in row["extension_points_xy"]]
                stations=sorted(float(p@unit)*src.scale for p in ends)
                lateral=max(abs(_cross(p,unit))*src.scale for p in ends)
                tol=max(.5,dims["head_length"]*.01)
                _check(max(abs(stations[0]),abs(stations[1]-dims["head_length"]))<=tol and lateral<=dims["head_od"]/2+tol,
                       f"{_dimension_source(key,ref)}：单直径符号的复合标注，其两条尺寸界线须分别定位到所选头管的两个端面。")
            axial=match[3]
            stated=float(axial)*src.scale if axial!="<>" else None
            if axial=="<>":
                pts=row.get("extension_points_xy",[])
                if len(pts)==2:
                    stated=math.dist(*pts)*src.scale
            if stated is not None:
                _check(abs(stated-dims["head_length"])<max(1.,.025*stated),f"{_dimension_source(key,ref)}：头管标注长度 {stated:g} mm 与所选两端点距离 {dims['head_length']:g} mm 不一致。")
    end_checks,end_notes=_tube_end_checks(path,src,raw,dims,proposal)
    notes=proposal["uncertainties"]+end_notes;pending=notes.copy();previous={};members=[];profiles=[];routes=[]
    for m in proposal["members"]:
        name=m["name"];role=m["role"]
        _check(name not in previous,"构件名称重复。")
        allowed={"main":("top","down","curved"),"brace":("brace",),"chainstay":("chainstay",),"seatstay":("seatstay",)}
        pts,gaps,radius,spans=_assemble_path(src,m,local)
        witness.check(m,spans)
        section=m["section"]
        if section=="curved" and role in ("seatstay","chainstay","brace") and len(pts)>2:
            # "curved" describes the measured route. Paired or single construction
            # and downstream section lookup follow the model's explicit member role.
            if max(_dist_to_path(p,[pts[0],pts[-1]]) for p in pts[1:-1])>.5:
                section=role
        _check(section in allowed[role],
               f"{name} 的角色 {role} 可配 section={'/'.join(allowed[role])}。弯曲几何用 segments 表达。")
        values,needs=_profile(src,m,gaps,previous,notes,local,pts)
        axis_check=section_check.check(m,values["width_mm"],values["height_mm"])
        if axis_check:
            values["section_orientation_check"]=axis_check
            if axis_check["status"]=="review" and not gaps:
                note=f"{name} 的成形截面方向缺少一致的多站双壁佐证，保留模型所选宽高，待核对截面方向。"
                notes.append(note);needs.append(note)
        pending.extend(needs)
        w=values["width_mm"];h=values["height_mm"]
        _check(sum(_length(b-a) for a,b in zip(pts,pts[1:]))>min(w,h)*.8,
               f"{name} 的中心线短于所选截面，请核对它是否为管口或局部细节。")
        for other,_,_ in profiles:
            if len(pts)==len(other):
                same=all(_length(a-b)<.1 for a,b in zip(pts,other))
                flipped=all(_length(a-b)<.1 for a,b in zip(pts,reversed(other)))
                _check(not (same or flipped),f"{name} 重复使用另一根构件的中心线路径。")
        margin=max(dims["head_od"],dims["seat_od"],w,h)
        xmin=lm["rear_axle"][0]-margin*2
        xmax=max(lm["head_top"][0],lm["head_bottom"][0])+margin*2
        zmax=max(lm["head_top"][1],lm["seat_top"][1])+margin*2
        _check(all(xmin<=p[0]<=xmax and -margin*2<=p[1]<=zmax for p in pts),f"{name} 路径远离所选车架侧视图。")
        if role in ("chainstay","seatstay"):
            if _length(pts[0]-lm["rear_axle"])<_length(pts[-1]-lm["rear_axle"]):
                pts.reverse()
            _check(_length(pts[-1]-lm["rear_axle"])<=max(.28*_length(lm["rear_axle"]),margin*1.5),
                   f"{name} 后端远离后轴。")
            if role=="chainstay":
                _check(_length(pts[0]-lm["bb"])<=margin*2,"后下叉前端与五通不相交。")
        handles=list(dict.fromkeys(_handles(m)))
        if "shared_with" in m["profile"]:
            handles+=previous[m["profile"]["shared_with"]]["handles"]
        output={"name":name,"role":role,"section":section,"path":[_arr2(p) for p in pts],
                **values,"handles":list(dict.fromkeys(handles)),"interpretation":m["interpretation"],
                "profile_evidence":m["profile"]}
        if 'y_offset_mm' in m or m.get('standalone'):
            output.update(y_offset_mm=m.get('y_offset_mm',0.),standalone=m.get('standalone',False))
            note=f"{name}：模型选择横向位置 {m.get('y_offset_mm',0.):g} mm，独立附件={bool(m.get('standalone'))}。须复核安装位置和交叠。"
            notes.append(note);pending.append(note)
        if m.get('side_walls'):
            _check(role in ('main','brace'),'成形外壁放样目前支持主梁或撑杆。')
            from frame_wall_lofts import resolve_wall_stations
            formed=resolve_wall_stations(src,m,pts,origin,sign,w,values['wall_mm'])
            output['formed_wall_sections']=formed
            output['path']=[row['center_xz_mm'] for row in formed['stations']]
            output['section_orientation_check']={'status':'supported','basis':'model_selected_visible_side_walls'}
            notes.extend(f"{name}：{note}" for note in formed['limitations'])
            if max(formed['trimmed_axis_ends_mm'])>.1:
                notes.append(f"{name}：路径两端超出实测管壁的部分为 {formed['trimmed_axis_ends_mm']} mm，放样仅覆盖原图双壁连续范围。")
        if (role in ("main","brace") and len(spans)>1 and any(len(span)>2 for span in spans)
                and all(s["kind"] in ("centerline","paired_contours") for s in m["segments"])):
            # The model chose these entities and their order. Preserve where each
            # source line/arc ends even though the shared display path is sampled.
            last=0
            output["source_path_segments"]=[]
            for span in spans:
                last+=len(span)-1
                output["source_path_segments"].append({"kind":"line" if len(span)==2 else "arc",
                                                       "last_station":last})
        if radius is not None:
            output.update(curve="circular_arc",radius_mm=round(radius,6))
        members.append(output);previous[name]=output
        profiles.append((pts,margin,role))
        routes.append((m["segments"],spans))
    junctions=_member_junctions(members,routes)
    _check(any(role=="main" for _,_,role in profiles),"缺少至少一根有图证的主梁。")
    # A physical tube can terminate at a drawn end face. A hinged assembly may
    # legitimately have two such terminations and an open space between them.
    from frame_member_readback import FinishedTubeEnds
    end_reader=FinishedTubeEnds(path,src.bounds)
    finished_ends=[]
    def paper(p):
        return origin+p*np.array([sign,1.])/src.scale
    supports=[[lm["head_bottom"],lm["head_top"]],[lm["seat_bottom"],lm["seat_top"]],[lm["bb"],lm["bb"]]]
    for i,(pts,margin,role) in enumerate(profiles):
        if proposal['members'][i].get('standalone'):
            continue
        if role=="seatstay" and _dist_to_path(pts[0],supports[1])>margin*2:
            # A split-seat frame can carry both upper stays on a separate strut.
            # The submitted finite support path and both sections bound this side-view check.
            joined=any(_dist_to_path(pts[0],axis)<=(members[j]["height_mm"]+members[i]["height_mm"])/2
                       for j,(axis,_,other_role) in enumerate(profiles) if other_role in ("main","brace"))
            _check(joined,f"{members[i]['name']} 的前端未接到座管、已选主梁或撑杆的侧视截面。"
                          "请核对该处实际宿主的有限轴线、两侧管壁或端面，保留原图的真实终点。")
        if role not in ("main","brace"):
            continue
        paths=supports+[other for j,(other,_,_) in enumerate(profiles) if i!=j]
        height=members[i]["height_mm"]/src.scale
        endings=[end_reader.match(paper(pts[k]),paper(pts[t]),height) for k,t in ((0,1),(-1,-2))]
        if all(end and not end["walls_face_proposed_span"] for end in endings) and all(
                s["kind"]=="points" for s in proposal["members"][i]["segments"]):
            faces="、".join(end["cap"] for end in endings)
            raise ValueError(f"{members[i]['name']} 所连 {faces} 两处端面的管壁均向区间外终止；"
                             "两点连线不能证明中间存在管体。请删除补连段；如有另一独立零件，"
                             "应提交该件自身的原图轮廓或轴线，保留真实开口并单独检查装配。")
        for endpoint,end in zip((pts[0],pts[-1]),endings):
            finished=bool(end and end["walls_face_proposed_span"])
            if finished:
                finished_ends.append(dict(member=members[i]["name"],end_xz_mm=_arr2(endpoint),**end))
            _check(finished or min(_dist_to_path(endpoint,p) for p in paths)<=max(8.,margin*1.25),
                   f"{members[i]['name']} 的端点无法连接已选车架节点或另一根管。")
    for cut in proposal.get('assembly_cuts',[]):
        _check(cut['target']!=cut['tool'],'宿主与切削工具不能是同一件。')
        for ref in cut['handles']:
            src.row(ref)
    meta={"source_handles":sorted(src.used),"units":src.units,"drawing_unit_to_mm":src.scale,"unit_source":src.unit_source,
          "revision":proposal.get("revision"),"view_bounds":src.bounds,"pending_confirmation":list(dict.fromkeys(pending)),
          "topology_reasoning":proposal["topology_reasoning"]}
    evidence={"plan_source":"model_selected_drawing_entities","landmark_refs":proposal["landmarks"],
              "tube_end_checks":end_checks,"member_junctions":junctions,"finished_member_ends":finished_ends,
              "dimension_refs":proposal["dimensions"],"source_landmarks_xy":{k:_arr2(p) for k,p in raw.items()},**meta}
    return {"origin_drawing_xy":_arr2(origin),"x_sign":sign,"z_sign":1,"drawing_unit_to_mm":src.scale,
            "lateral_axis":"positive_y_rider_left",
            "landmarks":{k:_arr2(v) for k,v in lm.items()},"members":members,
            "assembly_cuts":proposal.get('assembly_cuts',[]),
            "dimensions":{k:round(v,6) for k,v in dims.items()},"evidence":evidence,"assumptions":list(dict.fromkeys(notes))},meta
