"""Compare registered auxiliary planes with independently reopened STEP material."""
from collections import defaultdict
import math

from frame_detail_joints import _registered_views, _uv, _wires, registered_auxiliary_routes
from frame_infer_sections import _circle_radius, _dist_segment, _dot, _inside, _read_annotations, _sub


def _source_plates(dims,raw,side,sections):
    """Require both physical end plates, an actual projector to the signed path, and a bore dimension."""
    groups=defaultdict(list)
    axes=[]
    for edge in raw:
        if edge["scope"] and not edge.get("annotation_edge"):
            groups[edge["scope"]].append(edge)
        if edge["type"]=="LINE" and edge["centerline"]:
            axes.append(edge)
    placed=defaultdict(list)
    for view in _registered_views(dims,raw,side,sections):
        path=view["path"]
        for scope,rows in groups.items():
            circles=[g for g in rows if g["type"]=="CIRCLE" and not g["centerline"]]
            if len(circles)!=1:
                continue
            circle=circles[0]
            center=circle["center_xy"]
            if abs(_uv(view,center)[1])>.25:
                continue
            radius=_circle_radius(circle)
            if not radius or radius<=.25:
                continue
            dims_here=[d for d in dims if d["type"]=="diameter" and d.get("definition_xy")
                       and abs(d["measurement"]-2*radius)<.08
                       and abs(math.dist(d["definition_xy"],center)-radius)<.12]
            if not dims_here:
                continue
            linked=[]
            for line in axes:
                a,b=line["start_xy"],line["end_xy"]
                length=math.dist(a,b)
                if (length<=2*radius or _dist_segment(center,a,b)>.12
                        or abs(_dot(_sub(b,a),view["l"]))>.02*length):
                    continue
                for endpoint in (a,b):
                    if min(_dist_segment(endpoint,p,q) for p,q in zip(path,path[1:]))>.2:
                        continue
                    if math.dist(endpoint,center)>2*radius:
                        linked.append((endpoint,line["handle"]))
            if not linked or any(math.dist(linked[0][0],p)>.2 for p,h in linked):
                continue
            # The bore must lie inside a single unbranched material outline on both sides of the view centre.
            enclosing=[(poly,handles) for poly,_,handles in _wires(rows) if _inside(center,poly)]
            if len(enclosing)!=1:
                continue
            poly,handles=enclosing[0]
            lateral=[_uv(view,p)[1] for p in poly]
            room=min(max(lateral),-min(lateral))
            offsets=[s*room*f for f in (.22,.44) for s in (-1,1)]
            if (min(abs(x) for x in offsets)<1.4*radius or any(
                    not _inside([center[i]+x*view["n"][i] for i in (0,1)],poly) for x in offsets)):
                continue
            point,projector=linked[0]
            bb=side["origin_drawing_xy"]
            sign=side["x_sign"]
            station=[(point[0]-bb[0])*sign,point[1]-bb[1]]
            tangent=[view["l"][0]*sign,view["l"][1]]
            refs=[h for h,_,_ in scope]+[circle["handle"],dims_here[0]["handle"],projector,*view["handles"],*handles]
            placed[scope,circle["handle"]].append(dict(station=station,tangent=tangent,offsets=offsets,
                                                       diameter=2*radius,handles=list(dict.fromkeys(refs))))
    for candidates in placed.values():
        if len(candidates)==1:
            yield candidates[0]


def _plate_check(item, objects, cylinders):
    import FreeCAD as App
    import Part
    x,z=item["station"]
    dx,dz=item["tangent"]
    center=App.Vector(x,0,z)
    normal=App.Vector(-dz,0,dx)
    diameter=item["diameter"]
    # Test the material locally around the real side-view registration, avoiding unrelated depths.
    reach=max(2*diameter,6.)
    support=[]
    for offset in item["offsets"]:
        point=center+App.Vector(0,offset,0)
        ray=Part.makeLine(point-reach*normal,point+reach*normal)
        support.append({obj.Label:round(length,4) for obj in objects if obj.Shape.BoundBox.intersect(ray.BoundBox)
                        and (length:=obj.Shape.common(ray).Length)>.05})
    common=set(support[0]).intersection(*support[1:])
    bores=[]
    for c in cylinders:
        pos=App.Vector(*c["center"])
        if (not c["outside"] and abs(c["diameter"]-diameter)<=.15 and abs(App.Vector(*c["axis"]).dot(normal))>.998
                and (pos-center).cross(normal).Length<=.3 and abs((pos-center).dot(normal))<=reach):
            bores.append(c["object"].Label)
    if common.intersection(bores):
        status,reason="matched","同一 STEP 实体在孔两侧的四个取样位置均有材料，并实测到与辅助视图相符的孔面。"
    elif not common and any(not hits for hits in support):
        status,reason="missing","辅助图封闭板轮廓内应有材料，投到已注册站位后有取样线穿空，未找到横跨孔两侧的板件。"
    elif common and not bores:
        status,reason="mismatch","在已注册的板身站位测到材料，但找不到与原图直径、轴向及位置相符的内孔面。"
    else:
        status,reason="unresolved","投影重叠或局部接触使材料归属不唯一，尚不能判定同一块板和孔。"
    return {"id":"aux-plate-"+item["handles"][0]+"-"+item["handles"][-1],
            "label":"辅助视图横向板件与孔回投","status":status,"handles":item["handles"],"reason":reason,
            "next_action":"沿原图投影连线对照侧视的接合位置和辅助图内环，核查板体与孔是否同时生成。",
            "expected":{"center_xz_mm":[round(v,3) for v in item["station"]],"bore_mm":round(diameter,3)},
            "measured":{"lateral_stations_mm":[round(v,3) for v in item["offsets"]],
                        "material_chords_by_part_mm":support,"matching_bores":bores,
                        "local_projection_half_depth_mm":round(reach,3)}}


def audit_registered_plates(dxf,side,sections,objects,cylinders,unit_info=None):
    required=("rear_spacing","dropout_thickness")
    if (not side.get("landmarks",{}).get("rear_axle") or not side.get("members")
            or side.get("drawing_unit_to_mm")!=1 or side.get("x_sign") not in (-1,1)
            or not all(sections.get("values",{}).get(k) for k in required)):
        return []
    dims,_,raw=_read_annotations(dxf,unit_info)
    return [_plate_check(item,objects,cylinders) for item in _source_plates(dims,raw,side,sections)]


def _projected_span(edges, station):
    offsets=[]
    for row in edges:
        pts=row['points']
        for (u,v),(end_u,end_v) in zip(pts,pts[1:]):
            if min(u,end_u)<=station<=max(u,end_u) and abs(end_u-u)>1e-8:
                offsets.append(v+(end_v-v)*(station-u)/(end_u-u))
    return (min(offsets),max(offsets)) if len(offsets)>=2 and max(offsets)-min(offsets)>.05 else None


def _interior_stations(path, stations):
    lengths=[math.dist(a,b) for a,b in zip(path,path[1:])]
    total=sum(lengths)
    for fraction,offset in stations:
        remaining=fraction*total
        for a,b,length in zip(path,path[1:],lengths):
            if 0<length and remaining<=length:
                yield tuple(x+(y-x)*remaining/length for x,y in zip(a,b)),offset
                break
            remaining-=length


def _route_projection(view, projectors, route, side, objects):
    from frame_projection_edges import project_plane_edges

    role=view['role']
    member_index, member=next((i,m) for i,m in enumerate(side['members'],1) if m['role']==role)
    name=member.get('name',role)
    prefix=f"{member_index:02d} {name}"
    label=f"{name} 独立平面回投"
    ox,oz=side['origin_drawing_xy']
    sign=side['x_sign']
    u=(view['l'][0]*sign,0.,view['l'][1])
    v=(0.,1.,0.)
    origin=((view['origin'][0]-ox)*sign,0.,view['origin'][1]-oz)
    plane={'origin_xyz_mm':origin,'u_xyz':u,'v_xyz':v,'normal_xyz':(-u[2],0.,u[0]),
           'projector_handles':projectors,'source_plate_thickness_mm':view['local_thickness_mm']}
    result={'id':f"aux-plane-{view['handles'][0]}-{role}",'label':label,
            'handles':route['handles'] if route else view['handles'],
            'expected':{'plane':plane,'center_xz_mm':[(view['path'][0][0]-ox)*sign,view['path'][0][1]-oz]},
            'status':'unresolved','next_action':'核对独立图的投影线、左右轮廓及对应管端，再按同一平面回投。'}
    if not route:
        result['reason']='图中有独立的横向尺寸，但缺少与侧视相连的唯一投影依据或成对轴线，未验收此视图。'
        return result
    objects=[obj for obj in objects if obj.Label in (prefix+' L',prefix+' R')]
    if len(objects)<2:
        result.update(status='missing',reason='STEP 中未同时找到这个独立视图对应的两个已命名管件。')
        return result
    edges_by_part={}
    for obj in objects:
        edges,limits=project_plane_edges([obj],origin,u,v,.35)
        if not edges:
            result['reason']='该视图的实体消隐未完成。'+' '.join(limits)
            return result
        edges_by_part[obj.Label]=edges
    measurements=[]
    for point,offset in _interior_stations(view['path'],route['stations']):
        station=_uv(view,point)[0]
        spans={name:span for name,edges in edges_by_part.items() if (span:=_projected_span(edges,station))}
        centers=sorted(sum(span)/2 for span in spans.values())
        errors=[abs(a-b) for a,b in zip(centers,(-abs(offset),abs(offset)))] if len(centers)==2 else []
        measurements.append({'u_mm':round(station,4),'source_centers_v_mm':[-abs(offset),abs(offset)],
                             'step_spans_v_mm':{key:[round(a,4),round(b,4)] for key,(a,b) in spans.items()},
                             'max_center_offset_mm':round(max(errors),4) if errors else None,
                             'location_xz_mm':[round((point[0]-ox)*sign,4),round(point[1]-oz,4)]})
    # Compare transverse stations in the view itself, not silhouettes in the main elevation.
    valid=[r for r in measurements if r['max_center_offset_mm'] is not None]
    worst=max(valid,key=lambda row:row['max_center_offset_mm'],default=None)
    result['measured']={'plane':plane,'stations':measurements,'center_tolerance_mm':1.5,
                        'coverage':'所列站位的左右管体消隐外缘中点与原图轴位'}
    if worst:
        result['expected']['center_xz_mm']=worst['location_xz_mm']
    if worst and worst['max_center_offset_mm']>1.5:
        result.update(status='mismatch',reason=f"在原图定向平面上，左右管体外缘中点与图示轴位最大相差 {worst['max_center_offset_mm']:g} mm。")
    elif len(valid)<2 or len(valid)!=len(measurements):
        result['reason']='部分原图站位未在局部平面上同时检出左右实体轮廓，不能验收该视图。'
    else:
        result.update(status='matched',reason='独立平面中，已取样站位的左右管体投影位置符合原图。')
    return result


def audit_registered_routes(dxf, side, sections, objects, unit_info=None):
    if (not side.get('members') or not side.get('landmarks',{}).get('rear_axle')
            or side.get('x_sign') not in (-1,1) or side.get('drawing_unit_to_mm')!=1
            or not sections.get('values',{}).get('rear_spacing')):
        return []
    dims,_,raw=_read_annotations(dxf,unit_info)
    return [_route_projection(view,projectors,route,side,objects)
            for view,projectors,route in registered_auxiliary_routes(dims,raw,side,sections)]
