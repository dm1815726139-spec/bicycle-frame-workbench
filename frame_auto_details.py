"""Find drawn details that no member covers, so the workbench can add them without being asked.

本图里座口夹紧耳板、台阶这类细节，是以一组闭合轮廓加内环画出来的。自动建模以前只建
主体管路，这些轮廓要等用户在对话里指出才被提交。这里把"扫出未被主体覆盖的闭合链"做成
可复算的一步：给出候选、判据和第三维假设，交给 profile_extrusions 正常解析与核验。
"""
import math

from frame_agent_evidence import drawing_snapshot
from frame_profile_extrusions import _to_edges
import frame_tube_reading as tube_reading

_MIN_SIZE_MM = 3.0
_MAX_SIZE_MM = 120.0
# 图上同一零件的相邻边常分在不同图层与图块里，端点未必逐位重合。
# 接合容差按图纸毫米给，比主体配准用的 0.05 mm 宽，但仍远小于任何真实间隙。
_JOIN_MM = .6


def _edges(rows, scale):
    out = []
    for row in rows:
        if row.get("type") not in ("LINE", "ARC", "LWPOLYLINE", "POLYLINE"):
            continue
        style = " ".join(str(row.get(key, "")) for key in
                         ("layer", "effective_layer", "linetype", "effective_linetype")).upper()
        if any(tag in style for tag in ("CENTER", "CENTRE", "AXIS", "ISO04", "DIM")):
            continue
        try:
            drawn = _to_edges(row)
        except ValueError:
            continue
        for edge in drawn:
            out.append({**edge, "handle": row["handle"],
                        "mm": {key: ([corner * scale for corner in value]
                                     if isinstance(value, (list, tuple)) and
                                     all(isinstance(corner, (int, float)) for corner in value)
                                     else value)
                               for key, value in edge.items()}})
    return out


def _arc_tangents(p0, pm, p1):
    """Exact outgoing tangent angles at p0 (toward pm) and p1 (toward pm) for a 3-point arc."""
    ax, ay = p0[0], p0[1]
    bx, by = pm[0], pm[1]
    cx, cy = p1[0], p1[1]
    d = 2.0 * (ax * (by - cy) + bx * (cy - ay) + cx * (ay - by))
    if abs(d) < 1e-9:
        return math.atan2(by - ay, bx - ax), math.atan2(by - cy, bx - cx)
    ux = ((ax * ax + ay * ay) * (by - cy) + (bx * bx + by * by) * (cy - ay) + (cx * cx + cy * cy) * (ay - by)) / d
    uy = ((ax * ax + ay * ay) * (cx - bx) + (bx * bx + by * by) * (ax - cx) + (cx * cx + cy * cy) * (bx - ax)) / d
    # Orientation of arc p0 -> pm -> p1: positive = CCW, negative = CW
    ccw = (bx - ax) * (cy - ay) - (by - ay) * (cx - ax) > 0
    r0x, r0y = ax - ux, ay - uy
    r1x, r1y = cx - ux, cy - uy
    # Outgoing tangent at p0 along arc; outgoing tangent at p1 going BACK along arc toward pm
    t0 = math.atan2(r0x, -r0y) if ccw else math.atan2(-r0x, r0y)
    t1 = math.atan2(-r1x, r1y) if ccw else math.atan2(r1x, -r1y)
    return t0, t1


def _cycles(edges, tolerance):
    """Extract minimal closed planar faces via half-edge traversal, handling T-junctions cleanly."""
    from collections import defaultdict

    # 1. Weld endpoints within tolerance using 3x3 cell neighborhood (no grid-boundary splits).
    cell = max(float(tolerance), 1e-6)
    buckets = defaultdict(list)
    nodes = []

    def intern(pt):
        gx, gy = int(math.floor(pt[0] / cell)), int(math.floor(pt[1] / cell))
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for nid in buckets.get((gx + dx, gy + dy), ()):
                    nx, ny = nodes[nid]
                    if math.hypot(pt[0] - nx, pt[1] - ny) <= cell:
                        return nid
        nid = len(nodes)
        nodes.append((float(pt[0]), float(pt[1])))
        buckets[(gx, gy)].append(nid)
        return nid

    # 2. Build directed half-edges with outgoing tangent angles at each node.
    half_edges = []
    outgoing = defaultdict(list)
    seen_segments = set()
    for idx, edge in enumerate(edges):
        u = intern(edge["start"])
        v = intern(edge["end"])
        if u == v:
            continue
        p0 = edge["start"]
        p1 = edge["end"]
        pm = edge.get("mid")
        if pm is None:
            seg_key = (min(u, v), max(u, v))
            if seg_key in seen_segments:
                continue
            seen_segments.add(seg_key)
        if pm is not None:
            t_uv, t_vu = _arc_tangents(p0, pm, p1)
        else:
            t_uv = math.atan2(p1[1] - p0[1], p1[0] - p0[0])
            t_vu = math.atan2(p0[1] - p1[1], p0[0] - p1[0])
        he_fwd = len(half_edges)
        half_edges.append((u, v, idx, t_uv))
        outgoing[u].append((t_uv, he_fwd))
        he_rev = len(half_edges)
        half_edges.append((v, u, idx, t_vu))
        outgoing[v].append((t_vu, he_rev))

    # 3. Sort outgoing half-edges CCW at each node; at arrival v via he, next half-edge is
    #    the immediate predecessor of twin(he) in CCW order (sharpest left-hand face).
    next_he = {}
    for nid, lst in outgoing.items():
        lst.sort(key=lambda item: item[0])
        m = len(lst)
        for pos, (_, he) in enumerate(lst):
            twin = he ^ 1
            prev_he = lst[(pos - 1) % m][1]
            next_he[twin] = prev_he

    visited = set()
    seen_sets = set()
    cycles = []
    for start_he in range(len(half_edges)):
        if start_he in visited:
            continue
        cur = start_he
        face = []
        edge_ids = []
        valid = True
        while cur not in visited and len(face) <= 64:
            visited.add(cur)
            face.append(cur)
            edge_ids.append(half_edges[cur][2])
            cur = next_he.get(cur)
            if cur is None:
                valid = False
                break
            if cur == start_he:
                break
        if not valid or cur != start_he or len(edge_ids) < 2:
            continue
        # Reject degenerate back-and-forth (antennas) where an edge appears twice in the same face.
        if len(set(edge_ids)) != len(edge_ids):
            continue
        # Signed area check including arc midpoints (critical for >180 deg arcs like clamping bosses/holes).
        pts = []
        for he in face:
            u_nid, _, eid, _ = half_edges[he]
            pts.append(nodes[u_nid])
            mid = edges[eid].get("mid")
            if mid is not None:
                pts.append((float(mid[0]), float(mid[1])))
        area2 = sum(pts[i][0] * pts[(i + 1) % len(pts)][1] - pts[(i + 1) % len(pts)][0] * pts[i][1]
                    for i in range(len(pts)))
        if abs(area2) <= 1e-3:
            continue
        key_set = frozenset(edge_ids)
        if key_set not in seen_sets:
            seen_sets.add(key_set)
            cycles.append((edge_ids, pts))
    return cycles


def _overlaps_host(xs, zs, side, hosts):
    if not hosts:
        return None
    ox, oz = side.get("origin_drawing_xy") or (0.0, 0.0)
    scale = float(side.get("drawing_unit_to_mm") or 1.0)
    x_sign = float(side.get("x_sign") or 1.0)
    m_xs = [(x - ox * scale) * x_sign for x in xs]
    m_zs = [z - oz * scale for z in zs]
    lo_x, hi_x = min(m_xs), max(m_xs)
    lo_z, hi_z = min(m_zs), max(m_zs)
    for name, p0, p1, od in hosts:
        r = float(od) * 0.5
        hx0, hx1 = min(p0[0], p1[0]) - r, max(p0[0], p1[0]) + r
        hz0, hz1 = min(p0[1], p1[1]) - r, max(p0[1], p1[1]) + r
        if hi_x >= hx0 and lo_x <= hx1 and hi_z >= hz0 and lo_z <= hz1:
            return {"name": name, "od_mm": round(float(od), 2), "min_outer_y_mm": round(r + 1.5, 2)}
    return None


def candidates(path, side, known=(), thickness_mm=3.0, limits=(6.0, 60.0), hosts=()):
    """Return uncovered closed details as profile-extrusion proposals with their evidence.

    A small closed loop that sits inside a larger one is that detail's hole, not a part
    of its own; loops larger than a frame detail (main outline, view frames) are skipped.
    """
    from frame_infer_sections import _inside
    low, high = limits
    scale = float(side.get("drawing_unit_to_mm") or 1.)
    _, rows = drawing_snapshot(path)
    edges = _edges(rows, scale)
    tolerance = _JOIN_MM / max(scale, 1e-9)

    measured = []
    for chain, raw_poly in _cycles(edges, tolerance):
        outline = [edges[i] for i in chain]
        poly = [[p[0] * scale, p[1] * scale] for p in raw_poly]
        points = [edge["mm"][key] for edge in outline for key in ("start", "end", "mid") if key in edge["mm"]]
        xs = [point[0] for point in points]
        zs = [point[1] for point in points]
        width, height = max(xs) - min(xs), max(zs) - min(zs)
        measured.append({"chain": chain, "outline": outline, "points": points, "poly": poly,
                         "size": (width, height), "handles": list(dict.fromkeys(
                             edge["handle"] for edge in outline))})

    parts, holes = [], []
    for item in measured:
        width, height = item["size"]
        if not (low <= width <= high and low <= height <= high):
            holes.append(item)
            continue
        if tube_reading.reading([{key: edge["mm"][key] for key in ("start", "end", "mid")
                                  if key in edge["mm"]} for edge in item["outline"]], known=known):
            continue
        parts.append(item)

    found = []
    for item in sorted(parts, key=lambda row: -(row["size"][0] * row["size"][1])):
        inside = [hole for hole in holes + parts
                  if hole is not item and max(hole["size"]) < max(item["size"])
                  and all(_inside(point, item["poly"]) for point in hole["points"])]
        xs = [p[0] for p in item["points"]]
        zs = [p[1] for p in item["points"]]
        overlap = _overlaps_host(xs, zs, side, hosts)
        entry = {
            "name": f"图示细节 {len(found) + 1}",
            "outline": item["handles"],
            "holes": [hole["handles"] for hole in inside],
            "reason": "原图闭合链未被主体管件覆盖，按可见轮廓与假定板厚提交，第三维待核。",
            "reads_as": "plate",
            "size_mm": [round(item["size"][0], 2), round(item["size"][1], 2)],
            "hole_count": len(inside),
        }
        if overlap:
            entry["overlaps_host_tube"] = overlap
            entry["placement_warning"] = (
                f"该轮廓在侧视中与空心 {overlap['name']}（外径 Ø{overlap['od_mm']:g} mm）重叠，严禁以 y_offset_mm=0 直接拉伸穿入管孔！"
                f"若为包覆管件的夹环/卡箍/套筒，优先选用 optional_features 或在 cad_programs 中用 cad.wrap_collar(...) 绕管外壁同轴包覆；"
                f"若为贴附在管外壁两侧的对称耳板，请对称偏置到 y_offset_mm = ±{overlap['min_outer_y_mm']:g} mm。"
            )
        else:
            entry["placement"] = {"thickness_mm": thickness_mm, "y_offset_mm": 0.0,
                                  "reason": "横向板厚图为未注，暂按最小假设；装配位置须结合端视或孔轴核对。"}
        found.append(entry)
    return found


def _dist_point_to_polyline(pt, poly):
    best = float("inf")
    px, pz = pt
    for a, b in zip(poly, poly[1:]):
        ax, az = float(a[0]), float(a[1])
        bx, bz = float(b[0]), float(b[1])
        dx, dz = bx - ax, bz - az
        l2 = dx * dx + dz * dz
        t = 0.0 if l2 < 1e-12 else max(0.0, min(1.0, ((px - ax) * dx + (pz - az) * dz) / l2))
        d = math.hypot(px - (ax + t * dx), pz - (az + t * dz))
        if d < best:
            best = d
    return best


def tube_circles(path, side, members=(), hosts=(), dia_limits=(2.0, 24.0)):
    """Find visible CIRCLE entities on the side view that lie on frame tubes as through-hole candidates."""
    scale = float(side.get("drawing_unit_to_mm") or 1.0)
    ox, oz = side.get("origin_drawing_xy") or (0.0, 0.0)
    x_sign = float(side.get("x_sign") or 1.0)
    lo_d, hi_d = dia_limits
    _, rows = drawing_snapshot(path)

    # Collect tube centerlines & half-heights in model XZ mm
    tubes = []
    for name, p0, p1, od in hosts:
        if name == "Bottom bracket":
            continue
        tubes.append(([name], [p0, p1], float(od) * 0.5))
    for i, m in enumerate(members, 1):
        pts = m.get("path") or []
        if len(pts) < 2:
            continue
        h = float(m.get("height_mm") or m.get("diameter_mm") or m.get("width_mm") or 22.0)
        base = f"{i:02d} {m.get('name', m.get('role', 'tube'))}"
        is_stay = m.get("role") in ("chainstay", "seatstay")
        names = [f"{base} L", f"{base} R"] if is_stay else [base]
        tubes.append((names, pts, h * 0.5))

    lm = side.get("landmarks") or {}
    skip_pts = []
    for k in ("bb", "rear_axle"):
        if lm.get(k):
            skip_pts.append((float(lm[k][0]), float(lm[k][1])))

    found = []
    seen = set()
    for row in rows:
        if row.get("type") != "CIRCLE":
            continue
        style = " ".join(str(row.get(k, "")) for k in ("layer", "effective_layer", "linetype", "effective_linetype")).upper()
        if any(tag in style for tag in ("CENTER", "CENTRE", "AXIS", "DIM")):
            continue
        c_xy = row.get("center_xy")
        if not c_xy or len(c_xy) < 2:
            continue
        b = row.get("bounds_xy")
        r_raw = row.get("radius")
        if r_raw is None and b and len(b) >= 4:
            r_raw = 0.5 * max(abs(float(b[2]) - float(b[0])), abs(float(b[3]) - float(b[1])))
        if not r_raw or r_raw <= 0:
            continue
        dia_mm = 2.0 * float(r_raw) * scale
        if not (lo_d <= dia_mm <= hi_d):
            continue
        mx = (float(c_xy[0]) - float(ox)) * x_sign * scale
        mz = (float(c_xy[1]) - float(oz)) * scale
        # Skip BB bore and rear axle bore
        if any(math.hypot(mx - sx, mz - sz) < 5.0 for sx, sz in skip_pts):
            continue
        best_tube = None
        best_dist = float("inf")
        for tname, poly, half_h in tubes:
            d = _dist_point_to_polyline((mx, mz), poly)
            if d <= half_h + 2.5 and d < best_dist:
                best_dist = d
                best_tube = tname
        if not best_tube:
            continue
        key = (tuple(best_tube), round(mx, 1), round(mz, 1), round(dia_mm, 1))
        if key in seen:
            continue
        seen.add(key)
        found.append({
            "handle": row.get("handle"),
            "host": best_tube[0] if len(best_tube) == 1 else best_tube,
            "center_xz_mm": [round(mx, 3), round(mz, 3)],
            "diameter_mm": round(dia_mm, 3),
            "default_rule": "管件上的圆形默认按沿 Y 轴贯穿通孔建模（cad.through_hole）。",
        })
    return found
