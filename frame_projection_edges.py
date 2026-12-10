"""Visible, assembly-level orthographic edges from the STEP geometry reopened by the caller."""
import math
from types import SimpleNamespace


def _visible(shape, direction):
    import TechDraw

    groups = TechDraw.projectEx(shape, direction)
    # OCCT's visible G0 and outline groups include sharp cuts and apparent
    # contours. G1/CN seams, isoparametrics and all hidden groups are excluded.
    return [(kind, edge) for index, kind in ((0, "sharp"), (3, "outline"))
            if not groups[index].isNull() for edge in groups[index].Edges if edge.Length > 1e-5]


def _in_box(box, point, tolerance):
    return (box.XMin-tolerance <= point.x <= box.XMax+tolerance and
            box.YMin-tolerance <= point.y <= box.YMax+tolerance)


def _owners(witnesses, candidates):
    import Part

    # The assembly HLR may trim an isolated edge at an occluder. Query its
    # interior so that a crossing at a single endpoint cannot claim ownership.
    matches = []
    tolerance = .025
    vertices = [Part.Vertex(p) for p in witnesses]
    for label, curves in candidates:
        if all(any(_in_box(box, p, tolerance) and edge.distToShape(v)[0] <= tolerance
                   for box, edge in curves) for p, v in zip(witnesses, vertices)):
            matches.append(label)
    return matches


def _world_trace(points,observer_y):
    # For projectEx((0,±1,0)) native horizontal is ±Z and vertical is X.
    return [[round(p.y,6),round(observer_y*p.x,6)] for p in points]


def project_plane_edges(objects, origin, horizontal, vertical, sampling_mm):
    """Project in a registered orthonormal plane, looking along its signed normal."""
    import FreeCAD as App

    zero=App.Vector(*origin)
    u,v=App.Vector(*horizontal),App.Vector(*vertical)
    if not all(math.isclose(axis.Length,1.,abs_tol=1e-8) for axis in (u,v)) or abs(u.dot(v))>1e-8:
        raise ValueError("回投平面需要两个相互垂直的单位轴。")
    # Map the plane to XZ with a proper rigid transform. A negative canonical Y
    # is the side of the observer, corresponding to u cross v in world coordinates.
    n=v.cross(u)
    matrix=App.Matrix(u.x,u.y,u.z,-u.dot(zero),n.x,n.y,n.z,-n.dot(zero),
                      v.x,v.y,v.z,-v.dot(zero),0.,0.,0.,1.)
    placed=[]
    for obj in objects:
        shape=obj.Shape.copy()
        shape.transformShape(matrix)
        placed.append(SimpleNamespace(Shape=shape,Label=obj.Label))
    return project_side_edges(placed,sampling_mm)


def project_side_edges(objects, sampling_mm, *, observer_y=-1, isolated=None):
    """Return visible projected polylines in world X/Z mm and a list of limitations.

    The observer is on the specified Y side. A row's parts are candidates for
    its visible stroke; coincident outlines do not prove multiple physical parts.
    """
    import FreeCAD as App
    import Part

    if observer_y not in (-1,1) or not math.isfinite(sampling_mm) or sampling_mm<=0:
        raise ValueError("侧视观察方向应取 +Y 或 -Y，采样间距应为正的毫米数。")
    parts = [(obj.Label, obj.Shape) for obj in objects if obj.Shape.Solids]
    if not parts:
        return [], ["STEP 中没有可回投的实体。"]
    if len(parts)>160 or sum(len(shape.Faces) for _,shape in parts)>5000:
        return [], ["本次装配超过精确消隐的实体或面数上限，侧视回投未计算。"]
    direction = App.Vector(0,observer_y,0)
    combined = Part.makeCompound([shape for _,shape in parts]) if len(parts)>1 else parts[0][1]
    try:
        visible = _visible(combined,direction)
    except (Part.OCCError,RuntimeError,ValueError) as exc:
        return [], [f"STEP 正交消隐未完成：{exc}"]

    # Uniform arc-length samples keep the input to the drawing comparison
    # bounded. A minimum of 17 per curved edge also protects small circles.
    counts = [max(2 if edge.Curve.TypeId=="Part::GeomLine" else 17,
                  math.ceil(edge.Length/sampling_mm)+1) for _,edge in visible]
    if sum(counts)>350000 or len(visible)>16000:
        return [], ["精确可见边超出回投采样上限，未对其判差。"]
    candidates = []
    limitations = []
    if len(parts)>1:
        remaining=350000
        for label,shape in parts:
            try:
                edges = _visible(shape,direction)
                candidates.append((label,[(edge.BoundBox,edge) for _,edge in edges]))
                if isolated is not None:
                    counts_part=[max(2 if e.Curve.TypeId=="Part::GeomLine" else 17,
                                     math.ceil(e.Length/sampling_mm)+1) for _,e in edges]
                    cost=sum(counts_part)
                    if edges and cost<=remaining:
                        traces=[_world_trace(e.discretize(Number=n),observer_y) for (_,e),n in zip(edges,counts_part)]
                        isolated.append((label,traces))
                        remaining-=cost
                    elif cost>remaining:
                        limitations.append(f"{label} 超出分件回投的附加采样额度。")
            except (Part.OCCError,RuntimeError,ValueError):
                limitations.append(f"{label} 的投影未能独立定位，重叠位置须按装配复核。")
    rows=[]
    for index,((kind,edge),count) in enumerate(zip(visible,counts),1):
        try:
            points = edge.discretize(Number=count)
            samples = edge.discretize(Number=7)
            witnesses = [samples[i] for i in (1,3,5)]
            owners = [parts[0][0]] if len(parts)==1 else _owners(witnesses,candidates)
        except (Part.OCCError,RuntimeError,ValueError,IndexError) as exc:
            # Missing geometry would invalidate a source-only verdict. Report
            # an unavailable projection instead of leaving gaps in its silhouette.
            return [], [f"可见边 {index} 未能完整取样：{exc}"]
        projected = _world_trace(points,observer_y)
        if len(projected)<2 or all(p==projected[0] for p in projected):
            continue
        rows.append({"id":f"step-side-{index}", "kind":kind,"parts":owners,
                     "part":" / ".join(owners) if owners else "装配可见边",
                     "points":projected})
    return rows,limitations
