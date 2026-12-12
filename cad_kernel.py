"""Frame geometry in millimetres, using the Part module of FreeCAD / OCCT.

X and Z span the drawing's side elevation. Y is the transverse axis.
Part functions return actual boundary-representation shapes. An assembly is a
sequence of (name, shape) pairs, so welded members can still be inspected alone.
"""
from __future__ import annotations

import json
import hashlib
import math
import os
import tempfile
from pathlib import Path

import FreeCAD as App
import Import
import MeshPart
import Part


def _vec(point):
    return App.Vector(*point) if not isinstance(point, App.Vector) else point


def _unit(vector):
    if vector.Length < 1e-8:
        raise ValueError("Two adjacent stations coincide, or the section axes are degenerate.")
    return vector / vector.Length


def solid_cylinder(start, end, diameter):
    """Cylinder between the two face centres. Use a solid helper for a fishmouth cut."""
    a, b = _vec(start), _vec(end)
    direction = b - a
    if not math.isfinite(diameter) or diameter <= 0:
        raise ValueError("Cylinder diameter must be positive.")
    return Part.makeCylinder(diameter / 2, direction.Length, a, _unit(direction))


def tube(start, end, od, wall):
    """Hollow round tube, concentric bore and open ends."""
    if not (0 < 2 * wall < od):
        raise ValueError(f"Invalid wall {wall} for tube diameter {od}.")
    return cut(solid_cylinder(start, end, od), solid_cylinder(start, end, od - 2 * wall))


def wrap_collar(start, end, host_od, wall, ear_dir=None, ear_length=0., ear_height=0.,
                ear_thickness=0., ear_bore=0., gap=0.):
    """Build a coaxial hollow sleeve wrapping outside a host tube, with optional external ears.

    Never penetrates inside host_od, preventing bore-clipping on seat tubes, head tubes, or BBs.
    """
    p0, p1 = _vec(start), _vec(end)
    axis_vec = p1 - p0
    length = axis_vec.Length
    if length < 1e-4 or host_od <= 0 or wall <= 0:
        raise ValueError("wrap_collar requires positive length, host_od, and wall")
    axis = axis_vec / length
    mid = (p0 + p1) * 0.5
    outer_od = float(host_od) + 2.0 * float(wall)
    sleeve = cut(solid_cylinder(p0, p1, outer_od), solid_cylinder(p0 - axis * 2.0, p1 + axis * 2.0, float(host_od)))
    if ear_dir is None or ear_length <= 0 or ear_thickness <= 0:
        return sleeve
    radial = _vec(ear_dir)
    radial = radial - axis * radial.dot(axis)
    if radial.Length < 1e-6:
        raise ValueError("wrap_collar ear_dir must not be parallel to the tube axis")
    radial = radial / radial.Length
    lateral = axis.cross(radial)
    lateral = lateral / lateral.Length
    r_inner = float(host_od) * 0.5
    h_ear = float(ear_height) if ear_height > 0 else length
    r_tip = h_ear * 0.5
    # Center of the rounded semicircular ear tip (and bolt bore)
    bore_dist = r_inner + float(wall) + max(0.0, float(ear_length) - r_tip)
    root_offset = r_inner + float(wall) * 0.35
    straight_len = max(1.0, bore_dist - root_offset)
    # Build ear in local frame (radial=X, lateral=Y, axis=Z) with rounded semicircular tip
    box = Part.makeBox(straight_len, float(ear_thickness), h_ear)
    box.translate(App.Vector(root_offset, -float(ear_thickness) * 0.5, -r_tip))
    tip_cyl = Part.makeCylinder(
        r_tip, float(ear_thickness),
        App.Vector(bore_dist, -float(ear_thickness) * 0.5, 0.0),
        App.Vector(0.0, 1.0, 0.0),
    )
    local_ear = fuse(box, tip_cyl)
    mat = App.Matrix()
    mat.A11, mat.A21, mat.A31 = radial.x, radial.y, radial.z
    mat.A12, mat.A22, mat.A32 = lateral.x, lateral.y, lateral.z
    mat.A13, mat.A23, mat.A33 = axis.x, axis.y, axis.z
    mat.A14, mat.A24, mat.A34 = mid.x, mid.y, mid.z
    ear = local_ear.transformGeometry(mat)
    body = fuse(sleeve, ear)
    body = cut(body, solid_cylinder(p0 - axis * 5.0, p1 + axis * 5.0, float(host_od)))
    if gap > 0:
        slot_len = bore_dist + r_tip - r_inner + 4.0
        slot = Part.makeBox(slot_len, float(gap), max(length, h_ear) + 4.0)
        slot.translate(App.Vector(r_inner - 1.0, -float(gap) * 0.5, -max(length, h_ear) * 0.5 - 2.0))
        body = cut(body, slot.transformGeometry(mat))
    if ear_bore > 0:
        bore_center = mid + radial * bore_dist
        span = max(float(ear_thickness), outer_od) + 4.0
        bolt = solid_cylinder(bore_center - lateral * (span * 0.5), bore_center + lateral * (span * 0.5), float(ear_bore))
        body = cut(body, bolt)
    return body


def through_hole(shape, center, diameter, axis=(0., 1., 0.)):
    """Drill a clean through-hole completely through a tube/part along `axis` (default Y).

    `center` may be a 2-tuple (x, z) in the side-view plane or a 3D (x, y, z) point.
    """
    d = float(diameter)
    if not math.isfinite(d) or d <= 0:
        raise ValueError("through_hole diameter must be positive")
    if len(center) == 2:
        c = App.Vector(float(center[0]), 0.0, float(center[1]))
    else:
        c = _vec(center)
    u = _unit(_vec(axis))
    bb = shape.BoundBox
    span = max(bb.XLength, bb.YLength, bb.ZLength, 20.0) + 40.0
    # Center the cutter along the part's center projection on `axis` so it always clears both walls
    mid = App.Vector((bb.XMin + bb.XMax) * 0.5, (bb.YMin + bb.YMax) * 0.5, (bb.ZMin + bb.ZMax) * 0.5)
    c_shifted = c + u * (mid - c).dot(u)
    cutter = solid_cylinder(c_shifted - u * (span * 0.5), c_shifted + u * (span * 0.5), d)
    result = cut(shape, cutter)
    if result.isNull() or not result.isValid() or len(result.Solids) != len(shape.Solids):
        raise ValueError("贯穿通孔导致实体失效或切断管件，请核对孔径与位置。")
    if shape.Volume - result.Volume < 1e-4:
        raise ValueError("贯穿通孔未切到宿主实体，请核对孔心坐标与方向。")
    return result


def _repaired(shape, label):
    """Bounded numerical repair: fix micro tolerances without moving surfaces or vertices."""
    from frame_shape_quality import boolean_ready
    return boolean_ready(shape)


def _boolean(operation, first, second, label):
    """Run one OCC boolean; retry once on operand tolerance damage, never on design error."""
    try:
        return operation(first, second)
    except Exception as first_error:
        try:
            return operation(_repaired(first, label), _repaired(second, label))
        except Exception as second_error:
            raise ValueError(f"{label} 布尔运算失败：{first_error}；数值修复后仍失败：{second_error}") from second_error


def cut(shape, *cutters):
    """Subtract cutters in order. Never silently return the original shape on failure."""
    result = shape
    for cutter in cutters:
        result = _boolean(lambda a, b: a.cut(b), result, cutter, "切除")
        if result.isNull() or not result.Solids:
            raise ValueError("Boolean cut removed all material.")
    return result


def fuse(*shapes):
    """Union of actual material. Disconnected islands remain separate solids."""
    if not shapes:
        raise ValueError("Nothing to fuse.")
    if len(shapes) == 1:
        return shapes[0]
    combined = _boolean(lambda a, b: a.multiFuse(list(b[1:])), shapes[0], shapes, "并集")
    return combined.removeSplitter()


def _section(center, tangent, width, height, reference):
    normal = _unit(tangent)
    horizontal = reference - normal * reference.dot(normal)
    if horizontal.Length < 1e-7:
        raise ValueError("Section reference is parallel to a station tangent. Choose a transverse vector.")
    horizontal = _unit(horizontal)
    vertical = normal.cross(horizontal)
    if not all(math.isfinite(d) and d > 0 for d in (width, height)):
        raise ValueError("Both profile diameters must be finite and positive.")
    # Four edges with corresponding start points keep the loft aligned even if
    # the section changes from a wide oval to a tall one through a round station.
    origin = App.Vector()
    if abs(width - height) < 1e-8:
        curve = Part.Circle(origin, App.Vector(0, 0, 1), width / 2)
        offset = 0
    elif width > height:
        curve = Part.Ellipse(origin, width / 2, height / 2)
        offset = 0
    else:
        curve = Part.Ellipse(App.Vector(0, height / 2, 0), App.Vector(-width / 2, 0, 0), origin)
        offset = -math.pi / 2
    edges = [curve.toShape(offset + j * math.pi / 2, offset + (j + 1) * math.pi / 2)
             for j in range(4)]
    wire = Part.Wire(edges)
    wire.Placement = App.Placement(center, App.Rotation(horizontal, vertical, normal, "ZXY"))
    return wire


def _station_geometry(stations):
    data = [(_vec(p), float(w), float(h)) for p, w, h in stations]
    if len(data) < 2:
        raise ValueError("A loft needs at least two stations.")
    directions = [_unit(b[0] - a[0]) for a, b in zip(data, data[1:])]
    tangents = [directions[0]]
    tangents.extend(_unit(a + b) for a, b in zip(directions, directions[1:]))
    tangents.append(directions[-1])
    return [(center, direction, w, h) for (center, w, h), direction in zip(data, tangents)]


def loft_solid(stations, reference=(0, 1, 0), ruled=False):
    """Smooth or ruled loft through round/oval station sections (point, width, height)."""
    ref = _unit(_vec(reference))
    wires = [_section(p, t, w, h, ref) for p, t, w, h in _station_geometry(stations)]
    return Part.makeLoft(wires, True, bool(ruled), False, 3)


def loft_tube(stations, wall, reference=(0, 1, 0), ruled=False):
    """Hollow changing-section member. Wall is subtracted at both section axes.

    This is a pair of concentric ellipse lofts, not a normal offset on a freeform wall.
    """
    data = list(stations)
    if not data or not all(0 < 2 * wall < min(w, h) for _, w, h in data):
        raise ValueError("Tube wall closes one of its loft profiles.")
    inner_stations = [(p, w - 2 * wall, h - 2 * wall) for p, w, h in data]
    return cut(loft_solid(data, reference, ruled), loft_solid(inner_stations, reference, ruled))


def plate_xz(outline, y0, thickness, holes=()):
    """Extrude an XZ outline along +Y and drill holes (x, z, diameter) through it."""
    if not math.isfinite(thickness) or thickness <= 0:
        raise ValueError("Plate thickness must be finite and positive.")
    points = [App.Vector(x, y0, z) for x, z in outline]
    if len(points) < 3:
        raise ValueError("A plate needs at least three outline vertices.")
    if (points[-1] - points[0]).Length > 1e-8:
        points.append(points[0])
    face = Part.Face(Part.makePolygon(points))
    shape = face.extrude(App.Vector(0, thickness, 0))
    for x, z, diameter in holes:
        shape = cut(shape, solid_cylinder((x, y0 - 1, z), (x, y0 + thickness + 1, z), diameter))
    return shape


def _box(shape):
    box = shape.optimalBoundingBox(False)
    return [round(x, 4) for x in (box.XMin, box.YMin, box.ZMin, box.XMax, box.YMax, box.ZMax)]


def _write_json(path, data):
    with path.open("w", encoding="utf-8") as file:
        json.dump(data, file, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _adaptive_volume(shape, path):
    # FreeCAD's default Volume uses non-adaptive integration. STEP can change a
    # trimmed spline face's parameterization without altering the physical part.
    from OCC.Core.BRep import BRep_Builder
    from OCC.Core.BRepGProp import brepgprop
    from OCC.Core.BRepTools import breptools
    from OCC.Core.GProp import GProp_GProps
    from OCC.Core.TopoDS import TopoDS_Shape
    shape.exportBrep(str(path))
    native = TopoDS_Shape()
    if not breptools.Read(native, str(path), BRep_Builder()):
        raise ValueError("Failed to reload exact B-Rep for adaptive volume integration.")
    properties = GProp_GProps()
    brepgprop.VolumeProperties(native, properties, 1e-8, True)
    return properties.Mass()


PREVIEW_LINEAR_MM = 0.1
PREVIEW_ANGLE_RAD = 0.15


def _mesh_part(name, shape, deflection, angular_deflection):
    mesh = MeshPart.meshFromShape(Shape=shape, LinearDeflection=float(deflection),
                                  AngularDeflection=float(angular_deflection), Relative=False)
    vertices, faces = mesh.Topology
    if not vertices or not faces:
        raise ValueError(f"Tessellation failed: {name}")
    return {"name": name,
            "vertices": [[round(v.x, 4), round(v.y, 4), round(v.z, 4)] for v in vertices],
            "faces": [list(face) for face in faces]}


def mesh_parts(parts, deflection=PREVIEW_LINEAR_MM, angular_deflection=PREVIEW_ANGLE_RAD):
    """Tessellate a named B-Rep assembly in memory, preserving part order and units."""
    meshes = [_mesh_part(name, shape, deflection, angular_deflection) for name, shape in parts]
    return {"unit": "mm", "parts": meshes}


def export_model(parts, output_dir, deflection=PREVIEW_LINEAR_MM, angular_deflection=PREVIEW_ANGLE_RAD):
    """Validate B-Reps, write named STEP parts, tessellate preview, then read back STEP.

    The validation reports the sum of component volumes. Touching or overlapping
    assembly members are not fused when calculating that sum.
    """
    parts = list(parts)
    if not parts or len(set(name for name, _ in parts)) != len(parts):
        raise ValueError("An assembly needs uniquely named parts.")
    out = Path(output_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out) as tmp:
        folder = Path(tmp)
        step = folder / "frame.step"
        document = App.newDocument("FrameStepExport")
        meshes, items = [], []
        try:
            objects = []
            for index, (name, shape) in enumerate(parts):
                if shape.isNull() or not shape.Solids or not shape.isValid() or shape.Volume <= 0:
                    raise ValueError(f"Invalid solid in assembly: {name}")
                if len(shape.Shells) != sum(len(s.Shells) for s in shape.Solids):
                    raise ValueError(f"Unbound shell found in {name}")
                obj = document.addObject("Part::Feature", f"Member{index + 1:03}")
                obj.Label = name
                obj.Shape = shape
                objects.append(obj)
                mesh = _mesh_part(name, shape, deflection, angular_deflection)
                meshes.append(mesh)
                items.append({"name": name, "valid": True, "solids": len(shape.Solids),
                              "volume_mm3": shape.Volume, "bbox_mm": _box(shape),
                              "triangles": len(mesh["faces"])})
            document.recompute()
            Import.export(objects, str(step))
        finally:
            App.closeDocument(document.Name)
        loaded = Part.read(str(step))
        expected_volume = sum(row["volume_mm3"] for row in items)
        solid_count = sum(row["solids"] for row in items)
        if loaded.isNull() or not loaded.isValid() or len(loaded.Solids) != solid_count:
            raise ValueError("Exported STEP did not reproduce a valid assembly of the expected solid count.")
        method = "FreeCAD default surface integration"
        error = abs(loaded.Volume - expected_volume)
        if error > max(0.01, 1e-5 * expected_volume):
            method = "OCCT adaptive surface integration, relative tolerance 1e-8"
            for (_, shape), row in zip(parts, items):
                row["volume_mm3"] = _adaptive_volume(shape, folder / "integration.brep")
            expected_volume = sum(row["volume_mm3"] for row in items)
            error = abs(_adaptive_volume(loaded, folder / "integration.brep") - expected_volume)
        if error > max(0.01, 1e-5 * expected_volume):
            raise ValueError(f"Exported STEP volume discrepancy: {error:g} mm³.")
        report = {"kernel": f"FreeCAD {'.'.join(App.Version()[:3])} / Open CASCADE {Part.OCC_VERSION}",
                  "unit": "mm", "part_count": len(parts), "solid_count": solid_count,
                  "component_volume_sum_mm3": expected_volume, "volume_method": method, "parts": items,
                  "preview_linear_deflection_mm": deflection, "preview_angular_deflection_rad": angular_deflection,
                  "preview_step_sha256": hashlib.sha256(step.read_bytes()).hexdigest(),
                  "step_readback": {"valid": True, "solids": len(loaded.Solids),
                                    "bbox_mm": _box(loaded), "absolute_volume_difference_mm3": error}}
        _write_json(folder / "mesh.json", {"unit": "mm", "parts": meshes})
        _write_json(folder / "validation.json", report)
        for name in ("frame.step", "mesh.json", "validation.json"):
            os.replace(folder / name, out / name)
    return report


def refresh_view_mesh(directory, deflection=PREVIEW_LINEAR_MM, angular_deflection=PREVIEW_ANGLE_RAD):
    """Re-tessellate an existing workbench STEP without rebuilding or replacing its CAD geometry."""
    from build import model_lock
    import shutil

    out = Path(directory).resolve(strict=True)
    step = out / "frame.step"
    if not step.is_file():
        raise FileNotFoundError(step)
    with model_lock(out), tempfile.TemporaryDirectory(dir=out) as tmp:
        folder = Path(tmp)
        report = json.loads((out / "validation.json").read_text(encoding="utf-8-sig"))
        expected = [part["name"] for part in report["parts"]]
        if len(set(expected)) != len(expected) or not expected:
            raise ValueError("Missing unique part labels in saved validation report.")
        step_digest = hashlib.sha256(step.read_bytes()).hexdigest()
        doc = App.newDocument("FrameRetessellation")
        try:
            Import.insert(str(step), doc.Name)
            objects = [o for o in doc.Objects if o.TypeId == "Part::Feature" and not o.Shape.isNull()]
            shapes = {o.Label: o.Shape for o in objects}
            if len(objects) != len(shapes) or set(shapes) != set(expected):
                raise ValueError("STEP labels differ from the saved assembly; refusing to relabel parts.")
            data = mesh_parts(((name, shapes[name]) for name in expected), deflection, angular_deflection)
        finally:
            App.closeDocument(doc.Name)
        before = sum(row["triangles"] for row in report["parts"])
        for row, part in zip(report["parts"], data["parts"]):
            row["triangles"] = len(part["faces"])
        report.update(preview_linear_deflection_mm=deflection, preview_angular_deflection_rad=angular_deflection,
                      preview_step_sha256=step_digest)
        _write_json(folder / "mesh.json", data)
        _write_json(folder / "validation.json", report)
        if hashlib.sha256(step.read_bytes()).hexdigest() != step_digest:
            raise RuntimeError("STEP changed during tessellation.")
        shutil.copyfile(out / "mesh.json", folder / "old_mesh.json")
        os.replace(folder / "mesh.json", out / "mesh.json")
        try:
            os.replace(folder / "validation.json", out / "validation.json")
        except OSError:
            os.replace(folder / "old_mesh.json", out / "mesh.json")
            raise
        return before, sum(row["triangles"] for row in report["parts"])


if __name__ == "__main__":
    import argparse
    cli = argparse.ArgumentParser(description="Refresh the display mesh from a validated frame STEP.")
    cli.add_argument("directories", nargs="+", type=Path, help="Model output directories containing frame.step")
    options = cli.parse_args()
    for directory in options.directories:
        old, new = refresh_view_mesh(directory)
        print(f"{directory.name}: {old} -> {new} triangles", flush=True)
