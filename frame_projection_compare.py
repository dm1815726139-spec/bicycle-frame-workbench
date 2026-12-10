"""Registered, bidirectional comparison of a drawing side view and visible edges of a reopened STEP."""
from collections import Counter,defaultdict
import math

import numpy as np
from scipy.spatial import cKDTree

from frame_agent_evidence import drawing_snapshot, _edge_style, _edge_scope
from frame_point_relations import placed_point


TOLERANCE_MM = 1.0
_PITCH = .5
_MAX_LENGTH = 70000.  # millimetres in one view, before allocating a comparison grid
_MAX_EDGES = 4000
_ANGULAR_COS = math.cos(math.radians(30))


def _summary(status, reason):
    return {"status":status,"view":"side_xz","units":"mm","tolerance_mm":TOLERANCE_MM,
            "coverage":{},"findings":[],"plot":{"source":[],"model":[],"differences":[]},"limitations":[reason]}


def _registration(plan, rows, complete):
    side=plan.get("side",{})
    proposal=plan.get("model_decision",{}).get("proposal",{})
    evidence=side.get("evidence",{})
    origin=np.asarray(side.get("origin_drawing_xy",[]),dtype=float)
    sign=side.get("x_sign")
    scale=side.get("drawing_unit_to_mm")
    if (origin.shape!=(2,) or not np.isfinite(origin).all() or sign not in (-1,1) or
            side.get("z_sign",1)!=1 or not isinstance(scale,(int,float)) or not math.isfinite(scale) or scale<=0):
        raise ValueError("缺少可验证的图面原点、比例或侧视方向。")
    factors=np.array([sign*scale,scale])
    lms=side.get("landmarks",{})
    refs=proposal.get("landmarks",evidence.get("landmark_refs",{}))
    anchors={}
    for name,ref in refs.items():
        if not isinstance(ref,dict) or "handle" not in ref or name not in lms:
            continue
        point=placed_point(rows,ref,complete)
        measured=(np.asarray(point["xy"])-origin)*factors
        if np.linalg.norm(measured-lms[name])>.15:
            raise ValueError(f"重新读取的 {name} 图元与建模基准相差超过 0.15 mm，请核对视图和单位。")
        anchors[name]={"handle":ref["handle"],"occurrence":point["occurrence"],"xz_mm":measured.round(3).tolist()}
    if len({tuple(r["xz_mm"]) for r in anchors.values()})<2:
        raise ValueError("需要至少两个不同位置的原图定位点，以重新核实比例、平移和镜向。")
    raw_bounds=proposal.get("view_bounds") or evidence.get("view_bounds")
    if proposal.get("revision") and not raw_bounds:
        raise ValueError("图纸选有版次，尚无绑定当前版次的侧视窗口。")
    declared=None
    if raw_bounds:
        native=np.asarray(raw_bounds,dtype=float)
        if native.shape!=(4,) or not np.isfinite(native).all() or np.any(native[2:]<=native[:2]):
            raise ValueError("已选视图的图面边界无效。")
        corners=(native.reshape(2,2)-origin)*factors
        declared=np.r_[corners.min(axis=0),corners.max(axis=0)]
    points=list(lms.values())+[p for m in side.get("members",[]) for p in m.get("path",[])]
    coords=np.asarray(points,dtype=float)
    if coords.ndim!=2 or coords.shape[1]!=2 or not np.isfinite(coords).all():
        raise ValueError("缺少图面主体的有限范围。")
    sizes=[side.get("dimensions",{}).get(k,0) for k in ("head_od","seat_od","bb_od")]
    sizes.extend(m.get("height_mm",0) for m in side.get("members",[]))
    margin=max([20.]+[float(x) for x in sizes if isinstance(x,(int,float)) and x>0])
    bounds=np.r_[coords.min(axis=0)-margin,coords.max(axis=0)+margin]
    if declared is not None:
        if any((np.asarray(a["xz_mm"]) < declared[:2]-.15).any() or
               (np.asarray(a["xz_mm"]) > declared[2:]+.15).any() for a in anchors.values()):
            raise ValueError("有定位点落在所选侧视窗口之外。")
        bounds=np.r_[np.maximum(bounds[:2],declared[:2]),np.minimum(bounds[2:],declared[2:])]
    registration={"origin_drawing_xy":origin.tolist(),"mm_per_drawing_unit":scale,"x_sign":sign,
                  "z_sign":1,"observer_y":-sign,"bounds_xz_mm":bounds.round(4).tolist(),
                  "declared_bounds_xy":raw_bounds,"anchors":anchors}
    return origin,factors,bounds,registration


def _curve(row,origin,factors):
    if "cos_axis_xy" in row:
        u,v=np.array(row["cos_axis_xy"]),np.array(row["sin_axis_xy"])
        # 0.05 mm chord sag, additionally bounded to five degrees on tightly curved edges.
        radius=max(np.linalg.norm(u*factors),np.linalg.norm(v*factors))
        angle=min(math.radians(5),2*math.acos(max(-1.,1-.05/max(.05,radius))))
        count=max(2,math.ceil(abs(row["sweep_rad"])/max(angle,1e-6)))
        if count>8000:
            return None
        t=(row["start_parameter_rad"]+np.linspace(0,row["sweep_rad"],count+1))[:,None]
        result=row["center_xy"]+np.cos(t)*u+np.sin(t)*v
    elif "start_xy" in row and "end_xy" in row:
        result=np.array([row["start_xy"],row["end_xy"]])
    else:
        return None
    return (result-origin)*factors


def _clip_segment(a,b,bounds):
    """Clip in model XZ. A cropped detail has no evidential value outside the window."""
    lo,hi=0.,1.
    delta=b-a
    for i,d in enumerate(delta):
        if abs(d)<1e-12:
            if a[i]<bounds[i] or a[i]>bounds[i+2]:
                return None
        else:
            t0,t1=sorted(((bounds[i]-a[i])/d,(bounds[i+2]-a[i])/d))
            lo,hi=max(lo,t0),min(hi,t1)
            if lo>=hi:
                return None
    return a+lo*delta,a+hi*delta


def _clipped(points,bounds):
    if (points.min(axis=0)>=bounds[:2]).all() and (points.max(axis=0)<=bounds[2:]).all():
        return [points]
    runs=[]
    for a,b in zip(points,points[1:]):
        cut=_clip_segment(a,b,bounds)
        if cut is None:
            continue
        start,end=cut
        if runs and np.linalg.norm(runs[-1][-1]-start)<1e-7:
            runs[-1].append(end)
        else:
            runs.append([start,end])
    return [np.asarray(run) for run in runs]


def _assembly_support(side):
    """Source-based corridors around signed members, independent of the exported STEP."""
    segments=[]
    radii=[]
    def add(path,radius):
        for a,b in zip(path,path[1:]):
            segments.append((a,b))
            radii.append(radius)
    for member in side.get("members",[]):
        add(member.get("path",[]),.5*float(member.get("height_mm") or 0)+8.)
    marks=side.get("landmarks",{}); dims=side.get("dimensions",{})
    if not segments:
        return None
    for key in ("seat","head"):
        if key+"_bottom" in marks and key+"_top" in marks:
            add([marks[key+"_bottom"],marks[key+"_top"]], .5*float(dims.get(key+"_od") or 0)+8.)
    if "bb" in marks:
        add([marks["bb"],marks["bb"]],.5*float(dims.get("bb_od") or 0)+8.)
    lines=np.asarray(segments)
    delta=lines[:,1]-lines[:,0]
    return lines[:,0],delta,np.maximum((delta*delta).sum(axis=1),1e-12),np.asarray(radii)


def _near_assembly(path,support):
    if support is None:
        return True
    a,d,squared,radii=support
    length=np.linalg.norm(np.diff(path,axis=0),axis=1)
    stations=np.r_[0,np.cumsum(length)]
    test=np.column_stack([np.interp(np.linspace(0,stations[-1],11),stations,path[:,i]) for i in range(2)])
    offset=test[:,None,:]-a
    t=((offset*d).sum(axis=2)/squared).clip(0,1)
    distance=np.linalg.norm(offset-t[:,:,None]*d,axis=2)
    return int((distance<=radii).any(axis=1).sum())>=6


def _source_edges(plan,rows,origin,factors,bounds):
    selected=plan["side"]
    handles={str(h).upper() for m in selected.get("members",[]) for h in m.get("handles",[])}
    for m in selected.get("members",[]):
        for pair in m.get("section_orientation_check",{}).get("wall_pairs",[]):
            handles.update(h.split("@")[0].upper() for h in pair["walls"])
    edges=[]
    excluded=Counter()
    support=_assembly_support(selected)
    anchors=plan.get("model_decision",{}).get("proposal",{}).get("landmarks",{})
    placed={(str(ref["handle"]).upper(),ref.get("occurrence",0))
            for ref in anchors.values() if isinstance(ref,dict) and "handle" in ref}
    bound_inserts={_edge_scope(row) for row in rows if row.get("insert_path")
                   and (row["handle"].upper(),row["occurrence"]) in placed}
    for row in rows:
        corners=(np.asarray(row["bounds_xy"]).reshape(2,2)-origin)*factors
        low,high=corners.min(axis=0),corners.max(axis=0)
        if (high<bounds[:2]).any() or (low>bounds[2:]).any():
            continue
        if row["type"] not in ("LINE","ARC","CIRCLE","ELLIPSE","LWPOLYLINE","POLYLINE","SPLINE"):
            excluded["annotation_or_non_curve"]+=1
            continue
        if _edge_style(row)!="edge":
            excluded["axis_hidden_annotation_or_border"]+=1
            continue
        pts=_curve(row,origin,factors)
        if pts is None:
            excluded["unsupported_curve"]+=1
            continue
        ref={"handle":row["handle"],"occurrence":row["occurrence"]}
        if "segment_index" in row:
            ref["segment_index"]=row["segment_index"]
        for path in _clipped(pts,bounds):
            bound=row["handle"].upper() in handles or _edge_scope(row) in bound_inserts
            if not bound and not _near_assembly(path,support):
                excluded["unregistered_context"]+=1
                continue
            edges.append({"points":path,"refs":[ref],"bound":bound,
                          "scope":(_edge_scope(row),row["effective_layer"].casefold()),
                          "kind":row["type"],"closed":np.linalg.norm(path[0]-path[-1])<.01})
    return edges,dict(excluded)


def _unique(edges):
    """Collapse identical placed traces. Distinct solids at identical XZ cannot be counted in a single view."""
    unique={}
    for edge in edges:
        points=np.asarray(edge["points"],dtype=float)
        valid=np.r_[True,np.linalg.norm(np.diff(points,axis=0),axis=1)>1e-7]
        points=points[valid]
        if len(points)<2:
            continue
        keypoints=np.round(points,4)
        key=min(keypoints.tobytes(),keypoints[::-1].tobytes())
        if key in unique:
            old=unique[key]
            old["refs"]+=edge.get("refs",[])
            old["parts"]=list(dict.fromkeys(old["parts"]+edge.get("parts",[])))
            old["bound"] |= edge.get("bound",False)
            if old.get("scope",())!=edge.get("scope",()):
                old["scope"]=None
        else:
            unique[key]={**edge,"points":points,"parts":list(edge.get("parts",[])),
                         "refs":list(edge.get("refs",[])),"bound":edge.get("bound",False)}
    return list(unique.values())


def _intervals(edges):
    """Split measured polylines into short straight intervals, retaining ownership and physical length."""
    lengths=[np.linalg.norm(np.diff(e["points"],axis=0),axis=1) for e in edges]
    if len(edges)>_MAX_EDGES or sum(float(row.sum()) for row in lengths)>_MAX_LENGTH:
        raise ValueError("已注册区域的几何超过单视图核查容量，请缩小侧视范围后重测。")
    starts=[];ends=[];ranges=[]
    for edge,length in zip(edges,lengths):
        path=edge["points"]
        n=np.maximum(1,np.ceil(length/_PITCH).astype(int))
        nums=np.repeat(np.arange(len(n)),n)
        slots=np.arange(n.sum())-np.repeat(np.cumsum(n)-n,n)
        step=(path[1:]-path[:-1])/n[:,None]
        a=path[nums]+slots[:,None]*step[nums]
        starts.append(a)
        ends.append(a+step[nums])
        ranges.append(len(a))
    start=np.concatenate(starts)
    end=np.concatenate(ends)
    delta=end-start
    size=np.linalg.norm(delta,axis=1)
    return {"a":start,"b":end,"mid":(start+end)/2,"size":size,"unit":delta/size[:,None],
            "spans":np.r_[0,np.cumsum(ranges)],"tree":cKDTree((start+end)/2)}


def _distances(s,t,tolerance,*,aligned_distance=False):
    """Distance to nearby finite segments with compatible tangent, so a crossing is not a match."""
    distances=[];matches=[]
    k=min(24,len(t["size"]))
    for offset in range(0,len(s["size"]),2048):
        p=s["mid"][offset:offset+2048]
        _,idx=t["tree"].query(p,k=k)
        idx=idx.reshape(len(p),k)
        rays=p[:,None,:]-t["a"][idx]
        tangent=t["unit"][idx]
        station=(rays*tangent).sum(axis=2).clip(0,t["size"][idx])
        gaps=np.linalg.norm(rays-station[:,:,None]*tangent,axis=2)
        parallel=abs((s["unit"][offset:offset+len(p),None,:]*tangent).sum(axis=2))>=_ANGULAR_COS
        distances.append((np.where(parallel,gaps,np.inf) if aligned_distance else gaps).min(axis=1))
        matches.append(((gaps<=tolerance)&parallel).any(axis=1))
    return np.concatenate(distances),np.concatenate(matches)


def _runs(mask,closed):
    padded=np.r_[False,mask,False]
    starts=np.flatnonzero(~padded[:-1]&padded[1:])
    ends=np.flatnonzero(padded[:-1]&~padded[1:])
    runs=[np.arange(a,b) for a,b in zip(starts,ends)]
    if closed and len(runs)>1 and mask[0] and mask[-1]:
        runs[0]=np.r_[runs[-1],runs[0]]
        runs.pop()
    return runs


def _source_cycles(edges):
    """Find simple components with exactly two incident native endpoints at every joint."""
    by_scope=defaultdict(list)
    for i,edge in enumerate(edges):
        if edge.get("scope",()) is not None and np.linalg.norm(edge["points"][0]-edge["points"][-1])>.08:
            by_scope[edge.get("scope",())].append(i)
    for ids in by_scope.values():
        pts=np.array([end for i in ids for end in edges[i]["points"][[0,-1]]])
        neighbors=cKDTree(pts).query_ball_point(pts,.06)
        links={}
        for a,matches in enumerate(neighbors):
            other=[k for k in matches if k!=a]
            if len(other)==1 and len(neighbors[other[0]])==2 and a//2!=other[0]//2:
                links[a]=other[0]
        seen=set()
        for local in range(len(ids)):
            if local in seen:
                continue
            start=2*local; current=start; route=[]
            while current//2 not in seen:
                seen.add(current//2);route.append(ids[current//2])
                if (current^1) not in links:
                    break
                current=links[current^1]
                if current==start:
                    if 2<=len(route)<=64:
                        yield route
                    break


def _cluster_source(edges,s,matches,gaps,rows):
    pieces=defaultdict(list)
    for row in rows:
        pieces[row[1]["edge_index"]].append(row)
    grouped=[];consumed=set()
    for cycle in _source_cycles(edges):
        lengths=[];missing=[];paths=[]
        for i in cycle:
            a,b=s["spans"][i:i+2]
            sizes=s["size"][a:b]
            absent=~matches[a:b]
            lengths.append(float(sizes.sum()));missing.append(float(sizes[absent].sum()))
            for run in _runs(absent,False):
                idx=a+run
                paths.append(np.vstack([s["a"][idx],s["b"][idx[-1]]]))
        if (any(m<.8*length for m,length in zip(missing,lengths)) or
                sum(missing)<.92*sum(lengths) or sum(missing)<2*TOLERANCE_MM):
            continue
        points=np.concatenate(paths)
        # Reject bowties and self-crossing outlines; they need a human interpretation.
        from frame_source_contours import _segments_cross
        simplified=[np.asarray(_simplify(edges[i]["points"])) for i in cycle]
        segments=[(a,b) for p in simplified for a,b in zip(p,p[1:])]
        if len(segments)>160 or any(_segments_cross(a,b,c,d) for j,(a,b) in enumerate(segments)
                                   for c,d in segments[j+1:]
                                   if min(np.linalg.norm(p-q) for p in (a,b) for q in (c,d))>.06):
            continue
        ids=[ref for i in cycle for ref in edges[i]["refs"]]
        base_indices=np.concatenate([np.arange(*s["spans"][i:i+2]) for i in cycle])
        gap=float(gaps[base_indices[~matches[base_indices]]].max())
        lo,hi=points.min(axis=0),points.max(axis=0)
        item={"direction":"source_only","status":"review","geometry":"closed_source_contour",
              "edge_count":len(cycle),"source_refs":ids,"parts":[],"model_edge":None,"source_kind":"closed_chain",
              "bounds_xz_mm":np.r_[lo,hi].round(3).tolist(),"location_xz_mm":((lo+hi)/2).round(3).tolist(),
              "length_mm":round(sum(missing),3),"max_gap_mm":round(gap,3),
              "reason":"同一图层和放置实例的多段实线构成无分叉闭环，侧投影中整圈缺少对应轮廓。",
              "next_action":"先查该闭环属于槽、孔、独立零件还是辅助画法，核对其宿主、贯穿性及加工依据。",
              "probable_ambiguity":"二维闭环本身不能确定切深或装配前后关系。"}
        consumed.update(cycle)
        grouped.append(((2,any(edges[i]["bound"] for i in cycle),min(75.,sum(missing))*min(8.,gap)),item,paths))
    return grouped+[row for i,items in pieces.items() if i not in consumed for row in items]


def _simplify(points,tol=.07):
    """Bound the perpendicular deviation of plot polylines; handle closed curves and long lines."""
    keep={0,len(points)-1}
    stack=[(0,len(points)-1)]
    while stack:
        a,b=stack.pop()
        if b-a<2:
            continue
        v=points[b]-points[a]
        delta=points[a+1:b]-points[a]
        projection=np.clip(delta@v/max(float(v@v),1e-20),0.,1.)
        d=np.linalg.norm(delta-projection[:,None]*v,axis=1)
        i=int(np.argmax(d))
        if d[i]>tol:
            middle=a+i+1
            keep.add(middle);stack.extend([(a,middle),(middle,b)])
    return points[sorted(keep)].round(3).tolist()


def _rate_and_find(direction,edges,s,t,tolerance):
    distances,matches=_distances(s,t,tolerance)
    result=[]
    for i,edge in enumerate(edges):
        start,end=s["spans"][i:i+2]
        closed=np.linalg.norm(edge["points"][0]-edge["points"][-1])<.03
        for run in _runs(~matches[start:end],closed):
            idx=start+run
            length=float(s["size"][idx].sum())
            if length<max(1.5,2*tolerance):
                continue
            points=np.vstack([s["a"][idx],s["b"][idx[-1]]])
            low,high=points.min(axis=0),points.max(axis=0)
            gap=float(distances[idx].max())
            refs=edge["refs"]
            parts=edge["parts"]
            if direction=="source_only":
                reason="原图连续实线在 STEP 可见投影中未找到同向轮廓。"
                action="定位图元并核对其零件归属、前后遮挡和另一视图；能确定的细节再补建。"
            else:
                reason="STEP 可见投影的连续边在同版侧视图中未找到同向实线。"
                action="按零件与坐标重查管路止点、截面、接头及原图是否省略交线。"
            fraction=len(idx)/max(1,end-start)
            item={"direction":direction,"status":"review","bounds_xz_mm":np.r_[low,high].round(3).tolist(),
                  "location_xz_mm":s["mid"][idx[len(idx)//2]].round(3).tolist(),"length_mm":round(length,3),
                  "max_gap_mm":round(gap,3),"parts":parts,"source_refs":refs,
                  "model_edge":edge.get("id"),"source_kind":edge.get("kind"),
                  "reason":reason,"next_action":action,
                  "probable_ambiguity":"仅作图面差异；遮挡、简化画法或参考轮廓亦会产生差异。"}
            # Complete small closed contours and cited evidence should survive the top-of-report limit.
            score=(int(closed and fraction>.8),edge["bound"],min(75.,length)*min(8.,max(1.,gap)))
            item["edge_index"]=i
            result.append((score,item,[points]))
    if direction=="source_only":
        result=_cluster_source(edges,s,matches,distances,result)
    for _,item,_ in result:
        item.pop("edge_index",None)
    return float(s["size"][matches].sum()/s["size"].sum()),sorted(result,key=lambda row:row[0],reverse=True)


def compare_edges(source,model,*,tolerance_mm=TOLERANCE_MM):
    """Compare curves already registered in millimetres. All findings are local review candidates."""
    source,model=_unique(source),_unique(model)
    if not source or not model:
        return _summary("unassessed","已注册窗口内某一侧没有可用于双向对照的曲线。")
    try:
        a,b=_intervals(source),_intervals(model)
    except ValueError as exc:
        return _summary("unassessed",str(exc))
    sr,src_find=_rate_and_find("source_only",source,a,b,tolerance_mm)
    mr,mdl_find=_rate_and_find("model_only",model,b,a,tolerance_mm)
    coverage={"source_edges":len(source),"model_edges":len(model),"source_length_mm":round(float(a["size"].sum()),2),
              "model_length_mm":round(float(b["size"].sum()),2),"source_matched_fraction":round(sr,5),
              "model_matched_fraction":round(mr,5),"source_difference_runs":len(src_find),"model_difference_runs":len(mdl_find)}
    findings=[];differences=[]
    for prefix,rows in (("source",src_find),("model",mdl_find)):
        for i,(_,item,paths) in enumerate(rows[:24],1):
            uid=f"side-{prefix}-{i}"
            item["id"]=uid
            findings.append(item)
            differences.extend({"points":_simplify(points),"direction":item["direction"],"finding_id":uid} for points in paths)
    def plot(edges):
        return [{"points":_simplify(e["points"]),**({"refs":e["refs"]} if e["refs"] else {}),
                 **({"part":e.get("part"),"parts":e["parts"]} if e.get("part") else {})} for e in edges]
    return {"status":"review" if findings else "matched","view":"side_xz","units":"mm","tolerance_mm":tolerance_mm,
            "coverage":coverage,"findings":findings,"plot":{"source":plot(source),"model":plot(model),"differences":differences},
            "limitations":["只比较选定侧视和车架范围内的可见轮廓；被遮挡、重投影、侧向深度和盲孔仍需剖面或实体核查。",
                           "长度覆盖率按本视图已采样的图线计算。仅列出每个方向最多 24 个、连续长度达到两倍容差的差异。"]}


def compare_isolated_parts(result,isolated):
    """Test the same missing drawing stroke against each isolated solid, without changing the assembly score."""
    sources=[r for r in result['findings'] if r['direction']=='source_only']
    if not sources or not isolated:
        return
    paths=defaultdict(list)
    for row in result['plot']['differences']:
        if row['direction']=='source_only':
            paths[row['finding_id']].append({'points':np.asarray(row['points'])})
    parts=[]
    for name,traces in isolated:
        edges=_unique([{'points':trace} for trace in traces])
        if not edges:
            continue
        try:
            intervals=_intervals(edges)
        except ValueError:
            continue
        points=np.vstack([edge['points'] for edge in edges])
        parts.append((name,points.min(axis=0),points.max(axis=0),intervals))
    tolerance=result['tolerance_mm']
    for finding in sources:
        edges=_unique(paths[finding['id']])
        if not edges or not parts:
            continue
        samples=_intervals(edges)
        low,high=np.asarray(finding['bounds_xz_mm']).reshape(2,2)
        matches=[]
        for name,lo,hi,part in parts:
            if (lo>low+tolerance).any() or (hi<high-tolerance).any():
                continue
            gaps,aligned=_distances(samples,part,tolerance,aligned_distance=True)
            if aligned.all():
                matches.append({'part':name,'max_gap_mm':round(float(gaps.max()),3)})
        finding['isolated_projection']={'status':'matched_in_isolation' if matches else 'no_full_match',
                                        'components':matches,'parts_checked':len(parts)}
        if matches:
            finding['next_action']='这段原图轮廓在分件回投中已有完整同向边。先核对这些零件的归属和装配遮挡，再决定是否需要补建。'


def audit_side_projection(dxf,plan,objects):
    from frame_projection_edges import project_side_edges
    scan,rows=drawing_snapshot(dxf)
    try:
        origin,factors,bounds,registration=_registration(plan,rows,scan["complete_scan"])
    except (KeyError,ValueError,TypeError) as exc:
        return _summary("unregistered",str(exc))
    if not scan["complete_scan"]:
        result=_summary("unassessed","原图图元读取不完整，当前视图无法形成可靠的双向差异。")
        result["registration"]=registration
        return result
    source,excluded=_source_edges(plan,rows,origin,factors,bounds)
    isolated=[]
    projected,limits=project_side_edges(objects,_PITCH,observer_y=registration["observer_y"],isolated=isolated)
    model=[{**edge,"points":trace} for edge in projected
           for trace in _clipped(np.asarray(edge["points"],dtype=float),bounds)]
    result=compare_edges(source,model)
    compare_isolated_parts(result,isolated)
    result.update(registration=registration)
    result["coverage"]["excluded_drawing_entities"]=excluded
    if excluded.get("unregistered_context"):
        result["limitations"].append("窗口可含辅助视图和参考线。与选定车架图元、定位块及管件周边无关联的独立轮廓未计入；此区域的零件须单独配准。")
    if excluded.get("unsupported_curve"):
        result["limitations"].append("有原图曲线仅能读取保守边界，已排除；该处的模型多线结论须复核。")
    result["limitations"].extend(limits)
    return result
