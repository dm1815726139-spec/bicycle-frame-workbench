"""Build FRS-SWK-160450 from the drawing's own dimensions, headlessly."""
import math
import sys
import traceback
from pathlib import Path

ROOT = Path(r"D:\apps\frame-kimi")
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "desktop" / "ezdxf-1.4.4.zip"))

import FreeCAD as App
import Part
import cad_kernel as cad

OUT = Path(r"D:\apps\frame-kimi\outputs\FRS-SWK-160450")
OUT.mkdir(parents=True, exist_ok=True)

BB = (12064.312, -1287.937)
HEAD_BOTTOM = (12334.291, -1072.646)
HEAD_TOP = (12303.509, -988.074)
SEAT_TOP = (11973.677, -1038.919)
REAR_AXLE = (11765.816, -1317.937)
DOWN_CENTER = (12585.343, -1526.75)


def local(point, y=0.0):
    return App.Vector(point[0] - BB[0], y, point[1] - BB[1])


def unit2(a, b):
    dx, dz = b[0] - a[0], b[1] - a[1]
    n = math.hypot(dx, dz)
    return dx / n, dz / n


def polar(cx, cz, r, a):
    return (cx + r * math.cos(a), cz + r * math.sin(a))


def arc_stations(p0, p1, radius, bulge, count=12):
    """Sample a circular arc between two drawing-plane points."""
    mx, mz = (p0[0] + p1[0]) / 2, (p0[1] + p1[1]) / 2
    dx, dz = p1[0] - p0[0], p1[1] - p0[1]
    chord = math.hypot(dx, dz)
    if chord <= 1e-9 or chord > 2 * radius:
        raise ValueError("arc chord outside radius")
    h = math.sqrt(max(radius ** 2 - (chord / 2) ** 2, 0.0))
    nx, nz = -dz / chord, dx / chord
    cx, cz = mx + nx * h * bulge, mz + nz * h * bulge
    a0 = math.atan2(p0[1] - cz, p0[0] - cx)
    a1 = math.atan2(p1[1] - cz, p1[0] - cx)
    sweep = (a1 - a0) % (2 * math.pi)
    if sweep > math.pi:
        sweep -= 2 * math.pi
    return [polar(cx, cz, radius, a0 + sweep * i / (count - 1)) for i in range(count)]


def stations(points, width, height):
    return [(local(p), width, height) for p in points]


# ---- member geometry, from the drawing's annotations -----------------------
head_dir = unit2(HEAD_BOTTOM, HEAD_TOP)
head_len = 90.0
head_bottom = App.Vector(HEAD_BOTTOM[0] - BB[0], 0, HEAD_BOTTOM[1] - BB[1])
head_top = App.Vector(head_bottom.x + head_dir[0] * head_len, 0, head_bottom.z + head_dir[1] * head_len)

seat_dir = unit2(BB, SEAT_TOP)
seat_len = 265.0
seat_top = App.Vector(seat_dir[0] * seat_len, 0, seat_dir[1] * seat_len)

# down tube: R566.016 arc, head-tube mid to the bottom bracket
head_mid = (BB[0] + head_bottom.x + head_dir[0] * head_len * .42,
            BB[1] + head_bottom.z + head_dir[1] * head_len * .42)
cx, cz = DOWN_CENTER
to_bb = (BB[0] - cx, BB[1] - cz)
n = math.hypot(*to_bb)
down_end = (cx + 566.016 * to_bb[0] / n, cz + 566.016 * to_bb[1] / n)
down_points = arc_stations(head_mid, down_end, 566.016, -1.0, 14)

# top tube: R300 arc from the seat tube to the middle of the down tube
seat_point = (BB[0] + seat_dir[0] * 163.0, BB[1] + seat_dir[1] * 163.0)
down_mid = down_points[len(down_points) // 2]
top_points = arc_stations(seat_point, down_mid, 300.0, 1.0, 12)

# stays
axle = (REAR_AXLE[0], REAR_AXLE[1])
seat_low = (BB[0] + seat_dir[0] * 60.0, BB[1] + seat_dir[1] * 60.0)

bb_v = local(BB)
parts = []
notes = []


def add(name, builder):
    try:
        shape = builder()
        if shape is None or shape.isNull() or not shape.Solids or shape.Volume <= 0:
            raise ValueError("empty shape")
        parts.append((name, shape))
        print(f"  OK   {name:<26} solids={len(shape.Solids)} vol={shape.Volume:9.1f}")
        return shape
    except Exception as exc:
        notes.append(f"{name}: {type(exc).__name__}: {exc}")
        print(f"  FAIL {name:<26} {type(exc).__name__}: {exc}")
        return None


print("building members")
head = add("Head tube", lambda: cad.tube(head_bottom, head_top, 34.0, 2.0))
bb_shell = add("Bottom bracket", lambda: cad.tube(
    App.Vector(0, -32.5, 0), App.Vector(0, 32.5, 0), 47.0, 2.0))
seat = add("Seat tube", lambda: cad.tube(App.Vector(0, 0, 0), seat_top, 28.6, 1.4))
down = add("Down tube OVAL65x35", lambda: cad.loft_tube(stations(down_points, 35.0, 65.0), 1.4))
top = add("Top tube OVAL44x32", lambda: cad.loft_tube(stations(top_points, 32.0, 44.0), 1.4))

for sign, label in ((1, "L"), (-1, "R")):
    add(f"Chainstay {label}", lambda s=sign: cad.tube(
        App.Vector(axle[0] - BB[0], s * 52.0, axle[1] - BB[1]),
        App.Vector(0, s * 9.0, 0), 21.0, 1.0))
    add(f"Seatstay {label}", lambda s=sign: cad.tube(
        App.Vector(axle[0] - BB[0], s * 52.0, axle[1] - BB[1]),
        App.Vector(seat_low[0] - BB[0], s * 8.0, seat_low[1] - BB[1]), 21.0, 1.0))


def dropout(y):
    local_ax = App.Vector(axle[0] - BB[0], 0, axle[1] - BB[1])
    r = 4.1
    outline = [(local_ax.x - 2.0 * r, local_ax.z - 2.6 * r), (local_ax.x + 2.4 * r, local_ax.z - 3.0 * r),
               (local_ax.x + 6.0 * r, local_ax.z - 0.8 * r), (local_ax.x + 6.0 * r, local_ax.z + 2.2 * r),
               (local_ax.x + 1.2 * r, local_ax.z + 3.2 * r), (local_ax.x - 2.0 * r, local_ax.z + 2.6 * r)]
    plate = cad.plate_xz(outline, y, 3.0)
    slot = Part.makeBox(4.2 * r, 3.0 + 2.0, 2 * r,
                        App.Vector(local_ax.x - 2.0 * r, y - 1.0, local_ax.z - r))
    bore = Part.makeCylinder(r, 3.0 + 2.0, App.Vector(local_ax.x, y - 1.0, local_ax.z),
                             App.Vector(0, 1, 0))
    return cad.cut(plate, slot, bore)


for sign, label in ((1, "L"), (-1, "R")):
    add(f"Dropout {label}", lambda s=sign: dropout(s * 52.0))

print("fusing")
try:
    merged = cad.fuse(*[shape for _, shape in parts])
    merged = merged.removeSplitter()
    print(f"  fused solids={len(merged.Solids)} valid={merged.isValid()} vol={merged.Volume:.1f}")
    parts = [(name, shape) for name, shape in parts]
except Exception as exc:
    print("  fuse failed, keeping separate parts:", type(exc).__name__, exc)
    merged = None

report = cad.export_model(parts, OUT)
print("export:", {k: report[k] for k in ("part_count", "solid_count", "kernel") if k in report})

if merged is not None:
    step = OUT / "frame_fused.step"
    Part.export([merged], str(step))
    doc = App.newDocument("frame")
    obj = doc.addObject("Part::Feature", "FRS-SWK-160450")
    obj.Shape = merged
    doc.recompute()
    doc.saveAs(str(OUT / "FRS-SWK-160450.FCStd"))
    App.closeDocument(doc.Name)
    print("fused STEP:", step)

print("bbox mm:", [round(v, 2) for v in App.BoundBox(
    [(n, s) for n, s in parts][0][1].BoundBox) if False] if False else "")
print("notes:", notes)
