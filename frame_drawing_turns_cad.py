"""Construct a registered rotational detail and independently measure exported STEP solids."""
import math
import FreeCAD as App
import Part
from frame_shape_quality import boolean_ready


def _plane(item):
    return tuple(App.Vector(*item[k]) for k in ("axis_origin_xyz","axis_direction_xyz","plane_direction_xyz"))


def _pad_face(item,band):
    o,t,u=_plane(item); n=App.Vector(0,1,0)
    def at(q):
        return o+u*q[0]+n*q[1]+t*band["start_mm"]
    edges=[]
    for edge in item["end_outline"]:
        a,b=at(edge["start"]),at(edge["end"])
        edges.append(Part.Arc(a,at(edge["mid"]),b).toShape() if "mid" in edge else Part.makeLine(a,b))
    wire=Part.Wire(edges)
    if not wire.isClosed() or not wire.isValid():
        raise ValueError("端视安装底座不构成唯一有效封闭轮廓。")
    face=Part.Face(wire)
    r=band["radius_mm"]
    if all(abs((v-o).dot(u))<=r+.001 for edge in wire.Edges for v in edge.discretize(Number=24)):
        return face
    extent=max(abs((v.Point-o).dot(n)) for v in wire.Vertexes)+2*max(r,face.BoundBox.DiagonalLength)
    pts=[at(q) for q in ((-r,-extent),(r,-extent),(r,extent),(-r,extent),(-r,-extent))]
    trimmed=face.common(Part.Face(Part.makePolygon(pts)))
    if len(trimmed.Faces)!=1 or trimmed.Area<1.e-6:
        raise ValueError("端视轮廓与侧影边界未形成单一底座截面。")
    return trimmed.Faces[0]


def _landing(item,parts):
    fit=item["hidden_fit"]
    shapes=dict(parts or {})
    host=shapes.get(fit["component"])
    if host is None:
        raise ValueError("当前实体中未找到原图指定的安装宿主，请核对构件角色和左右。")
    host=boolean_ready(host)
    o,t,u=_plane(item);n=App.Vector(0,1,0)
    last=fit["at"]=="end"
    band=item["bands"][-1 if last else 0]; face=_pad_face(item,band)
    direction=t if last else -t
    if last:face=face.translated(t*(band["end_mm"]-band["start_mm"]))
    c=o+t*band["end_mm" if last else "start_mm"]
    r=band["radius_mm"]*2
    a,b=(v-o.y for v in fit["overlap_y_mm"])
    pts=[c+u*x+n*y for x,y in ((-r,a),(r,a),(r,b),(-r,b),(-r,a))]
    foot=face.common(Part.Face(Part.makePolygon(pts)))
    if len(foot.Faces)!=1 or foot.Area<.0001:
        raise ValueError("可见底座与宿主管壁在投影中没有唯一的重合面积。")
    foot=foot.Faces[0]
    rays,_=_contact_rays(foot,host,direction,fit['max_allowance_mm'])
    if max(d for _,d in rays)<=1e-6:return host,foot,direction,0.
    return host,foot,direction,fit['max_allowance_mm']


def _contact_rays(foot,host,direction,reach):
    """Test the mounting footprint rather than only its closest point."""
    a,b,c,d=foot.ParameterRange
    result=[];total=0
    for i in range(10):
        for j in range(10):
            p=foot.valueAt(a+(b-a)*(i+.5)/10,c+(d-c)*(j+.5)/10)
            if not foot.isInside(p,1e-7,True):continue
            total+=1
            if host.isInside(p,1e-7,True):result.append((p,0.));continue
            common=host.common(Part.makeLine(p,p+direction*reach))
            stations=[(v.Point-p).dot(direction) for v in common.Vertexes]
            if not stations:continue
            result.append((p,max(0.,min(stations))))
    if not result or len(result)<max(3,.5*total):
        raise ValueError('底座有效支撑投影不足一半或仅为点线接触；请重新核对宿主、安装位置和截面。')
    return result,total


def _landing_extension(host,foot,direction,depth):
    probe=boolean_ready(foot.extrude(direction*depth))
    contact=boolean_ready(probe.common(host))
    # Back-sweep the actual receiver intersection to the base. This constructs
    # the receiver's projected support region, excluding overhanging corners.
    shadows=[contact]
    for face in contact.Faces:
        swept=face.extrude(-direction*(depth+.02))
        swept.fixTolerance(.001)
        if swept.Volume<0:swept.reverse()
        if swept.isValid() and swept.Solids and swept.Volume>1e-8:shadows.append(swept)
    shadow=boolean_ready(shadows[0].multiFuse(shadows[1:]).removeSplitter())
    trimmed=boolean_ready(boolean_ready(probe.common(shadow)).cut(host))
    pieces=[s for s in trimmed.Solids if s.distToShape(foot)[0]<=1e-6]
    if not pieces:raise ValueError('无法生成与原底座相连的贴合面。'+str({'probe_volume':probe.Volume,
        'receiver_intersection':contact.Volume,'sweeps':len(shadows),'trimmed_solids':len(trimmed.Solids),
        'base_distances':[s.distToShape(foot)[0] for s in trimmed.Solids]}))
    return pieces


def make_turned_part(item,parts=None):
    if item.get('fit_options') and not item.get('hidden_fit'):
        raise ValueError('原图已有安装宿主候选，必须选择fit_hidden_to并通过接触核查；不能去掉安装约束后把悬空件作为完成结果。')
    o,t,_=_plane(item); sections=[]
    for b in item["bands"]:
        length=b["end_mm"]-b["start_mm"]
        if b["section"]=="round":
            shape=Part.makeCylinder(b["radius_mm"],length,o+t*b["start_mm"],t)
        else:
            shape=_pad_face(item,b).extrude(t*length)
        sections.append(shape)
    if item.get("hidden_fit"):
        host,foot,direction,depth=_landing(item,parts)
        if depth>1.e-6:sections.extend(_landing_extension(host,foot,direction,depth))
    shape=sections[0].multiFuse(sections[1:]).removeSplitter()
    if not shape.isValid() or len(shape.Solids)!=1 or shape.Volume<=0:
        raise ValueError("阶梯区段未连接成一个有效实体，请确认肩面及相邻实测直径。")
    return boolean_ready(shape.Solids[0])


def measure_turned_part(shape,item,index=1,parts=None):
    from frame_profile_extrusions_cad import _curve_gap
    shape=boolean_ready(shape)
    o,t,u=_plane(item);n=App.Vector(0,1,0)
    checks=[]
    if item.get('fit_options') and not item.get('hidden_fit'):
        checks.append({'field':f'drawing_turn_{index}_mount_constraint','expected':1,'measured':0,
                       'unit':'selected_host','passed':False})
    def record(key,target,value,unit="mm",tol=.04):
        checks.append({"field":f"drawing_turn_{index}_{key}","expected":round(target,6),
                       "measured":None if value is None else round(value,6),"unit":unit,
                       "passed":value is not None and abs(value-target)<=tol})
    cyl=[f for f in shape.Faces if f.Surface.TypeId=="Part::GeomCylinder" and abs(f.Surface.Axis.dot(t))>.99998]
    volume=0.
    for j,b in enumerate(item["bands"],1):
        start,end,r=b["start_mm"],b["end_mm"],b["radius_mm"]
        label=f"section_{j}_"
        if b["section"]=="round":
            def rank(face):
                surf=face.Surface
                station=(face.CenterOfMass-o).dot(t)
                return abs(2*surf.Radius-2*r)+abs((start+end)*.5-station)+((surf.Center-o)-t*(surf.Center-o).dot(t)).Length
            face=min(cyl,key=rank) if cyl else None
            surf=face.Surface if face is not None else None
            endpoints=[(v.Point-o).dot(t) for v in face.Vertexes] if face is not None else []
            record(label+"diameter",2*r,2*surf.Radius if surf else None)
            record(label+"axis_offset",0,((surf.Center-o)-t*(surf.Center-o).dot(t)).Length if surf else None)
            record(label+"start",start,min(endpoints) if endpoints else None)
            record(label+"end",end,max(endpoints) if endpoints else None)
            volume+=math.pi*r*r*(end-start)
        else:
            face=_pad_face(item,b)
            # Cut halfway through the source-supported band, compare all real boundary
            # curves (not just a bounding box), including the non-circular mounting base.
            mid=(end+start)*.5
            base=o+t*mid
            size=max(1.,face.BoundBox.DiagonalLength,shape.BoundBox.DiagonalLength)*2
            points=[base+u*(ix*size)+n*(iy*size) for ix,iy in ((-1,-1),(1,-1),(1,1),(-1,1),(-1,-1))]
            section=shape.section(Part.Face(Part.makePolygon(points)))
            wanted=face.OuterWire.translated(t*(mid-start))
            gap=None if section.isNull() or not section.Edges else _curve_gap(wanted,section)
            record(label+"end_outline_gap",0,gap)
            volume+=face.Area*(end-start)
    if item.get("hidden_fit"):
        host,foot,direction,depth=_landing(item,parts)
        band=item["bands"][-1 if item["hidden_fit"]["at"]=="end" else 0]
        pos=band["end_mm"] if item["hidden_fit"]["at"]=="end" else band["start_mm"]
        tail=o+t*pos
        actual=max((v.Point-tail).dot(direction) for v in shape.Vertexes)
        # A saddle has varying depth, measured independently across the footprint.
        checks.append({'field':f'drawing_turn_{index}_hidden_axial_allowance','expected_max':item['hidden_fit']['max_allowance_mm'],
                       'measured':round(actual,6),'unit':'mm',
                       'passed':-.02<=actual<=item['hidden_fit']['max_allowance_mm']+.02})
        record("mount_gap",0,shape.distToShape(host)[0],tol=.02)
        rays,total=_contact_rays(foot,host,direction,item['hidden_fit']['max_allowance_mm'])
        checks.append({'field':f'drawing_turn_{index}_mount_projected_support_fraction','expected_min':.5,
                       'measured':len(rays)/total,'unit':'fraction','passed':len(rays)>=.5*total})
        supported=0
        for p,required in rays:
            if required<=.001:supported+=shape.distToShape(Part.Vertex(p))[0]<=.02
            else:supported+=shape.common(Part.makeLine(p,p+direction*required)).Length>=required-.02
        record('mount_supported_fraction',1.,supported/len(rays),'fraction',.001)
        record('mount_overlap_volume',0.,sum(s.Volume for s in shape.common(host).Solids),'mm3',.0001)
        area=sum(a.common(b).Area for a in shape.Faces for b in host.Faces
                 if a.BoundBox.intersect(b.BoundBox) and a.distToShape(b)[0]<1e-6)
        checks.append({'field':f'drawing_turn_{index}_mount_contact_area','expected_min':.00001,
                       'measured':round(area,6),'unit':'mm2','passed':area>.00001})
        if depth>1e-6:volume+=sum(s.Volume for s in _landing_extension(host,foot,direction,depth))
    record("net_volume",volume,shape.Volume,"mm3",max(.02,volume*1.e-5))
    return checks


def audit_turned_parts(dxf,side,proposals,objects):
    from frame_drawing_turns import resolve_turned_parts
    solids=[(obj.Label,s) for obj in objects for s in obj.Shape.Solids]
    shapes={obj.Label:obj.Shape for obj in objects if obj.Shape.Solids}
    results=[]
    pairs={}
    for i,p in enumerate(proposals,1):
        check={"id":f"turned-{i}","label":p["name"],"handles":[]}
        results.append(check)
        try:
            item,=resolve_turned_parts(dxf,side,[p])
            check.update(handles=item["handles"],source_refs=item["source_refs"],source_registration=item["registration"])
            o,t,_=_plane(item)
            shaft=next(b for b in item["bands"] if b["section"]=="round")
            q=o+t*((shaft["start_mm"]+shaft["end_mm"])*.5)
            wanted_radius=shaft["radius_mm"]
            near=[]
            for solid_index,(label,s) in enumerate(solids):
                faces=[f for f in s.Faces if f.Surface.TypeId=="Part::GeomCylinder" and abs(f.Surface.Axis.dot(t))>.999 and
                       abs(f.Surface.Radius-wanted_radius)<=max(.1,wanted_radius*.1) and
                       (f.CenterOfMass-q).Length<max(.5,wanted_radius)]
                if not faces:
                    continue
                metrics=measure_turned_part(s,item,i,shapes)
                shaft_face=min(faces,key=lambda face:(face.CenterOfMass-q).Length)
                near.append((sum(not m["passed"] for m in metrics),label,metrics,solid_index,shaft_face.Surface.Center.y))
            if not near:
                check.update(status="missing",reason="重新打开 STEP 后，在图示安装位置未找到对应轴向及外径的台阶工作面。");continue
            failed,label,metrics,solid_index,axis_y=min(near,key=lambda x:x[0])
            matches=sum(entry[0]==0 for entry in near)
            unique=matches==1
            check.update(status="mismatch" if failed else "matched" if unique else "unresolved",
                         measured={"component":label,"checks":metrics,"matching_solids":matches,"axis_y_mm":round(axis_y,6)},
                         reason="重新从原图解算轴线、每段直径和长度、端视位置/底座，再与 STEP 实际柱面、边界及体积比较。"+
                                ("隐藏安装接口按采样接触区域贴合宿主管壁，仍属工程近似；已另查支撑覆盖与交叠。" if item.get("hidden_fit") else ""))
            reg=item["registration"]
            if reg["spacing_ref"] and not failed and unique:
                pair_id=reg["axis_ref"],reg["spacing_ref"]
                pairs.setdefault(pair_id,[]).append((check,solid_index,axis_y,reg["spacing_mm"]))
        except (KeyError,ValueError,RuntimeError,Part.OCCError) as exc:
            check.update(status="unresolved",reason=f"当前图证不能独立确认回转件：{exc}")
    for located in pairs.values():
        if len(located)<2:
            continue
        values=[entry[2] for entry in located]
        span=max(values)-min(values)
        distinct=len({entry[1] for entry in located})==2 and len(located)==2
        for check,_,_,expected in located:
            passed=distinct and abs(span-expected)<=.04
            check["measured"]["checks"].append({"field":"pair_axis_spacing","expected":round(expected,6),
                "measured":round(span,6),"unit":"mm","passed":passed})
            if not passed:
                check.update(status="mismatch",reason="在 STEP 中独立搜索两根工作圆柱，实测轴间距或独立实体数量与原图的成对标注不符。")
    return results
