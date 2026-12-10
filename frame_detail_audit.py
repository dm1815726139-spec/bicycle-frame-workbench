"""Locate source drawing details in a separately reopened STEP. No model catalogue is used."""
import hashlib
import json
import math
from pathlib import Path
import re
import sys
import tempfile

import numpy as np


def _read(path):
    return json.loads(Path(path).read_bytes())


def _digest(path):
    with Path(path).open('rb') as file:
        return hashlib.file_digest(file,'sha256').hexdigest()


def _vector(v):
    return np.array([v.x,v.y,v.z],dtype=float)


def _unit(v):
    vec=np.asarray(v,dtype=float)
    return vec / np.linalg.norm(vec)


def _xz(point,y=0.):
    return np.array([point[0],y,point[1]],dtype=float)


def _round(v):
    return np.asarray(v).round(3).tolist()


def _points(a,b):
    return np.linspace(a,b,max(2,min(2049,1+math.ceil(np.linalg.norm(b-a)/.75))))


def _source_traces(shapes):
    for s in shapes:
        if 'sweep' in s:
            sweep=s['sweep']; span=abs(sweep)*max(np.linalg.norm(s['u']),np.linalg.norm(s['v']))
            t=np.linspace(s['start'],s['start']+sweep,max(9,min(2049,1+math.ceil(span/.75))))[:,None]
            yield s['center']+np.cos(t)*s['u']+np.sin(t)*s['v']
        elif 'a' in s and 'b' in s:
            yield _points(s['a'],s['b'])


def _step_edges(objects):
    """Use STEP trim edges and the side silhouettes of tessellated faces, including hidden edges.

    All coordinates are physical X/Z in mm. This is an edge discrepancy diagnostic;
    a coincident side projection does not prove part identity or the lateral coordinate.
    """
    from scipy.spatial import cKDTree
    samples=[]
    for o in objects:
        for edge in o.Shape.Edges:
            n=min(2049,max(2,math.ceil(edge.Length/.75)+1))
            samples.append(np.array([[p.x,p.z] for p in edge.discretize(Number=n)]))
        verts,tris=o.Shape.tessellate(.18)
        if not tris:
            continue
        xyz=np.array([_vector(p) for p in verts]); tris=np.array(tris)
        # Adjacent trimmed faces may not share vertex indices in the CAD tessellator.
        _,first,alias=np.unique(xyz.round(5),axis=0,return_index=True,return_inverse=True)
        xyz=xyz[first]; tris=alias[tris]; pts=xyz[tris]
        normal=np.cross(pts[:,1]-pts[:,0],pts[:,2]-pts[:,0]); side=normal[:,1]
        def edges_of(mask):
            f=tris[mask]
            e=np.sort(np.concatenate((f[:,[0,1]],f[:,[1,2]],f[:,[2,0]])),axis=1)
            return set(map(tuple,e))
        outlines=edges_of(side>1.e-8)&edges_of(side< -1.e-8)
        samples.extend(_points(xyz[i,[0,2]],xyz[j,[0,2]]) for i,j in outlines)
    if not samples:
        raise ValueError('STEP 中没有可用于侧视回投的几何边。')
    return cKDTree(np.concatenate(samples))


def _cylinders(objects):
    found=[]
    for obj in objects:
        for face in obj.Shape.Faces:
            surface=face.Surface
            if surface.TypeId!='Part::GeomCylinder':
                continue
            u0,u1,v0,v1=face.ParameterRange; u,v=(u0+u1)/2,(v0+v1)/2
            if u1-u0<.45 or v1-v0<.1:
                continue
            center=surface.Center+surface.Axis*v
            outward=(face.valueAt(u,v)-center).dot(face.normalAt(u,v))>0
            found.append(dict(object=obj,diameter=2*surface.Radius,length=v1-v0,
                              center=_vector(center),axis=_vector(surface.Axis),outside=outward,
                              arc=u1-u0))
    return found


def _axis_match(rows,pt,orientation,dia,*,outside,projection=False,component=None,finite=False):
    """Find a real finite cylindrical face near the source site, never select by component name."""
    matches=[]; pt=np.asarray(pt); orientation=_unit(orientation)
    for r in rows:
        if r['outside']!=outside or component is not None and r['object'] is not component:
            continue
        position=r['center']; axis=r['axis']; length=r['length']
        if projection:
            position=position[[0,2]]; axis=axis[[0,2]]; norm=np.linalg.norm(axis)
            if norm<.55:
                continue
            axis=axis/norm; length*=norm
        cosine=min(1.,abs(np.dot(orientation,axis)))
        if cosine<.94:
            continue
        delta=pt-position; station=delta@axis; radial=np.linalg.norm(delta-station*axis)
        axial=abs(station) if finite else max(0.,abs(station)-length/2)
        distance=math.hypot(radial,axial); d=abs(r['diameter']-dia)
        if distance>max(10.,.5*dia) or d>max(1.25,.2*dia):
            continue
        score=distance+3*d+12*(1-cosine)
        matches.append((score,r,distance,length,math.degrees(math.acos(cosine))))
    return min(matches,key=lambda item:item[0]) if matches else None


def _near_route(c,axis,side,od):
    best=None
    for member in side.get('members',[]):
        p=np.asarray(member['path']); segments=p[1:]-p[:-1]; lengths=np.linalg.norm(segments,axis=1)
        for a,d,length in zip(p[:-1],segments,lengths):
            if length<.01: continue
            d=d/length; along=(c-a)@d
            if not -.5*od<along<length+.5*od or abs(axis@d)<.93: continue
            transverse=np.linalg.norm(c-a-np.clip(along,0,length)*d)
            delta=abs(transverse-member.get('height_mm',0)/2)
            if delta<=max(2.5,.65*od) and (best is None or delta<best): best=delta
    return best is not None


def _check(uid,label,handles,status,**more):
    action=more.pop('action',None)
    check={'id':uid,'label':label,'status':status,'handles':list(dict.fromkeys(handles)),**more}
    if action: check['next_action']=action
    return check


def _sleeve_check(handle,shapes,symbol,side,cyls):
    c,axis,length,od,projected_inner=symbol; hs=[handle,*[s['handle'] for s in shapes]]
    expected=dict(center_xz_mm=_round(c),length_mm=round(length,3),od_mm=round(od,3),
                  side_inner_width_mm=round(projected_inner,3))
    if not _near_route(c,axis,side,od):
        return _check('symbol-'+handle,'未配准视图中的套管投影',hs,'unresolved',expected=expected,
                      action='核对其他视图是否为同一套管的重复投影。未计为缺件。')
    match=_axis_match(cyls,c,axis,od,outside=True,projection=True,finite=True)
    if not match:
        return _check('symbol-'+handle,'管路附近的套管投影',hs,'missing',expected=expected,
                      action='STEP 在此站位未检出相应外圆柱。核对端视内外径、承载管及横向位置。')
    _,r,dist,projected_len,angle=match
    measured={'component':r['object'].Label,'center_xz_mm':_round(r['center'][[0,2]]),
              'reprojection_offset_mm':round(dist,3),'projected_length_mm':round(projected_len,3),
              'od_mm':round(r['diameter'],3),'angle_error_deg':round(angle,2)}
    ok=dist<=1.5 and abs(projected_len-length)<=1. and abs(r['diameter']-od)<=.4 and angle<=4
    return _check('symbol-'+handle,'侧视套管位置与外形回投',hs,'matched' if ok else 'mismatch',
                  expected=expected,measured=measured,
                  action='比较侧视与端视约束；站位或偏置有冲突时列明采用哪一视图。')


def _landmark_placements(dxf,side):
    from frame_agent_evidence import drawing_snapshot
    refs=side.get('evidence',{}).get('landmark_refs',{})
    wanted={r['handle'].upper() for r in refs.values() if isinstance(r,dict) and r.get('handle')}
    if not wanted:
        return {}
    rows_by_handle={}
    for row in drawing_snapshot(dxf)[1]:
        if row['handle'].upper() in wanted:
            rows_by_handle.setdefault(row['handle'].upper(),[]).append(row)
    placements={}
    for name,ref in refs.items():
        if not isinstance(ref,dict) or not ref.get('handle'): continue
        rows=rows_by_handle.get(ref['handle'].upper(),[])
        if 'occurrence' in ref:
            rows=[r for r in rows if r['occurrence']==ref['occurrence']]
        if len(rows)==1:
            placements[name]=tuple((p['handle'],p['row'],p['column']) for p in rows[0]['insert_path'])
    return placements


def _clipped_registration(shapes, pts, side, placements, low, high, view_low, view_high):
    # Only consider a sliver at the selected side-view boundary. Keep the fixed
    # frame footprint in _raw_checks independent of this allowance.
    outside=np.maximum(view_low-low,0)+np.maximum(high-view_high,0)
    if np.any(outside>np.minimum(5.,.10*(high-low))):
        return None
    shown=pts[np.all((pts>=view_low)&(pts<=view_high),axis=1)]
    if not len(shown):
        return None
    clip={'outside_span_xz_mm':_round(outside),'registration':'proximity_only'}
    refs=side.get('evidence',{}).get('landmark_refs',{})
    for name,xy in side['landmarks'].items():
        point=np.asarray(xy)
        if not np.all((point>=view_low)&(point<=view_high)):
            continue
        ref=refs.get(name,{})
        for shape in shapes:
            if (not isinstance(ref,dict) or ref.get('handle','').upper()!=shape['handle'].upper()
                    or placements.get(name)!=shape.get('placement')):
                continue
            which=ref.get('point'); key={'start':'a','end':'b','center':'center'}.get(which)
            snap=shape.get(key)
            if which=='mid' and 'sweep' not in shape:
                snap=(shape['a']+shape['b'])/2
            if snap is not None and np.linalg.norm(snap-point)<=0.05:
                return dict(clip,registration='source_landmark',landmark=name,
                            handle=shape['handle'],point=which,landmark_xz_mm=_round(point))
        if np.all((point>=low)&(point<=high)):
            clip['near_landmark']=name
    if 'near_landmark' in clip:
        return clip
    for member in side.get('members',[]):
        path=np.asarray(member.get('path',[]))
        reach=member.get('height_mm',0)/2+1.5
        for a,b in zip(path,path[1:]):
            if np.any(np.maximum(a,b)+reach<low) or np.any(np.minimum(a,b)-reach>high):
                continue
            delta=b-a; square=delta@delta
            if square>0:
                t=np.clip((shown-a)@delta/square,0,1)
                if np.any(np.linalg.norm(shown-a-t[:,None]*delta,axis=1)<=reach):
                    return dict(clip,near_member=member.get('name') or member.get('role',''))
    return None


def _raw_checks(dxf,side,objects,cyls,view_bounds=None):
    from frame_infer_fittings import _drawing,_sleeve_rectangle
    from frame_drawing_evidence import _geometry_layout,_header_encoding
    with Path(dxf).open('rb') as source:
        top,blocks,header=_geometry_layout(source)
    groups,_,_=_drawing(top,blocks,_header_encoding(header),side)
    footprint=np.asarray(list(side['landmarks'].values())); low=footprint.min(axis=0)-45.; high=footprint.max(axis=0)+45.
    if view_bounds is not None:
        native=np.asarray(view_bounds).reshape(2,2)
        local=(native-np.asarray(side['origin_drawing_xy']))*np.array([side['x_sign'],1])*side.get('drawing_unit_to_mm',1.)
        view_low,view_high=local.min(axis=0),local.max(axis=0)
    tree=None; placements=None; checks=[]
    for handle,shapes in groups:
        if not 4<=len(shapes)<=160: continue
        raw=list(_source_traces(shapes))
        if not raw: continue
        pts=np.concatenate(raw)
        source_low,source_high=pts.min(axis=0),pts.max(axis=0)
        if np.any(source_low<low) or np.any(source_high>high): continue
        clip=None
        if view_bounds is not None and (np.any(source_low<view_low) or np.any(source_high>view_high)):
            if placements is None: placements=_landmark_placements(dxf,side)
            clip=_clipped_registration(shapes,pts,side,placements,source_low,source_high,view_low,view_high)
            if clip is None: continue
        sym=_sleeve_rectangle(shapes)
        if clip and clip['registration']=='proximity_only':
            uid=('symbol-' if sym else 'outline-')+handle
            checks.append(_check(uid,'侧视窗口边界处的图块',[handle,*[s['handle'] for s in shapes]],
                                 'unresolved',scope='view_clipped',view_clip=clip,
                                 action='侧视窗口裁掉了图块的一部分。请核对共同基准及放置实例以确认是否同一投影。'))
            continue
        if sym:
            check=_sleeve_check(handle,shapes,sym,side,cyls)
            if clip: check['view_clip']=clip
            checks.append(check)
            continue
        if tree is None: tree=_step_edges(objects)
        distances=tree.query(pts)[0]; coverage=float(np.mean(distances<=1.5))
        checks.append(_check('outline-'+handle,'侧视范围内图块的轮廓回投',
                     [handle,*[s['handle'] for s in shapes]],'unresolved',
                     scope='projection_only',center_xz_mm=_round((source_high+source_low)/2),
                     matched_edge_fraction=round(coverage,3),distance_p90_mm=round(float(np.percentile(distances,90)),3),
                     **({'view_clip':clip} if clip else {}),
                     tolerance_mm=1.5,action=('轮廓存在明显未覆盖区域，核对是否为当前装配投影或周边参照物。'
                           if coverage<.8 else '投影轮廓相近；仅凭一张侧视无法确认零件身份、内孔和横向位置。')))
    return checks


def _cyl_result(match):
    if not match: return None
    _,r,dist,length,angle=match
    return dict(component=r['object'].Label,diameter_mm=round(r['diameter'],3),
                axis_offset_mm=round(dist,3),length_mm=round(length,3),angle_error_deg=round(angle,2))


def _hole(cyls,pt,axis,diameter,depth,component):
    match=_axis_match(cyls,pt,axis,diameter,outside=False,component=component)
    if not match: return False,None
    _,r,offset,length,angle=match
    import FreeCAD as App
    axis=_unit(axis)
    # A cylinder on a blind recess can have the correct radius. Probe the channel over
    # the requested material thickness as well, separating that from diameter alone.
    samples=np.asarray(pt)+np.linspace(-depth/2+.04,depth/2-.04,11)[:,None]*axis
    clear=not any(component.Shape.isInside(App.Vector(*s),.005,True) for s in samples)
    measured=_cyl_result(match); measured['channel_clear_at_probes']=clear
    ok=(clear and offset<=.8 and angle<=4 and abs(r['diameter']-diameter)<=.4
        and length>=depth-.6 and r['arc']>=math.pi*.95)
    return ok,measured


def _circumcenter(a,m,b):
    system=2*np.array([m-a,b-a]); rhs=np.array([m@m-a@a,b@b-a@a])
    return np.linalg.solve(system,rhs) if abs(np.linalg.det(system))>1.e-7 else None


def _press_checks(plate,obj,cyls,normal,gauge):
    import FreeCAD as App, Part
    measured=[]
    for rib in plate.get('press_ribs',[]):
        p,q=np.asarray(rib['ends_xyz']); mid=(p+q)/2; signed=normal*rib['side']
        margin=gauge+abs(rib['rise_mm'])+10.
        line=Part.makeLine(App.Vector(*(mid-signed*margin)),App.Vector(*(mid+signed*margin)))
        contacts=obj.Shape.section(line).Vertexes
        actual=max(((_vector(v.Point)-mid)@signed-gauge/2 for v in contacts),default=None)
        radius=rib['radius_mm']; center=mid+signed*(gauge/2+rib['rise_mm']-radius)
        match=_axis_match(cyls,center,q-p,2*radius,outside=True,component=obj)
        ok=actual is not None and abs(actual-rib['rise_mm'])<=.25 and bool(match and
                            match[2]<=.35 and abs(match[1]['diameter']/2-radius)<=.2)
        measured.append(dict(kind='press_rib',expected_rise_mm=rib['rise_mm'],
                        measured_rise_mm=None if actual is None else round(actual,3),radius_mm=radius,
                        measured_crown_radius_mm=round(match[1]['diameter']/2,3) if match else None,matched=ok,
                        handles=rib.get('handles',[])))
    for bend in plate.get('edge_bends',[]):
        radii={}; ok=True
        for name in ('inner','outer'):
            a,m,b=np.asarray(bend[name])[:3]; center=_circumcenter(a,m,b); radius=bend[name+'_radius_mm']
            hits=[] if center is None else [f for f in cyls if f['object'] is obj and abs(f['axis'][1])>.997
                       and np.linalg.norm(f['center'][[0,2]]-center)<=.35 and abs(f['diameter']/2-radius)<=.2]
            radii[name+'_source_mm']=radius
            radii[name+'_measured_mm']=round(min(hits,key=lambda f:abs(f['diameter']/2-radius))['diameter']/2,3) if hits else None
            ok=ok and bool(hits)
        measured.append(dict(kind='edge_bend',matched=ok,handles=bend.get('handles',[]),**radii))
    return measured


def _joint_contacts(obj,objects,side,role):
    """Locate supports via their model member role, then measure B-rep clearances by side."""
    labels={o.Label:o for o in objects}; contacts=[]
    for hand in ('L','R'):
        names=[f"{i:02d} {m['name']} {hand}" for i,m in enumerate(side.get('members',[]),1) if m.get('role')==role]
        nearby=[(float(obj.Shape.distToShape(labels[name].Shape)[0]),name) for name in names if name in labels]
        if not nearby:
            contacts.append({'hand':hand,'component':None,'gap_mm':None});continue
        gap,name=min(nearby); contacts.append({'hand':hand,'component':name,'gap_mm':round(gap,4)})
    return contacts


def _stay_plate_checks(dxf,plan,objects,plate_audit):
    """Measure each same-side terminal pair even when the whole assembly is connected elsewhere."""
    from frame_agent_plan import _Sources,_assemble_path,_handles
    from frame_detail_profiles import _selected_profile
    from frame_infer_sections import _inside,_dist_segment
    from frame_infer_sections import _projection_views,_read_annotations,_transverse
    import FreeCAD as App, Part
    side=plan["side"];members=side.get("members",[])
    saved=plan.get("model_decision",{}).get("proposal",{}).get("members",[])
    chosen={m["name"]:m for m in saved}
    plate,_=_selected_profile(dxf,side)
    labels={o.Label:o.Shape for o in objects}
    pair=plate_audit.get("transverse_source_mm") or {}
    unit_info=plan.get("model_decision",{}).get("resolved_evidence",{}).get("unit_evidence")
    try:
        dims,_,raw=_read_annotations(dxf,unit_info)
    except ValueError:
        dims,raw=[],[]
    views=_projection_views(dims,raw)
    scale=side.get("drawing_unit_to_mm",1.)
    origin=np.array(side["origin_drawing_xy"])
    signs=np.array([side.get("x_sign",1),side.get("z_sign",1)])
    axle=origin+np.array(side["landmarks"]["rear_axle"])*signs/scale
    checks=[]
    for i,m in enumerate(members,1):
        role=m.get("role")
        if role not in ("chainstay","seatstay"): continue
        spec=chosen.get(m["name"]); tip=None; front=None; handles=[]
        if spec:
            handles=list(_handles(spec.get("segments",[])))
            try:
                refs=_Sources(dxf,{"members":[spec]},{"status":"resolved","unit":"mm","mm_per_unit":scale,"source":"audit"})
                path,*_=_assemble_path(refs,spec,lambda p:p)
                tip,front=sorted((path[0],path[-1]),key=lambda p:math.dist(p,axle))
            except (ValueError,KeyError):
                pass
        on_material=False
        if plate and tip is not None:
            outline=plate["outer_xy"]
            boundary=min(_dist_segment(tip,a,b) for a,b in zip(outline,outline[1:]+outline[:1]))
            on_material=(_inside(tip,outline) or boundary<=.15) and not any(_inside(tip,h) for h in plate["holes_xy"])
        traces=[]
        if pair and tip is not None and math.dist(tip,front)>.1:
            direction=_unit(front-tip)
            for view in views:
                if (_unit(view["l"])@direction>.96 and abs(view["gap"]-pair["gap"])<.15
                        and abs(view["thickness"]-pair["thickness"])<.15):
                    trace=_transverse(view,raw,tip,front)
                    if trace and trace["stations"][0][0]==0.: traces.append(trace)
        trace=traces[0] if len(traces)==1 else {}
        stations=trace.get("stations") or []
        # The independent transverse pair must reach the rear station, overlapping
        # the physical plate band with the tube's measured width. Interior-only
        # curves and model-interpolated endpoints do not establish this joint.
        section_width=m.get("width_mm") or 0.
        registered=bool(pair and stations and trace.get("mapping")=="rear_to_front_fraction"
                        and abs(stations[0][0])<1.e-6 and section_width>0
                        and set(trace.get("handles",[]))-set(pair.get("handles",[]))
                        and pair["gap"]/2-section_width/2<=abs(stations[0][1])<=pair["gap"]/2+pair["thickness"]+section_width/2)
        proofs=list(dict.fromkeys([*handles,*((plate or {}).get("outer_handles",[])),*pair.get("handles",[]),*trace.get("handles",[])]))
        for hand in ("L","R"):
            tube_name=f"{i:02d} {m['name']} {hand}"; plate_name="Dropout "+hand
            uid=f"stay-dropout-{i}-{hand}"
            title=f"{hand}侧{('后上叉' if role=='seatstay' else '后下叉')} {m['name']} 至同侧叉片"
            evidence=dict(terminal_xy=None if tip is None else _round(tip),terminal_on_plate_material=on_material,
                          transverse_stay_end_registered=registered,paired_plates_measured=plate_audit.get("status")=="matched" and bool(pair))
            if tube_name not in labels or plate_name not in labels:
                checks.append(_check(uid,title,proofs,"unresolved",source=evidence,reason="无法在当前 STEP 唯一选择管件与同侧叉片。"))
                continue
            gap,nearest,_=labels[tube_name].distToShape(labels[plate_name])
            measured={"component":tube_name,"plate":plate_name,"gap_mm":round(gap,4)}
            if nearest:
                pair0=nearest[0]
                if tip is not None:
                    target=(tip-origin)*signs*scale
                    pair0=min(nearest,key=lambda pts:math.dist((pts[0].x,pts[0].z),target))
                measured["closest_tube_xyz_mm"]=_round(_vector(pair0[0]))
                measured["closest_plate_xyz_mm"]=_round(_vector(pair0[1]))
            local_gap=None
            if tip is not None and section_width>0:
                target=(tip-origin)*signs*scale
                radius=max(section_width,m.get("height_mm") or 0)/2+.15
                box=labels[plate_name].BoundBox
                zone=Part.makeBox(2*radius,box.YLength+4*radius,2*radius,
                                  App.Vector(target[0]-radius,box.YMin-2*radius,target[1]-radius))
                tube=labels[tube_name].common(zone); plate_zone=labels[plate_name].common(zone)
                if tube.Solids and plate_zone.Solids:
                    local_gap,pairs,_=tube.distToShape(plate_zone)
                    if pairs:
                        measured["terminal_tube_xyz_mm"]=_round(_vector(pairs[0][0]))
                        measured["terminal_plate_xyz_mm"]=_round(_vector(pairs[0][1]))
                measured["terminal_gap_mm"]=None if local_gap is None else round(local_gap,4)
            required=bool(on_material and registered and evidence["paired_plates_measured"])
            status=("matched" if local_gap is not None and local_gap<=.1 else "mismatch") if required else "unresolved"
            reason=f"STEP 实测 {tube_name} 至 {plate_name} 最短距离 {gap:.4f} mm。"
            if "terminal_gap_mm" in measured:
                reason+=(f"源图管端窗口内距离 {local_gap:.4f} mm。" if local_gap is not None
                         else "源图管端窗口内未同时找到两件材料。")
            reason+=("原图管端与叉片材料相交，横向管端和成对叉片均有定位依据。"
                     if required else "原图对这两件是否直接相接的依据不完整；此处记录实距。")
            checks.append(_check(uid,title,proofs,status,source=evidence,measured=measured,reason=reason))
    return checks


def _rider_reference(side,objects,cyls):
    """Locate the actual wheel midplane and rider-right direction without using L/R labels."""
    lm=side.get('landmarks',{}); dims=side.get('dimensions',{})
    if not all(k in lm for k in ('rear_axle','head_bottom','head_top')) or not dims.get('head_od'):
        return None
    axle=np.asarray(lm['rear_axle']); bottom=np.asarray(lm['head_bottom']); top=np.asarray(lm['head_top'])
    if np.linalg.norm(top-bottom)<.01: return None
    head=_axis_match(cyls,(top+bottom)/2,top-bottom,dims['head_od'],outside=True,projection=True,finite=True)
    if not head or head[2]>1.5 or abs(head[3]-np.linalg.norm(top-bottom))>1.5:
        return None
    # The dropout pair brackets the 2D axle station with two thin, parallel plates.
    # Use actual planar faces at the lateral extremes, independent of object names or placement labels.
    plates=[]
    for obj in objects:
        box=obj.Shape.BoundBox
        if not (box.XMin-1<=axle[0]<=box.XMax+1 and box.ZMin-1<=axle[1]<=box.ZMax+1 and
                .2<box.YLength<.4*min(box.XLength,box.ZLength)):
            continue
        planes=[f.CenterOfMass.y for f in obj.Shape.Faces if f.Surface.TypeId=='Part::GeomPlane' and
                abs(f.Surface.Axis.y)>.9999 and f.Area>.05*box.XLength*box.ZLength]
        if planes and min(abs(y-box.YMin) for y in planes)<.12 and min(abs(y-box.YMax) for y in planes)<.12:
            plates.append((box.YMin,box.YMax,obj))
    if len(plates)!=2: return None
    neg,pos=sorted(plates,key=lambda p:p[0]); gap=pos[0]-neg[1]
    if gap<=max(neg[1]-neg[0],pos[1]-pos[0]): return None
    rear=(_vector(neg[2].Shape.BoundBox.Center)+_vector(pos[2].Shape.BoundBox.Center))/2
    mid=(neg[1]+pos[0])/2; head_center=head[1]['center']
    front_sign=np.sign(head_center[0]-rear[0]); up_sign=np.sign(top[1]-bottom[1])
    if not front_sign or not up_sign or front_sign*(head_center[0]-axle[0])<=0: return None
    # Local canonical X/Z are the assembly's longitudinal/vertical axes. Rider right
    # is forward cross up. Changing front direction must change the expected world Y sign.
    right=np.cross([front_sign,0.,0.],[0.,0.,up_sign])[1]
    return dict(wheel_midplane_y_mm=round(mid,5),wheel_inner_faces_y_mm=_round([neg[1],pos[0]]),
                head_center_xyz_mm=_round(head_center),forward_x=int(front_sign),up_z=int(up_sign),rider_right_y=int(right))


def _handed_guide(uid,item,objects,cyls,side,annotation,reference):
    """Separate explicit drawing-handedness evidence from the end view's unsigned offset."""
    rows=[(h,annotation[h]) for h in item.get('handles',[]) if h in annotation]
    demands=set(); hs=[]
    for handle,raw in rows:
        words=re.sub(r'[\s\\]+','',raw)
        for match in re.finditer(r'(左|右)(?:侧|側)?(上叉|下叉|后上叉|後上叉|后下叉|後下叉|后叉|後叉)',words):
            hand='R' if match[1]=='右' else 'L'
            role='seatstay' if '上' in match[2] else 'chainstay' if '下' in match[2] else item.get('member_role')
            if role in ('seatstay','chainstay'):
                demands.add((hand,role)); hs.append(handle)
    # A directly matched end-section tag also conveys the observer's hand.
    for handle,raw in rows:
        if handle not in item.get('registration_constraints',{}).get('end_handles',[]):continue
        tag=re.fullmatch(r'([CS])/S/([LR])',raw.strip().upper())
        if tag:
            demands.add((tag[2],'chainstay' if tag[1]=='C' else 'seatstay')); hs.append(handle)
    name=uid+'-mount-side'; label='走线座安装侧与指定宿主接触'
    if len(demands)!=1:
        return _check(name,label,hs,'unresolved',reason='没有唯一指定左/右宿主的已配准原图文字；截面偏置的绝对值不能确定安装侧。')
    hand,role=demands.pop()
    if not reference:
        return _check(name,label,hs,'unresolved',reason='侧别文字明确，STEP 中缺少可独立确定轮心面及车头方向的测量基准。')
    right=reference['rider_right_y']; mid=reference['wheel_midplane_y_mm']; role_names=set()
    for i,m in enumerate(side.get('members',[]),1):
        if m.get('role')==role: role_names.add(f"{i:02d} {m['name']}")
    # Labels select an unordered pair belonging to the submitted member. The suffix never assigns its hand.
    hosts=[o for o in objects if o.Label.rpartition(' ')[0] in role_names]
    if len(hosts)!=2 or (hosts[0].Shape.CenterOfMass.y-mid)*(hosts[1].Shape.CenterOfMass.y-mid)>=0:
        return _check(name,label,hs,'unresolved',reason='未测出属于目标叉管、且质心分别位于轮心面两侧的唯一一对宿主。',basis=reference)
    matches=[]
    for obj in objects:
        candidate=_axis_match(cyls,item['side_center_xz'],item['axis_xz'],item['od_mm'],
                              outside=True,projection=True,component=obj,finite=True)
        if candidate and abs(candidate[1]['diameter']-item['od_mm'])<=.4 and abs(candidate[3]-item.get('stepped_profile',{}).get('wide_depth_mm',item['length_mm']))<=1.:
            matches.append(candidate[1])
    if len(matches)!=1:
        return _check(name,label,hs,'unresolved' if matches else 'missing',basis=reference,
                      reason='该站位的导座圆柱不唯一，无法判定安装侧。' if matches else '该站位未识别出可检查安装侧的导座。')
    fitting=matches[0]; measured_y=float(fitting['center'][1]); center_hand='R' if (measured_y-mid)*right>0 else 'L'
    measures={}
    for host in hosts:
        host_y=host.Shape.CenterOfMass.y; physical='R' if (host_y-mid)*right>0 else 'L'
        gap,pts,_=host.Shape.distToShape(fitting['object'].Shape)
        measures[physical]={'component':host.Label,'center_of_mass_y_mm':round(host_y,4),'gap_mm':round(gap,4),
                            'closest_surface_y_mm':round(pts[0][0].y,4) if pts else None}
    expected=measures[hand]; opposite=measures['R' if hand=='L' else 'L']
    touching_side=expected['closest_surface_y_mm']; contact_signed=(touching_side-mid)*right if touching_side is not None else None
    if abs(measured_y-mid)<=.1 or contact_signed is None:
        status='unresolved'
    else:
        status='matched' if (center_hand==hand and expected['gap_mm']<=.1 and opposite['gap_mm']>.1
                             and contact_signed*(1 if hand=='R' else -1)>0) else 'mismatch'
    side_name={'R':'骑手右侧','L':'骑手左侧'}
    reason=(f"原图指定{side_name[hand]}，实测导座轴心 Y={measured_y:.3f} mm，轮心面 Y={mid:.3f} mm；"
            f"到指定侧叉管 {expected['gap_mm']:g} mm，到另一侧 {opposite['gap_mm']:g} mm。")
    return _check(name,label,hs,status,reason=reason,basis=reference,required_rider_side=hand,
                  measured_center_hand=center_hand,signed_center_y_from_wheel_mm=round(measured_y-mid,4),
                  contacts_by_rider_side=measures,action='依原图焊接侧复核有符号的横向位置和宿主接触。')


def _stepped_guide(uid,item,objects,cyls,side):
    """Locate the independently reopened object by its finite outer cylinder,
    then test the counterbore, curved tip and directional open slot."""
    from frame_fittings_cad import fitting_specs, _guide_basis
    from frame_stepped_guides_cad import stepped_measurements
    from FreeCAD import Vector
    hs=item['handles']; label='开槽阶梯走线件的孔肩、圆弧和槽口'
    _,_,host_name=next(fitting_specs({'side':side,'fittings':[item]}))
    hosts=[o for o in objects if o.Label==host_name]
    if len(hosts)!=1:
        return _check(uid,label,hs,'unresolved',reason='本安装站缺少可识别的宿主截面。')
    host=hosts[0]
    try:
        foot,axis,normal,lateral=_guide_basis(item,host.Shape)
    except ValueError as exc:
        return _check(uid,label,hs,'unresolved',reason=str(exc))
    dy,dz=item['section_center_offsets_mm']
    ideal=foot+lateral*dy+normal*dz
    source=item['stepped_profile']
    barrel=ideal+axis*(source['axial_sign']*(source['wide_depth_mm']-item['length_mm'])/2)
    matches=[]
    for obj in objects:
        if obj is host:continue
        match=_axis_match(cyls,_vector(barrel),_vector(axis),item['od_mm'],outside=True,component=obj,finite=True)
        if match and match[2]<max(2.,item['od_mm']/4) and match[4]<2. and abs(match[1]['diameter']-item['od_mm'])<.2:
            matches.append(match)
    if len(matches)!=1:
        return _check(uid,label,hs,'unresolved' if matches else 'missing',
                      reason=f'按端视截面和有向站位检出 {len(matches)} 个候选外圆实体。')
    match=matches[0]; obj=match[1]['object']; shape=obj.Shape
    dimensions=stepped_measurements(shape,axis,lateral,normal,item)
    gap=shape.distToShape(host.Shape)[0]
    center=Vector(*match[1]['center'])-axis*(source['axial_sign']*(source['wide_depth_mm']-item['length_mm'])/2)
    x,z=item['side_center_xz']
    return _check(uid,label,hs,'matched' if gap<=.1 and all(r['passed'] for r in dimensions) else 'mismatch',
                  measured=dict(component=obj.Label,support=host.Label,support_gap_mm=round(gap,4),
                                source_end_adjustment_mm=round((center-ideal).Length,4),
                                side_projection_offset_mm=round(math.hypot(center.x-x,center.z-z),4),
                                checks=dimensions),
                  reason='由 STEP 实体读取两段孔径和起止位置、弧面半径与两槽面距离，并以实体内外测试校验开口方向。')


def _option(uid,item,objects,cyls,side):
    kind=item.get('kind') or item.get('type'); hs=item.get('handles',[])
    if kind=='eye_mount_plate':
        from frame_eye_mounts_cad import audit_mount
        status,values=audit_mount(item,objects,side)
        return _check(uid,'双眼件安装耳板的孔位和减重窗',hs,status,measured=values)
    if kind=='dual_cable_guide':
        from frame_paired_guides_cad import audit_paired_guide
        status,values=audit_paired_guide(item,objects)
        return _check(uid,'双通道走线座的两个孔、台阶和站位',hs,status,measured=values)
    if kind=='cable_guide' and item.get('stepped_profile'):
        return _stepped_guide(uid,item,objects,cyls,side)
    if kind=='seat_mouth_slot':
        profile=np.asarray(item['slot_profile_uz']); a,m,b=profile[-3:]
        # The slot relief circle is determined by its three points on the raw side arc.
        arc_center=_circumcenter(a,m,b)
        if arc_center is None:
            return _check(uid,'座管管口槽底圆弧',hs,'unresolved',action='槽底三点几乎共线，圆心无法稳定定位。')
        u,v=arc_center; axis=_unit(item['axis_xz']); radial=np.array([axis[1],-axis[0]])
        center=np.asarray(item['center_xz'])+radial*u+axis*v; radius=item['relief_radius_mm']
        match=_axis_match(cyls,_xz(center),[0.,1.,0.],2*radius,outside=False)
        if not match:
            return _check(uid,'座管管口槽底圆弧',hs,'missing',center_xz_mm=_round(center),
                          action='在图示槽底位置未测到横向圆柱槽面，请核对是否实际切削了座管。')
        _,r,dist,_,angle=match
        depth=float((np.asarray(item['center_xz'])-r['center'][[0,2]])@axis+r['diameter']/2)
        ok=dist<=.6 and abs(depth-item['slot_depth_mm'])<=.6 and angle<=2 and abs(r['diameter']/2-radius)<=.25
        measured=_cyl_result(match); measured['depth_to_round_bottom_mm']=round(depth,3)
        return _check(uid,'座管管口槽底圆弧',hs,'matched' if ok else 'mismatch',measured=measured,
                      expected_depth_mm=item['slot_depth_mm'],action='横向铣宽仍依赖独立端视依据。')
    if kind=='profile_joint_plate':
        import FreeCAD as App, Part
        outline=np.asarray(item.get('outline_xyz',[]),dtype=float); thickness=item.get('thickness_mm'); n=item.get('normal_xz')
        if n is None or not thickness or outline.ndim!=2 or outline.shape[1]!=3 or len(outline)<3:
            return _check(uid,'桥片多视图轮廓',hs,'unresolved',action='缺少已配准的板中面轮廓、法向或板厚。')
        normal=_unit(_xz(n)); at=float(np.median(outline@normal)); candidates=[]
        for obj in objects:
            planes=[]; bbox=obj.Shape.BoundBox
            for f in obj.Shape.Faces:
                surface=f.Surface
                if surface.TypeId=='Part::GeomPlane' and abs(_vector(surface.Axis)@normal)>.997:
                    planes.append(float(_vector(f.CenterOfMass)@normal))
            if not planes: continue
            lo=min(planes,key=lambda z: abs(z-(at-thickness/2))); hi=min(planes,key=lambda z:abs(z-(at+thickness/2)))
            if hi-lo<.2 or max(abs(lo-at+thickness/2),abs(hi-at-thickness/2))>2.: continue
            points=outline[::max(1,math.ceil(len(outline)/40))]
            if not any(bbox.isInside(App.Vector(*q)) for q in points) and not bbox.isInside(App.Vector(*outline.mean(axis=0))): continue
            # Measure to the side faces of the actual plate, not the interior of a broad planar cap.
            sides=[f for f in obj.Shape.Faces if not (f.Surface.TypeId=='Part::GeomPlane' and
                                                    abs(_vector(f.Surface.Axis)@normal)>.997)]
            if not sides: continue
            walls=Part.makeCompound(sides)
            margin=max(thickness*2,*(b.get('straight_mm',0)+b.get('outer_radius_mm',0)+2 for b in item.get('edge_bends',[])),1.)
            # The auxiliary contour is a projection of a formed sheet. A folded lip
            # leaves the flat midsurface; cast along its normal to measure its projected rim.
            ds=[walls.distToShape(Part.makeLine(App.Vector(*(q-normal*margin)),App.Vector(*(q+normal*margin))))[0] for q in points]
            p90=float(np.percentile(ds,90)); outliers=[{'source_xyz_mm':_round(points[i]),'gap_mm':round(ds[i],3)}
                           for i in np.argsort(ds)[-3:][::-1] if ds[i]>1.2]
            candidates.append((p90,obj,hi-lo,outliers))
        if not candidates:
            return _check(uid,'桥片轮廓、厚度与孔位',hs,'missing',action='在源图给出的轮廓范围内未找到一对间距与位置相符的 STEP 板面。')
        p90,obj,gauge,outliers=min(candidates,key=lambda e:e[0]); ok=(p90<=1.2 and abs(gauge-thickness)<=.4)
        result=dict(component=obj.Label,thickness_mm=round(gauge,3),edge_distance_p90_mm=round(p90,3),
                    rim_gaps=outliers,finished_span_y_mm=round(obj.Shape.BoundBox.YLength,3),holes=[])
        for hole in item.get('holes',[]):
            test,found=_hole(cyls,hole['center_xyz'],normal,hole['diameter_mm'],thickness,obj)
            ok=ok and test; result['holes'].append({'source_diameter_mm':hole['diameter_mm'],'measured':found})
        result['formed_details']=_press_checks(item,obj,cyls,normal,gauge)
        ok=ok and all(row['matched'] for row in result['formed_details'])
        result['stay_contacts']=_joint_contacts(obj,objects,side,item.get('role'))
        ok=ok and all(row['gap_mm'] is not None and row['gap_mm']<=.1 for row in result['stay_contacts'])
        return _check(uid,'桥片轮廓、厚度与孔位',hs,'matched' if ok else 'mismatch',
                      measured=result,expected_thickness_mm=thickness,
                      action='逐项比对原轮廓、孔径与孔位。轮廓数值仅覆盖本组已注册采样点。')

    expected_y=None
    if kind=='cable_guide':
        center=item['side_center_xz']; axis=item['axis_xz']; diameter=item['od_mm']; projection=True
        # The separate end section and the projecting side symbol may independently disagree.
        # Compare the section registered to its host here; _sleeve_check compares the raw side symbol.
        offsets=item.get('section_center_offsets_mm'); foot=item.get('axis_foot_xz')
        if offsets is not None and foot is not None and item.get('member_role','main') in ('main','brace'):
            u=_unit(axis); center=np.asarray(foot)+np.array([-u[1],u[0]])*offsets[1]
            expected_y=abs(offsets[0])
    elif kind=='seat_clamp':
        center=item['center_xz']; axis=item['axis_xz']; diameter=2*item['outer_radius_mm']; projection=True
    elif kind=='round_cross_tube':
        center=_xz(item['center_xz']); axis=[0.,1.,0.]; diameter=item['width_mm']; projection=False
    else:
        return _check(uid,'原图细节候选',hs,'unresolved',action='目前没有此形态的独立实体测量器。')
    label={'cable_guide':'走线座本体和孔','seat_clamp':'座口夹环及后耳孔','round_cross_tube':'横桥和横钻孔'}[kind]
    match=_axis_match(cyls,center,axis,diameter,outside=True,projection=projection,finite=True)
    if not match:
        return _check(uid,label,hs,'missing',expected_od_mm=diameter,
                      action='在图上站位附近未找到方向与外径相符的 STEP 圆柱面。复查候选的视图、尺寸和安装关系。')
    _,r,dist,length,angle=match; measured=_cyl_result(match)
    ok=abs(r['diameter']-diameter)<=.4 and dist<=1.5 and angle<=4
    if kind in ('seat_clamp','cable_guide'):
        bore=item['bore_mm'] if kind=='seat_clamp' else item['id_mm']
        inner=_axis_match(cyls,r['center'],r['axis'],bore,outside=False,component=r['object'],finite=True)
        measured['bore']=_cyl_result(inner)
        ok=ok and abs(length-item['length_mm'])<=1. and bool(inner and inner[2]<=.5 and
                                      abs(inner[1]['diameter']-bore)<=.4 and abs(inner[3]-r['length'])<=1.)
        if expected_y is not None:
            measured['expected_abs_y_mm']=round(expected_y,3); measured['abs_y_mm']=round(abs(r['center'][1]),3)
            measured['section_lateral_sign_confirmed']=bool(item.get('lateral_sign_confirmed'))
            ok=ok and abs(abs(r['center'][1])-expected_y)<=1.
        if kind=='seat_clamp' and item.get('ear_hole_diameter_mm') and item.get('ear_hole_center_xz'):
            # The lugs may be separate STEP solids. Use their hole axis and registered X/Z;
            # do not demand a 3D Y station which was not given by the drawing.
            center=_xz(item['ear_hole_center_xz']); dia=item['ear_hole_diameter_mm']; hits=[]
            for face in cyls:
                if face['outside'] or abs(face['axis'][1])<.996 or abs(face['diameter']-dia)>.4: continue
                if np.linalg.norm((face['center']-center)[[0,2]])<=.8:
                    hits.append(face)
            measured['lug_bores']=[{'component':f['object'].Label,'mid_y_mm':round(f['center'][1],3),
                                   'diameter_mm':round(f['diameter'],3)} for f in hits[:8]]
            ok=ok and bool(hits)
    elif kind=='round_cross_tube' and item.get('hole_mm'):
        if item.get('hole_axis_xz'):
            passed,hole=_hole(cyls,center,_xz(item['hole_axis_xz']),item['hole_mm'],diameter,r['object'])
            measured['cross_hole']=hole; ok=ok and passed
        else:
            return _check(uid,label,hs,'unresolved',measured=measured,action='图中已识别孔径，需补充钻孔轴向证据。')
    if kind=='round_cross_tube':
        measured['stay_contacts']=_joint_contacts(r['object'],objects,side,item.get('role'))
        ok=ok and all(row['gap_mm'] is not None and row['gap_mm']<=.1 for row in measured['stay_contacts'])
    return _check(uid,label,hs,'matched' if ok else 'mismatch',measured=measured,expected_od_mm=diameter,
                  action='按对应图元核对源站位、轴向、孔与外径；记录无法统一的视图偏差。')


def _forming_checks(dxf,plan,objects,feature_items):
    decision=plan["model_decision"]
    records={(r["bridge"],r["candidate"]):r for r in decision.get("formed_plate_choices",[])}
    plates={uid:p for uid,(_,p) in feature_items.items() if p.get("type")=="profile_joint_plate"}
    if not records and not any(p.get("forming_candidates") for p in plates.values()):
        return []
    from frame_detail_joints import infer_joint_details
    from frame_forming_readback import measure_forming_station
    # Independently re-pair drawing sections against outlines. A saved construction
    # option alone is not evidence that the located crown exists on this drawing.
    fresh=infer_joint_details(dxf,plan["side"],{**plan["sections"],"bridges":[]})["bridges"]
    built={uid:i for i,uid in enumerate((u for u in decision.get("include_features",[])
               if u in feature_items and feature_items[u][0]=="bridge"),1)}
    shapes={o.Label:o.Shape for o in objects}
    checks=[]; found=set()
    for uid,plate in plates.items():
        matches=[p for p in fresh if p.get("type")==plate["type"] and p.get("role")==plate.get("role")
                 and math.dist(p["center_xz"],plate["center_xz"])<.02]
        if len(matches)!=1:
            continue
        source=matches[0]
        for entry in source.get("forming_candidates",[]):
            pair=(uid,entry["id"]); found.add(pair)
            info=records.get(pair,{})
            basis=info.get("station_basis")
            result={"id":f"forming-{uid}-{entry['id']}","label":"两视图配准的板面压筋",
                    "handles":entry["handles"],"drawing_station_mm":entry["drawing_station_mm"],
                    "side_station_mm":entry["side_station_mm"],"station_delta_mm":entry["station_delta_mm"],"station_basis":basis}
            shape=shapes.get(f"Stay bridge {built.get(uid)}")
            if basis in ("developed","section") and shape is not None:
                rows=measure_forming_station(shape,source,entry,basis,len(checks)+1)
                ok=bool(rows) and all(row["passed"] for row in rows)
                msg="沿所选站位实测凸高、沿长度分布与板厚内材料。" if ok else "实际板面未通过所选站位的凸高、长度或保留材料检查。"
                result.update(status="matched" if ok else "mismatch",reason=msg,measured={"checks":rows})
            elif basis in ("developed","section"):
                result.update(status="missing",reason="原图已选定压筋，但 STEP 中没有其宿主桥板。")
            else:
                result.update(status="unresolved",reason=info.get("reason") or
                    f"展开图和剖面站位相差 {entry['station_delta_mm']:.3f} mm，尚未选择该压筋的安装站位。")
            checks.append(result)
    for uid,candidate in records.keys()-found:
        checks.append(_check(f"forming-{uid}-{candidate}","桥板压筋",[],"unresolved",
                             reason="从当前原图重新配准后没有唯一找到已记录的两视图证据。"))
    return checks


def _execute(dxf,folder,source_sha,feature_items,project_outline=False,unit_resolution=None):
    from collections import Counter
    import FreeCAD as App, Import
    folder=Path(folder); drawing=_read(folder/'validation.json'); plan=drawing['drawing_plan']; decision=plan['model_decision']
    step=folder/'frame.step'; sha=_digest(step); key=decision['plan_sha256']
    if not source_sha or source_sha!=plan['source_sha256'] or source_sha!=decision['source_sha256']:
        raise ValueError('原图与该 STEP 构建时的图纸身份不一致。')
    if sha!=drawing.get('preview_step_sha256'):
        raise ValueError('STEP 内容已变化，无法与本次图纸和方案配对。')
    proposal=decision.get('proposal') or {}; revision=bool(proposal.get('revision'))
    view=proposal.get('view_bounds'); has_view=isinstance(view,list) and len(view)==4
    if str(plan.get('source','')).lower().endswith('.dxf') and _digest(dxf)!=source_sha:
        raise ValueError('核查的 DXF 与当前源图记录不一致。')
    projection=None
    doc=App.newDocument('SourceDrawingAudit')
    try:
        Import.insert(str(step.resolve()),doc.Name)
        objects=[obj for obj in doc.Objects if obj.TypeId=='Part::Feature' and obj.Shape.Solids]
        if not objects: raise ValueError('STEP 重新打开后没有实体。')
        cyls=_cylinders(objects); side=plan.get('side') or {}; checks=[]
        if plan.get('cad_programs'):
            from frame_cad_programs import audit_programs
            checks.extend(audit_programs(plan['cad_programs'],objects,dxf=dxf))
        independent=[(i,m) for i,m in enumerate(side.get('members',[]),1) if m.get('standalone')]
        if independent:
            from frame_profile_extrusions_cad import _profile_interference
            solids=[(obj.Label,solid) for obj in objects for solid in obj.Shape.Solids]
            for i,member in independent:
                label=f"{i:02d} {member['name']}"
                matches=[j for j,(name,_) in enumerate(solids) if name==label]
                check={'id':f'standalone-{i}','label':label,'handles':member.get('handles',[])}
                checks.append(_profile_interference(check,matches[0] if len(matches)==1 else None,solids))
        if decision.get("workflow") and proposal.get("members"):
            from frame_member_readback import audit_member_sections
            checks.extend(audit_member_sections(plan,objects))
        if proposal.get('profile_extrusions'):
            from frame_profile_extrusions_cad import audit_profile_proposals
            checks.extend(audit_profile_proposals(dxf,side,proposal['profile_extrusions'],objects))
        if proposal.get('turned_parts'):
            from frame_drawing_turns_cad import audit_turned_parts
            checks.extend(audit_turned_parts(dxf,side,proposal['turned_parts'],objects))
        if proposal.get('radial_drills'):
            from frame_drawing_drills_cad import audit_drills
            checks.extend(audit_drills(dxf,side,plan['sections'],proposal['radial_drills'],objects))
        if proposal.get('drawn_tube_sections'):
            from frame_drawn_tube_sections_cad import audit_drawn_sections
            checks.extend(audit_drawn_sections(dxf,side,proposal['drawn_tube_sections'],objects,plan['sections']))
        registered=(side.get('x_sign') in (-1,1) and side.get('z_sign',1)==1 and
                    len(side.get('origin_drawing_xy') or [])==2 and bool(side.get('landmarks')) and
                    side.get('drawing_unit_to_mm',1)>0)
        if registered and (not revision or has_view):
            checks.extend(_raw_checks(dxf,side,objects,cyls,view if has_view else None))
        else:
            checks.append(_check('side-registration','侧视回投基准',[],'unresolved',
                                 action='缺少可唯一定位当前版次的侧视边界或坐标变换，无法可靠匹配原图与 STEP。'))
        auxiliary_registered=registered and not revision and side.get('drawing_unit_to_mm',1)==1
        if auxiliary_registered:
            from frame_stay_end_audit import audit_stay_ends
            checks.extend(audit_stay_ends(plan,objects,dxf=dxf))
            if feature_items is None:
                feature_items={}
                for category,items in (("bridge",plan.get("sections",{}).get("bridges",[])),("fitting",plan.get("fittings",[]))):
                    ids=[key for key in decision.get("include_features",[]) if key.startswith(category+"-")]
                    for i,item in enumerate(items):
                        uid=item.get("source_feature_id") or (ids[i] if i<len(ids) else f"constructed-{category}-{i+1}")
                        feature_items[uid]=(category,item)
            from frame_agent_evidence import drawing_snapshot
            annotation={r['handle']:r['text_excerpt'] for r in drawing_snapshot(dxf)[1] if r.get('text_excerpt')}
            reference=_rider_reference(side,objects,cyls)
            checks.extend(_forming_checks(dxf,plan,objects,feature_items))
            for uid,(_,item) in feature_items.items():
                checks.append(_option(uid,item,objects,cyls,side))
                if item.get('kind')=='cable_guide':
                    checks.append(_handed_guide(uid,item,objects,cyls,side,annotation,reference))
        else:
            checks.append(_check('auxiliary-registration','辅助视图配准',[],'unresolved',
                                 action='当前单位或版次缺少独立辅助视图配准，未核对该视图中的孔、板和横向位置。'))
        evidence=side.get('evidence',{})
        placed_axle=(registered and revision and evidence.get('revision')==proposal['revision']
                     and evidence.get('revision_text') is not None
                     and evidence['revision_text']==proposal.get('revision_text'))
        if auxiliary_registered or placed_axle:
            from frame_detail_profiles import dropout_audit
            dropout=dropout_audit(dxf,side,objects)
            if dropout:
                dropout.setdefault('id','dropout-outline'); dropout.setdefault('label','后叉片端面与孔槽回投'); dropout.setdefault('handles',[])
                checks.append(dropout)
                if auxiliary_registered:
                    checks.extend(_stay_plate_checks(dxf,plan,objects,dropout))
        if project_outline:
            from frame_projection_compare import audit_side_projection
            from frame_projection_holes import audit_projection_holes
            from frame_projection_aux import audit_registered_plates, audit_registered_routes
            projection=audit_side_projection(dxf,plan,objects)
            landmarks_ok=registered and (not revision or has_view or placed_axle)
            measured=[]
            if landmarks_ok:
                measured.extend(audit_projection_holes(dxf,side,plan["sections"],objects))
                measured.extend(audit_registered_plates(dxf,side,plan["sections"],objects,cyls,unit_resolution))
                if not revision or has_view:
                    from frame_eye_links_cad import audit_projected_eye_links
                    measured.extend(audit_projected_eye_links(dxf,side,objects))
            if auxiliary_registered:
                measured.extend(audit_registered_routes(dxf,side,plan['sections'],objects,unit_resolution))
            for index,member in enumerate(side.get('members',[]),1):
                orientation=member.get('section_orientation_check',{})
                if orientation.get('status')=='review':
                    checks.append(_check(f'source-section-{index}',f"{member['name']} 原图壁线与成形截面",
                                         member.get('handles',[]),'unresolved',
                                         reason='本构件的宽高不能由原图多个站位的两侧实线独立确认，'
                                                '实际成形边界与管端仍需复核。',
                                         action='检查两侧实线、端面和横截面。分段或变截面应分别引用原图依据。'))
            checks.extend(measured)
            projection["physical_markers"]=[]
            for item in measured:
                point=(item.get("expected") or {}).get("center_xz_mm")
                if point is not None:
                    projection["physical_markers"].append({
                        "id":item["id"],"label":item["label"],"status":item["status"],"reason":item.get("reason",""),
                        "location_xz_mm":point,"handles":item.get("handles",[]),
                        "view":"auxiliary" if item["id"].startswith(("aux-plate-","aux-plane-")) else "side"})
            actual=projection.get("status")
            checks.append(_check("side-reprojection","原图与 STEP 可见轮廓双向回投",[],
                                 "matched" if actual=="matched" else "unresolved",
                                 reason={"review":"发现需结合视图和实体进一步核实的投影差异。",
                                         "matched":"在本次覆盖范围和容差内，两向投影轮廓吻合。"}
                                        .get(actual,"当前图证不足以可靠比较侧视轮廓。")))
    finally:
        App.closeDocument(doc.Name)
    if sha!=_digest(step): raise ValueError('比对时 STEP 已更新，请用当前构建重新核查。')
    for check in checks:
        if 'reason' not in check:
            measured=check.get('measured') or {}
            fields=(('reprojection_offset_mm','侧视偏差'),('axis_offset_mm','轴心偏差'),('edge_distance_p90_mm','轮廓偏差P90'),
                    ('diameter_mm','实测直径'),('thickness_mm','实测厚度'),('length_mm','实测长度'))
            facts=[f'{label} {measured[key]:g} mm' for key,label in fields if key in measured]
            if 'matched_edge_fraction' in check:
                facts.append(f"1.5 mm 范围内覆盖 {check['matched_edge_fraction']:.1%}，轮廓距离 P90 {check['distance_p90_mm']:g} mm")
            if 'bore' in measured:
                bore=measured['bore']; facts.append(f"实测内径 {bore['diameter_mm']:g} mm" if bore else '未检出对应内孔')
            if 'cross_hole' in measured:
                bore=measured['cross_hole']; facts.append(f"横钻孔 {bore['diameter_mm']:g} mm" if bore else '未检出对应横钻孔')
            if measured.get('rim_gaps'):
                gap=measured['rim_gaps'][0];facts.append(f"轮廓采样最大偏差 {gap['gap_mm']:g} mm，原图配准点 {gap['source_xyz_mm']}")
            for support in measured.get('stay_contacts',[]):
                gap=support['gap_mm'];text=f'{gap:g} mm' if gap is not None else '未定位'
                facts.append(f"{support['hand']} 侧支管间隙 {text}")
            for rib in measured.get('formed_details',[]):
                if not rib['matched']: facts.append('原图压筋或折边没有对应的成形见证')
            if check.get('status')=='missing': facts.append('源图候选有几何依据，STEP 在给定位置未检出相符特征。')
            if facts: check['reason']='，'.join(facts)
    totals=Counter(c['status'] for c in checks)
    blockers=[{'id':c['id'],'status':c['status'],'reason':c.get('reason','')}
              for c in checks if c['status'] in ('missing','mismatch')
              or (c['status']=='unresolved' and (c['id'].startswith(('source-section-','side-reprojection','aux-plane-','standalone-','program-'))
                                               or c['id'].endswith('-interference')))]
    conformance={'status':'requires_revision' if blockers else 'within_assessed_scope',
                 'blockers':blockers,
                 'scope':'基础参数和实体连通通过仅代表构造有效。原图外形、管端和独立视图须分别核查。'}
    return dict(source_sha256=source_sha,plan_sha256=key,step_sha256=sha,decoded_dxf_sha256=_digest(dxf),
                conformance=conformance,
                **({"projection_review":projection} if projection is not None else {}),
                counts={s:totals[s] for s in ('matched','missing','mismatch','unresolved')},checks=checks,
                scope='基于已注册的侧视和候选详图，独立重新打开 STEP 量测。轮廓投影含可见和被遮挡的边，不构成全图覆盖率。')


def audit_drawing_step(dxf_path,model_dir,*,source_sha256,python=None,stop=None,feature_items=None,
                       project_outline=False,unit_resolution=None):
    """Run source-versus-solid checks outside the MCP process, with cancellation and a CAD timeout."""
    from build import run_cad_process
    with tempfile.TemporaryDirectory(prefix='frame-audit-') as tmp:
        job=Path(tmp)/'request.json'; result=Path(tmp)/'result.json'
        job.write_text(json.dumps({'dxf':str(Path(dxf_path).resolve()),'folder':str(Path(model_dir).resolve()),
                                   'source_sha':source_sha256,'feature_items':feature_items,
                                   'project_outline':project_outline,'unit_resolution':unit_resolution},ensure_ascii=False),encoding='utf-8')
        run_cad_process(python or sys.executable,[Path(__file__).resolve(),job,result],stop)
        return _read(result)


if __name__=='__main__':
    request=_read(sys.argv[1]); output=_execute(**request)
    Path(sys.argv[2]).write_text(json.dumps(output,ensure_ascii=False,allow_nan=False),encoding='utf-8')
