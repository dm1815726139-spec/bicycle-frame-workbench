"""A bounded geometry-only program authored by the modeling agent."""
import ast
import math

from frame_agent_evidence import drawing_snapshot
from frame_profile_extrusions import REFERENCE, _references, _select, _to_edges
from frame_program_views import PROGRAM_VIEW_SCHEMA, validate_views


CAD_PROGRAM_SCHEMA={
    'type':'object','additionalProperties':False,
    'properties':{
        'name':{'type':'string','minLength':1,'maxLength':80},
        'handles':{'type':'array','items':REFERENCE,'minItems':1,'maxItems':48},
        'code':{'type':'string','minLength':1,'maxLength':18000},
        'reason':{'type':'string','minLength':1,'maxLength':1200},
        'views':{'type':'array','items':PROGRAM_VIEW_SCHEMA,'maxItems':12,
                 'description':'为该程序的每个独立视图登记实际投影平面，重开STEP后自动双向比对。缺省时该程序的图纸一致性保留待核。'},
        'reads_as':{'type':'string','enum':['round_tube','plate','other'],
                    'description':'当所引图元呈等距双壁带（间距恒定、无孔、壁线占主导）时必填：本图把圆管画成两条壁线，'
                                  '须说明按圆管还是板材构造，不能默认按薄板拉伸。'},
        'assumptions':{'type':'array','items':{'type':'string','minLength':1,'maxLength':600},'maxItems':32}},
    'required':['name','handles','code','reason','assumptions'],
    'description':'通用FreeCAD几何程序。App/Part/cad已提供，existing为现有零件Shape副本。'
                  '把新增实体写入parts字典，把修改后的宿主写入replacements字典（键须为existing原件名）。'
                  '支持拉伸、旋转、放样、扫掠及布尔操作，可表达局部腔体、带材和组合附件。'
                  'cad.wrap_collar(start,end,host_od,wall,ear_dir=...,ear_length=...,ear_height=...,ear_thickness=...,ear_bore=...,gap=...) 可直接生成绕管外壁同轴包覆的夹环/套筒（不穿入管内孔）；'
                  'cad.through_hole(existing[管件名],(x,z),diameter) 可直接沿横向Y轴钻穿管件双壁通孔。'
                  '全部坐标及尺寸用模型毫米；handles逐项引用本图证据，未知参数列入assumptions。'
                  'math可用，existing.keys()可查询当前零件标签。保留既有零件，修改通过replacements显式返回。'
                  '原生圆弧可用Part.Arc(起点,弧上中点,终点).toShape()，避免粗折线代替图示圆弧。'
                  '新增parts可返回多Solid组，工具按组内各Solid分别保存并逐件核验，不增加材料；views.parts可用该组原名选中全部组员。'
                  'replacements仍须单一有效实体，不得把原宿主切碎；fuse可能仍有多个Solid，组与单件的区别保留在STEP标签中。'
                  '仅有限几何语句，禁止import、文件、网络、反射、自定义函数和while。程序在CAD子进程中执行。'}

_ATTRIBUTES=set('Vector Matrix Rotation Placement Face Wire Shell Solid Arc ArcOfCircle Circle Ellipse BSplineCurve '
                'makeBox makeCylinder makeCone makeSphere makeTorus makeCircle makeLine makePolygon makeLoft '
                'makeCompound makeShell makeSolid makeFace '
                'solid_cylinder tube loft_solid loft_tube plate_xz cut fuse wrap_collar through_hole '
                'toShape extrude revolve makePipeShell cut fuse common multiFuse removeSplitter '
                'makeFillet makeChamfer copy translate rotate transformShape mirror reverse '
                'addGeometry buildFromPoles interpolate '
                'x y z X Y Z Length Area Volume Shape Faces Edges Wires Solids Vertexes Point '
                'CenterOfMass BoundBox XMin XMax YMin YMax ZMin ZMax XLength YLength ZLength '
                'dot cross normalize normalized multiply add sub distanceToPoint '
                'isValid isNull isClosed distToShape append extend items keys values get '
                'sin cos tan asin acos atan atan2 sqrt radians degrees pi hypot'.split())
_NODES=(ast.Module,ast.Expr,ast.Assign,ast.AugAssign,ast.For,ast.If,ast.Pass,
        ast.Name,ast.Load,ast.Store,ast.Constant,ast.List,ast.Tuple,ast.Dict,
        ast.Subscript,ast.Slice,ast.Attribute,ast.Call,ast.keyword,ast.BinOp,ast.UnaryOp,
        ast.Add,ast.Sub,ast.Mult,ast.Div,ast.FloorDiv,ast.Mod,ast.USub,ast.UAdd,
        ast.Compare,ast.Eq,ast.NotEq,ast.Lt,ast.LtE,ast.Gt,ast.GtE,ast.Is,ast.IsNot,ast.In,ast.NotIn,
        ast.BoolOp,ast.And,ast.Or,ast.Not,ast.IfExp)
_FUNCTIONS={'abs':abs,'min':min,'max':max,'sum':sum,'len':len,'float':float,'int':int,
            'str':str,'list':list,'tuple':tuple,'dict':dict,'zip':zip,'enumerate':enumerate}


def _range(*args):
    values=range(*args)
    if len(values)>512:
        raise ValueError('几何循环超过512次。')
    return values


def validate_program(code):
    tree=ast.parse(code,mode='exec')
    nodes=list(ast.walk(tree))
    if len(nodes)>6000:
        raise ValueError('几何程序过大，请拆成多个构造步骤。')
    for node in nodes:
        if not isinstance(node,_NODES):
            raise ValueError(f'几何程序不支持 {type(node).__name__}。')
        if isinstance(node,ast.Name) and node.id.startswith('_'):
            raise ValueError('几何程序禁止访问私有名称。')
        if isinstance(node,ast.Attribute) and node.attr not in _ATTRIBUTES:
            raise ValueError(f'几何程序不支持属性或操作 {node.attr}。')
        if isinstance(node,ast.Call):
            if isinstance(node.func,ast.Name) and node.func.id not in {*_FUNCTIONS,'range'}:
                raise ValueError(f'几何程序不支持函数 {node.func.id}。')
            if not isinstance(node.func,(ast.Name,ast.Attribute)):
                raise ValueError('几何程序禁止间接函数调用。')
        if isinstance(node,ast.Constant) and isinstance(node.value,float) and not math.isfinite(node.value):
            raise ValueError('几何参数须为有限数。')
    return compile(tree,'<model_cad_program>','exec')


def program_refs(proposal):
    return [*proposal['handles'],*(ref for view in proposal.get('views',[]) for ref in view['handles'])]


def resolve_programs(path, proposals, *, unit_scale=1, known=()):
    _,rows=drawing_snapshot(path)
    lookup=_references(rows)
    result=[]
    for proposal in proposals:
        validate_program(proposal['code'])
        validate_views(proposal.get('views',[]))
        selected=[row for ref in program_refs(proposal) for row in _select(lookup,ref,expand=True)]
        item=dict(proposal)
        item['tube_reading']=_tube_reading(selected,unit_scale,proposal,known)
        if proposal.get('views'):
            item['views']=[{**v,'mm_per_drawing_unit':unit_scale} for v in proposal['views']]
        item['source_refs']=[{'handle':r['handle'],'occurrence':r.get('occurrence',0),
                              'placement':r.get('insert_path',[])} for r in selected]
        item['assumptions']=[*proposal['assumptions'],
                             '通用CAD程序由模型依据所列图元解释，第三维及装配仍须独立核查。']
        if item['tube_reading']:
            item['assumptions'].append('所引图元呈等距双壁带，已按 reads_as='
                                       + item['tube_reading']['chosen'] + ' 判读。')
        result.append(item)
    return result


def _tube_reading(selected, unit_scale, proposal, known=()):
    """Guard the tube-versus-plate decision before the program runs."""
    from frame_tube_reading import require_reading
    skip=('CENTER','CENTRE','AXIS','ISO04','中心','中线','轴线','軸線','DIM')
    edges=[]
    for row in selected:
        style=' '.join(str(row.get(key,'')) for key in ('type','layer','effective_layer','linetype','effective_linetype')).upper()
        if row.get('type') not in ('LINE','ARC','LWPOLYLINE','POLYLINE') or any(tag in style for tag in skip):
            continue
        try:
            found=_to_edges(row)
        except (ValueError,KeyError,TypeError):
            continue
        for edge in found:
            edges.append({key:([value*unit_scale for value in point] if isinstance(point,(list,tuple)) else point)
                          for key,point in {**edge,'handle':row['handle']}.items()})
    return require_reading(proposal,edges,thickness_mm=None,holes=0,known=known)


def execute_programs(parts, programs):
    import FreeCAD as App
    import Part
    import cad_kernel as cad

    result=list(parts)
    for index,program in enumerate(programs,1):
        compiled=validate_program(program['code'])
        existing={name:shape.copy() for name,shape in result}
        namespace={'__builtins__':{},**_FUNCTIONS,'range':_range,'App':App,'Part':Part,'cad':cad,
                   'math':math,'existing':existing,'parts':{},'replacements':{}}
        try:
            exec(compiled,namespace)
        except Exception as exc:
            raise ValueError(f'CAD程序 {program["name"]} 执行失败：{type(exc).__name__}: {exc}；'
                             f'现有零件标签：{list(existing)}') from exc
        additions=namespace['parts'];replacements=namespace['replacements']
        if not isinstance(additions,dict) or not isinstance(replacements,dict) or len(additions)>24:
            raise ValueError('CAD程序须返回parts/replacements字典，新增实体不超过24件。')
        if not additions and not replacements:
            raise ValueError('CAD程序没有返回任何新增或修改实体。')
        if not set(replacements)<=set(existing):
            raise ValueError('replacements须使用existing中实际存在的原件名。')
        for name,shape in [*additions.items(),*replacements.items()]:
            if (not isinstance(name,str) or not name or not isinstance(shape,Part.Shape)
                    or shape.isNull() or not shape.isValid() or not shape.Solids
                    or not math.isfinite(shape.Volume) or shape.Volume<=0):
                raise ValueError(f'CAD程序 {program["name"]} 的实体 {name!r} 无效。')
            if name in replacements and len(shape.Solids)!=1:
                raise ValueError(f'CAD程序 {program["name"]} 的输出 {name!r} 有 {len(shape.Solids)} 个未连通实体。'
                                 '替换原宿主须为一个实体，不能把宿主切碎。请自行核对连接或通过parts新增独立件。'
                                 '禁止为凑连通虚构材料。')
        if sum(len(shape.Solids) for shape in additions.values())>24:
            raise ValueError('一个CAD程序新增的独立实体不能超过24个。')
        result=[(name,replacements.get(name,shape)) for name,shape in result]
        for name,shape in additions.items():
            if len(shape.Solids)==1:
                result.append((f'Drawing program {index} {name}',shape))
            else:
                for ordinal,solid in enumerate(shape.Solids,1):
                    if not solid.isValid() or solid.Volume<=0:
                        raise ValueError(f'CAD程序组 {name} 的第 {ordinal} 个实体无效。')
                    result.append((f'Drawing program {index} {name} / solid {ordinal}',solid))
    return result


def audit_programs(programs, objects, *, dxf=None):
    """Measure reopened STEP outputs without treating model-authored code as source proof."""
    from frame_profile_extrusions_cad import _profile_interference
    solids=[(obj.Label,solid) for obj in objects for solid in obj.Shape.Solids]
    checks=[]
    for index,program in enumerate(programs,1):
        prefix=f'Drawing program {index} '
        matches=[(j,label,solid) for j,(label,solid) in enumerate(solids) if label.startswith(prefix)]
        checks.append({'id':f'program-{index}','label':program['name'],
            'handles':program['handles'],'source_refs':program.get('source_refs',[]),
            'status':'unresolved',
            'reason':'实际STEP实体已回读。程序与所引图元、厚度、装配及全部细节仍须通过原图投影独立核查。',
            'measured':{'outputs':[{'name':label,'volume_mm3':round(solid.Volume,5),
                'valid':solid.isValid()} for _,label,solid in matches]},
            'assumptions':program.get('assumptions',[])})
        for j,label,solid in matches:
            check={'id':f'program-{index}-{j}','label':label,
                   'handles':program['handles']}
            checks.append(_profile_interference(check,j,solids))
        if dxf is not None and program.get('views'):
            from frame_program_views import audit_views
            checks.extend(audit_views(dxf,program,index,objects))
    return checks
