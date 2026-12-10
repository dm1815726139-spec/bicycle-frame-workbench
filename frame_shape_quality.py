"""Bounded numerical B-rep repair without changing design geometry."""
def boolean_ready(shape):
    repaired=shape.copy()
    # OCC loft p-curves can need 1 micrometre of representation tolerance.
    # This does not move surfaces/vertices or relax assembly gap checks.
    repaired.fixTolerance(.001)
    try:
        repaired.check(True)
    except Exception as first_exc:
        # Grazing boolean intersections (e.g., tube-to-dropout cuts) can leave sub-micron
        # edges that trip BOPAlgo TooSmallEdge/SelfIntersect even on a valid solid.
        fixed=shape.copy()
        try:
            fixed.fix(1e-3,1e-3,1e-3)
            fixed.check(True)
            if fixed.isValid() and len(fixed.Solids)==len(shape.Solids) and abs(fixed.Volume-shape.Volume)<=max(1e-4,abs(shape.Volume)*1e-6):
                return fixed
        except Exception:
            pass
        raise ValueError('实体未通过曲面布尔有效性检查：'+str(first_exc)[:600]) from first_exc
    if abs(repaired.Volume-shape.Volume)>max(1e-8,abs(shape.Volume)*1e-10):
        raise ValueError('曲面数值修复改变了材料体积，拒绝继续。')
    if any((a.Point-b.Point).Length>1e-8 for a,b in zip(shape.Vertexes,repaired.Vertexes)):
        raise ValueError('曲面数值修复改变了原顶点，拒绝继续。')
    return repaired
