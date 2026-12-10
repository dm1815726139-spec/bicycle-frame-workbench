"""Read a set of visible edges as one round tube's two walls, not a plate face.

本图（以及多数车架图）把圆管画成两条等距壁线，间距等于外径。若一组选中图元
恰好是这种"两条平行长链 + 间距恒定"的带，它更可能是某根管的侧视轮廓，而不是
一张要按某个假定厚度拉伸的薄板。这里给出可复算的读法，让提交方在建几何之前
就必须说明按圆管还是按板材理解。
"""
import math

_MAX_DEVIATION = .08      # 两壁沿全长必须基本等距
_MIN_WALL_SHARE = .35     # 两条壁线须占所引图元周长的主导部分
_MIN_GAP_MM = 2.0
_MIN_WALL_OVER_GAP = 1.2  # 短于两倍间距的短边配对不算管壁


def _samples(edge):
    if "mid" not in edge:
        return [tuple(edge["start"]), tuple(edge["end"])]
    a, b, c = (tuple(edge[key]) for key in ("start", "mid", "end"))
    ux, uy = b[0] - a[0], b[1] - a[1]
    vx, vy = c[0] - a[0], c[1] - a[1]
    det = 2 * (ux * vy - uy * vx)
    if abs(det) < 1e-10:
        return [a, b, c]
    u2, v2 = ux * ux + uy * uy, vx * vx + vy * vy
    cx = a[0] + (u2 * vy - v2 * uy) / det
    cy = a[1] + (ux * v2 - vx * u2) / det
    radius = math.hypot(a[0] - cx, a[1] - cy)
    if radius <= 1e-9:
        return [a, b, c]
    start, mid, end = (math.atan2(point[1] - cy, point[0] - cx) for point in (a, b, c))
    sweep = (end - start) % math.tau
    if (mid - start) % math.tau > sweep:
        sweep -= math.tau
    step = max(.001, 2 * math.acos(max(-1, 1 - .01 / radius)))
    count = max(4, min(512, math.ceil(abs(sweep) / step)))
    inner = [[cx + radius * math.cos(start + sweep * i / count),
              cy + radius * math.sin(start + sweep * i / count)] for i in range(1, count)]
    return [a, *inner, c]


def _length(points):
    return sum(math.dist(a, b) for a, b in zip(points, points[1:]))


def _distance(point, polyline):
    best = math.inf
    for a, b in zip(polyline, polyline[1:]):
        dx, dy = b[0] - a[0], b[1] - a[1]
        span = dx * dx + dy * dy
        if span <= 1e-18:
            best = min(best, math.dist(point, a))
            continue
        t = max(0., min(1., ((point[0] - a[0]) * dx + (point[1] - a[1]) * dy) / span))
        best = min(best, math.hypot(point[0] - (a[0] + t * dx), point[1] - (a[1] + t * dy)))
    return best


def _mutual_gaps(first, second):
    return ([_distance(point, second) for point in first]
            + [_distance(point, first) for point in second])


def _band(first, second, total, label=None):
    gaps = _mutual_gaps(first[1], second[1])
    mean = sum(gaps) / len(gaps)
    if mean < _MIN_GAP_MM:
        return None
    if (max(gaps) - min(gaps)) / mean > _MAX_DEVIATION:
        return None
    if min(first[2], second[2]) < _MIN_WALL_OVER_GAP * mean:
        return None
    return {"gap_mm": round(mean, 4), "wall_share": round((first[2] + second[2]) / total, 4),
            "walls": [first[0].get("handle"), second[0].get("handle")],
            "deviation_mm": round(max(gaps) - min(gaps), 4), "known": label}


def _search(measured, known, total, limit=24):
    """Find the longest pair of walls whose gap matches a section size of this drawing."""
    pool = sorted(measured, key=lambda item: item[2], reverse=True)[:limit]
    best = None
    for label, value in known:
        if not isinstance(value, (int, float)) or not math.isfinite(value) or value <= _MIN_GAP_MM:
            continue
        for first_index in range(len(pool)):
            for second_index in range(first_index + 1, len(pool)):
                first, second = pool[first_index], pool[second_index]
                if min(first[2], second[2]) < _MIN_WALL_OVER_GAP * value:
                    continue
                if not .6 <= first[2] / max(second[2], 1e-9) <= 1.67:
                    continue
                found = _band(first, second, total)
                if found and abs(found["gap_mm"] - value) <= max(.25, .015 * value):
                    found["known"] = (label, float(value))
                    if best is None or first[2] + second[2] > best[0]:
                        best = (first[2] + second[2], found)
    return best[1] if best else None


def reading(edges, *, min_share=_MIN_WALL_SHARE, known=()):
    """Return the constant wall gap when these edges read as one tube's two walls."""
    polylines = [(edge, _samples(edge)) for edge in edges]
    polylines = [(edge, points) for edge, points in polylines if len(points) >= 2]
    if len(polylines) < 2:
        return None
    measured = [(edge, points, _length(points)) for edge, points in polylines]
    total = sum(item[2] for item in measured)
    if total <= 0:
        return None
    if known:
        return _search(measured, known, total)
    measured.sort(key=lambda item: item[2], reverse=True)
    found = _band(measured[0], measured[1], total)
    if not found or found["wall_share"] < min_share:
        return None
    return found


def as_plate(reading_value, thickness_mm, holes=0):
    """True when a plate reading is the implausible one: a wide band with no hole support."""
    if not reading_value or holes:
        return False
    if not isinstance(thickness_mm, (int, float)) or not math.isfinite(thickness_mm):
        return False
    return thickness_mm < .45 * reading_value["gap_mm"]


def nearest_known(gap_mm, known):
    """Match the band gap against the drawing's own section sizes."""
    for label, value in known:
        if isinstance(value, (int, float)) and math.isfinite(value) and value > 1:
            if abs(value - gap_mm) <= max(.25, .015 * gap_mm):
                return label, float(value)
    return None


def message(reading_value, thickness_mm=None, known=None):
    gap = reading_value["gap_mm"]
    walls = "、".join(handle for handle in reading_value["walls"] if handle) or "所引两条长边"
    head = (f"所选轮廓的两条长边（{walls}）沿全长等距 {gap:.3f} mm，"
            f"占所引周长 {reading_value['wall_share']*100:.0f}%，间距偏差 {reading_value['deviation_mm']:.3f} mm。")
    tail = f"这组间距与本图登记的管料尺寸 {known[0]}（{known[1]:g} mm）一致。"
    if isinstance(thickness_mm, (int, float)) and math.isfinite(thickness_mm):
        tail += f" 你申报的厚度 {thickness_mm:.3f} mm 只有间距的 {thickness_mm/gap*100:.0f}%。"
    return head + tail


def require_reading(proposal, edges, *, thickness_mm=None, holes=0, known=(), field="reads_as"):
    """Reject an unexplained tube/plate decision; return the chosen reading for the record.

    只有间距与本图已登记的管料尺寸对得上时才追问：普通的矩形板、叉片和耳板不会被牵连。
    """
    found = reading(edges, known=known)
    if not found:
        return None
    matched = found.get("known") or nearest_known(found["gap_mm"], known)
    if known and matched is None:
        return None
    if holes or not as_plate(found, thickness_mm if thickness_mm is not None else .0, holes):
        return None
    chosen = proposal.get(field)
    if chosen not in ("round_tube", "plate", "other"):
        raise ValueError(message(found, thickness_mm, matched)
                         + " 本图把圆管画成间距等于外径的两条壁线，所以这更像该断面圆管的侧视轮廓，而不是薄板。"
                         + " 请在本次提交中填写 reads_as：round_tube 表示按 Ø"
                         + f"{found['gap_mm']:.3f} 管建模，plate 表示确有剖面或端视支持该厚度，"
                         + "other 表示两种都不是；并在 reason 或 assumptions 写明依据。")
    return {**found, "chosen": chosen, "known": matched[0] if matched else None}

