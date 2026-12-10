"""Source-local planar checks for arbitrary model-authored CAD features."""
import math

from frame_profile_extrusions import REFERENCE, _references, _select


def _vector(size):
    return {'type':'array','items':{'type':'number'},'minItems':size,'maxItems':size}


PROGRAM_VIEW_SCHEMA={
    'type':'object','additionalProperties':False,
    'properties':{
        'name':{'type':'string','minLength':1,'maxLength':80},
        'handles':{'type':'array','items':REFERENCE,'minItems':1,'maxItems':96},
        'parts':{'type':'array','items':{'type':'string','minLength':1,'maxLength':160},'minItems':1,'maxItems':24},
        'source_origin_xy':_vector(2),'origin_xyz_mm':_vector(3),
        'horizontal_xyz':_vector(3),'vertical_xyz':_vector(3),
        'reason':{'type':'string','minLength':1,'maxLength':1200}},
    'required':['name','handles','parts','source_origin_xy','origin_xyz_mm','horizontal_xyz','vertical_xyz','reason'],
    'description':'在本原图局部平面核对指定零件。source_origin_xy是图面原点，origin_xyz_mm是对应模型点，'
                  'horizontal_xyz/vertical_xyz分别为图面X/Y在模型中的正交单位向量。比例沿用图纸已解析单位。'
                  'parts填本程序parts字典的键或existing的原标签。handles只选此视图的可见材料轮廓。'
                  'reason注明跨视图对应和姿态依据；投影匹配不能单独证明装配位置与未知尺寸。'}


def validate_views(views):
    for view in views:
        for key in ('source_origin_xy','origin_xyz_mm','horizontal_xyz','vertical_xyz'):
            if not all(math.isfinite(float(x)) for x in view[key]):
                raise ValueError('局部回投平面坐标必须有限。')
        u,v=view['horizontal_xyz'],view['vertical_xyz']
        if (abs(sum(x*x for x in u)-1)>1e-8 or abs(sum(x*x for x in v)-1)>1e-8
                or abs(sum(x*y for x,y in zip(u,v)))>1e-8):
            raise ValueError('局部回投平面需要正交单位向量，不能缩放或剪切投影来凑合轮廓。')


def audit_views(path, program, index, objects):
    import numpy as np
    from frame_agent_evidence import drawing_snapshot, _edge_style
    from frame_projection_compare import _curve, compare_edges
    from frame_projection_edges import project_plane_edges

    views=program.get('views',[])
    if not views:
        return []
    _,rows=drawing_snapshot(path)
    lookup=_references(rows)
    checks=[]
    for ordinal,view in enumerate(views,1):
        validate_views([view])
        check={'id':f'program-{index}-view-{ordinal}','label':view['name'],
               'handles':view['handles'],'status':'unresolved','registration':view,
               'reason':'该局部视图没有完成回投。'}
        checks.append(check)
        prefix=f'Drawing program {index} '
        requested=set(view['parts'])
        def belongs(label,name):
            return label in (name,prefix+name) or label.startswith(prefix+name+' / solid ')
        selected=[obj for obj in objects if any(belongs(obj.Label,name) for name in requested)]
        matched={name for name in requested if any(belongs(obj.Label,name) for obj in selected)}
        if matched!=requested:
            check['reason']='STEP 缺少所选零件：'+', '.join(sorted(requested-matched))
            check['status']='missing'
            continue
        scale=float(view.get('mm_per_drawing_unit',1))
        source=[];excluded=[]
        for ref in view['handles']:
            for row in _select(lookup,ref,expand=True):
                if _edge_style(row)!='edge':
                    excluded.append({'handle':row['handle'],'reason':'中心线、标注或隐藏线不能作为可见材料轮廓。'})
                    continue
                points=_curve(row,np.asarray(view['source_origin_xy']),np.array([scale,scale]))
                if points is None:
                    excluded.append({'handle':row['handle'],'reason':'当前图元不能用于本平面轮廓比较。'})
                    continue
                source.append({'id':row['handle'],'points':points,'kind':row['type'],
                               'refs':[{'handle':row['handle'],'occurrence':row.get('occurrence',0)}],
                               'parts':[],'bound':True})
        projected,limitations=project_plane_edges(selected,view['origin_xyz_mm'],view['horizontal_xyz'],view['vertical_xyz'],.25)
        model=[{**edge,'refs':[],'bound':True} for edge in projected]
        result=compare_edges(source,model,tolerance_mm=.25)
        coverage=result['coverage']
        check['measured']={'plane':view,'coverage':coverage,'findings':result['findings'],
                           'excluded_source':excluded,'limitations':limitations}
        if not source or not model or limitations or excluded:
            check['reason']='局部轮廓或实体消隐不完整，保留待核。'
        elif min(coverage.get('source_matched_fraction',0),coverage.get('model_matched_fraction',0))>=.98:
            check.update(status='matched',reason='在所申报的实际局部平面内，原图与 STEP 可见轮廓双向覆盖达到98%。该结果不独立证明装配配准与第三维。')
        else:
            check.update(status='mismatch',reason='所申报局部平面内的 STEP 与原图存在轮廓差异，请按源图图元和零件归属修订。')
    return checks
