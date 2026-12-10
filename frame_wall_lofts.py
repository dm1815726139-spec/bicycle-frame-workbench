"""Measure model-selected side walls for a varying elliptical tube loft."""
import math

import numpy as np

from frame_agent_evidence import _edge_scope, _edge_style, drawing_snapshot
from frame_choice_tools import _station_intersections


def _row_endpoints(row):
    if 'start_xy' in row and 'end_xy' in row:
        return [np.asarray(row['start_xy'], dtype=float), np.asarray(row['end_xy'], dtype=float)]
    if 'center_xy' in row and 'radius' in row and 'start_parameter_rad' in row and 'sweep_rad' in row:
        c = np.asarray(row['center_xy'], dtype=float)
        r = float(row['radius'])
        ca = np.asarray(row.get('cos_axis_xy', [1.0, 0.0]), dtype=float)
        sa = np.asarray(row.get('sin_axis_xy', [0.0, 1.0]), dtype=float)
        t0 = float(row['start_parameter_rad'])
        t1 = t0 + float(row['sweep_rad'])
        return [c + r * (math.cos(t0) * ca + math.sin(t0) * sa),
                c + r * (math.cos(t1) * ca + math.sin(t1) * sa)]
    return []


def _adjacent_wall_hints(src, groups, tol_mm=1.5):
    """Find unselected visible LINE/ARC edges touching the selected wall ends in the same scope."""
    path = getattr(src, 'path', None)
    if not path:
        return {}
    try:
        _, all_rows = drawing_snapshot(path)
    except Exception:
        return {}
    scopes = {_edge_scope(r) for g in groups for r in g}
    if len(scopes) != 1:
        return {}
    scope = next(iter(scopes))
    selected = {str(r.get('handle', '')).upper() for g in groups for r in g}
    tol = tol_mm / max(float(getattr(src, 'scale', 1.0) or 1.0), 1e-9)
    hints = {}
    for key, group in zip(('first', 'second'), groups):
        tips = [pt for row in group for pt in _row_endpoints(row)]
        if not tips:
            continue
        found = []
        for row in all_rows:
            if row.get('type') not in ('LINE', 'ARC'):
                continue
            handle = str(row.get('handle', '')).upper()
            if not handle or handle in selected:
                continue
            if _edge_scope(row) != scope or _edge_style(row) != 'edge':
                continue
            pts = _row_endpoints(row)
            if any(float(np.linalg.norm(p - tip)) <= tol for p in pts for tip in tips):
                if handle not in found:
                    found.append(handle)
        if found:
            hints[key] = found[:8]
    return hints


def _format_wall_hints(hints):
    if not hints:
        return ''
    parts = [f"{k} 端邻接可见边={v}" for k, v in hints.items() if v]
    if not parts:
        return ''
    return ' 提示：所选壁线末端连有未选中的可见实体边（可核对是否为同一管壁的延续段）：' + '，'.join(parts) + '。'


def _extended_rows(rows, reach):
    extended=[]
    for row in rows:
        copy=dict(row)
        if 'cos_axis_xy' in row:
            copy.update(start_parameter_rad=0.,sweep_rad=math.tau)
        else:
            a,b=np.asarray(row['start_xy']),np.asarray(row['end_xy'])
            length=np.linalg.norm(b-a)
            if length<=1.e-10:
                raise ValueError('管壁包含零长直线。')
            direction=(b-a)/length
            copy.update(start_xy=(a-direction*reach).tolist(),end_xy=(b+direction*reach).tolist())
        extended.append(copy)
    return extended


def resolve_wall_stations(src, member, path, origin, sign, width, wall):
    selection=member['side_walls']
    groups=[[src.row(ref) for ref in selection[key]] for key in ('first','second')]
    rows=groups[0]+groups[1]
    if any(_edge_style(row)!='edge' for row in rows):
        raise ValueError('成形管壁必须引用可见实体轮廓，不能使用标注线、中心线或虚线。')
    if len({_edge_scope(row) for row in rows})!=1:
        raise ValueError('两侧管壁须来自同一放置视图。')
    paper=[np.asarray(p)*np.array([sign,1.])/src.scale+origin for p in path]
    lengths=[float(np.linalg.norm(b-a)) for a,b in zip(paper,paper[1:])]
    total=sum(lengths)
    count=min(160,max(12,math.ceil(total*src.scale/6.)))
    stations=[]
    probes=[]
    for index in range(count+1):
        distance=total*index/count
        remaining=distance
        for segment,(a,b,length) in enumerate(zip(paper,paper[1:],lengths)):
            if remaining<=length or segment==len(lengths)-1:
                tangent=(b-a)/length
                point=a+tangent*remaining
                break
            remaining-=length
        normal=np.array([-tangent[1],tangent[0]])
        def uv(p):
            delta=np.asarray(p)-point
            return float(delta@tangent),float(delta@normal)
        offsets=[]
        for group in groups:
            hits=sorted(value for row in group for value in
                        _station_intersections(row,0.,uv,tangent,normal))
            unique=[]
            for value in hits:
                if not unique or abs(value-unique[-1])*src.scale>.05:
                    unique.append(value)
            if len(unique)>1:
                raise ValueError('已选管壁在同一站位有多个交点，请分段选择真实外壁。')
            offsets.append(unique[0] if unique else None)
        probes.append((point,tangent,normal,offsets))
    finite=[i for i,(_,_,_,offsets) in enumerate(probes) if all(v is not None for v in offsets)]
    if len(finite)<2:
        raise ValueError('两侧实线未提供两个不同的实测站位，请核对对应管壁。')
    if any(a+1!=b for a,b in zip(finite,finite[1:])):
        hints=_adjacent_wall_hints(src,groups)
        raise ValueError('两侧管壁的实测站位中间有断缺，不能跨越未画出的材料。'+_format_wall_hints(hints))
    extensions=[_extended_rows(group,total) for group in groups]
    for index,(point,tangent,normal,offsets) in enumerate(probes):
        extrapolated=[]
        if any(value is None for value in offsets):
            near=finite[0] if index<finite[0] else finite[-1]
            reference=probes[near][3]
            def uv(p):
                delta=np.asarray(p)-point
                return float(delta@tangent),float(delta@normal)
            offsets=list(offsets)
            for side,group in enumerate(extensions):
                if offsets[side] is not None:
                    continue
                hits=[v for row in group for v in _station_intersections(row,0.,uv,tangent,normal)]
                if not hits:
                    hints=_adjacent_wall_hints(src,groups)
                    raise ValueError('端部原生壁线无法解析延续至已选接头，请核对管端。'+_format_wall_hints(hints))
                value=min(hits,key=lambda v:abs(v-reference[side]))
                if abs(value-reference[side])*src.scale>max(width,abs(reference[0]-reference[1])*src.scale):
                    raise ValueError('端部壁线延续偏离实测截面过远。')
                offsets[side]=value
                tip=(point+value*normal-origin)*np.array([sign,1.])*src.scale
                extrapolated.append(tip.tolist())
        lo,hi=sorted(offsets)
        height=(hi-lo)*src.scale
        if height<=2*wall or width<=2*wall:
            raise ValueError('实测截面小于两倍壁厚，不能形成空心管。')
        if not lo<=0<=hi:
            raise ValueError('所选轴线未处于两侧管壁之间，请复查同一构件的轴线和外壁。')
        center=point+(lo+hi)/2*normal
        model=(center-origin)*np.array([sign,1.])*src.scale
        axis=tangent*np.array([sign,1.])
        stations.append({'sample':index,'center_xz_mm':model.tolist(),'height_mm':height,'width_mm':width,
                         'tangent_xz':axis.tolist(),'junction_wall_points_xz_mm':extrapolated})
    extended=[finite[0]/count*total*src.scale,(count-finite[-1])/count*total*src.scale]
    hints=_adjacent_wall_hints(src,groups) if max(extended)>.1 else {}
    return {'stations':stations,'source_refs':selection,'trimmed_axis_ends_mm':[0.,0.],
            'junction_extension_mm':extended,
            'adjacent_wall_hints':hints,
            'method':'model_selected_visible_side_walls',
            'limitations':['横向宽度沿用模型选定的截面图证。中间截面采用椭圆，站间插值方式记录于 constructed_interpolation，壁厚按两轴缩小，成形表面需继续回投复核。',
                          '端部原生壁线解析延续须落入实际接收实体，再按实体裁切；无法验证接头时构建失败。']}


def build_wall_tube(spec, wall):
    import FreeCAD as App
    import Part
    import cad_kernel as cad

    if not all('tangent_xz' in row for row in spec['stations']):
        data=[(App.Vector(row['center_xz_mm'][0],0,row['center_xz_mm'][1]),row['width_mm'],row['height_mm'])
              for row in spec['stations']]
        return cad.loft_tube(data,wall),cad.loft_solid(data)
    wires=[]
    inner=[]
    for row in spec['stations']:
        x,z=row['center_xz_mm'];dx,dz=row['tangent_xz']
        center=App.Vector(x,0,z);tangent=App.Vector(dx,0,dz);reference=App.Vector(0,1,0)
        w,h=row['width_mm'],row['height_mm']
        wires.append(cad._section(center,tangent,w,h,reference))
        inner.append(cad._section(center,tangent,w-2*wall,h-2*wall,reference))
    for ruled,degree in ((False,2),(True,3)):
        try:
            outer=Part.makeLoft(wires,True,ruled,False,degree)
            cavity=Part.makeLoft(inner,True,ruled,False,degree)
            body=cad.cut(outer,cavity)
            if body.isValid() and len(body.Solids)==1:
                spec['constructed_interpolation']='smooth_degree_2' if not ruled else 'ruled'
                return body,outer
        except (Part.OCCError,RuntimeError,ValueError):
            continue
    # The same ruled interpolation can be constructed one span at a time.
    # This avoids a global loft topology failure without changing any station.
    skins=[]
    tubes=[]
    try:
        for index in range(len(wires)-1):
            skin=Part.makeLoft(wires[index:index+2],True,True,False)
            cavity=Part.makeLoft(inner[index:index+2],True,True,False)
            tube=cad.cut(skin,cavity)
            if not tube.isValid() or len(tube.Solids)!=1:
                raise ValueError(f'第 {index+1} 段空心放样无效')
            skins.append(skin);tubes.append(tube)
        outer=skins[0].multiFuse(skins[1:]).removeSplitter()
        body=tubes[0].multiFuse(tubes[1:]).removeSplitter()
        if not body.isValid() or len(body.Solids)!=1:
            raise ValueError('分段实体未形成单一有效管体')
    except (Part.OCCError,RuntimeError,ValueError) as exc:
        heights=[row['height_mm'] for row in spec['stations']]
        raise ValueError(f'双壁放样失败（{len(wires)} 站，高度范围 {min(heights):.3f}–{max(heights):.3f} mm）：{exc}') from exc
    spec['constructed_interpolation']='fused_ruled_spans'
    return body,outer


def validate_wall_junctions(spec, receivers):
    import FreeCAD as App
    import Part
    hint_text=_format_wall_hints(spec.get('adjacent_wall_hints') or {})
    for row in spec['stations']:
        for x,z in row.get('junction_wall_points_xz_mm',[]):
            point=App.Vector(x,0,z)
            supported=any(shape.isInside(point,.15,True) or shape.distToShape(Part.Vertex(point))[0]<=.25
                          for shape in receivers)
            if not supported:
                raise ValueError(f'端部延续壁线在 X={x:.3f}, Z={z:.3f} mm 未进入接收实体，禁止补出无图证材料。请复查真实管端或接收件。{hint_text}')
