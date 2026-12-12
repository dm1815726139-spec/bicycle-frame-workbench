"""Build true 3D solid-anchored engineering dimensions (PMI) strictly measured from the 3D model,
color-coded by comparison against the 2D drawing:

- Blue   (match)     : 3D measured value matches the 2D drawing target within tolerance.
- Red    (mismatch)  : 3D measured value deviates from the 2D drawing target.
- Yellow (uncertain) : Missing on 2D drawing, ambiguous, or model-assumed (e.g. un-dimensioned thickness).
"""
from __future__ import annotations

import math
import numpy as np


# Semantic QA color palette (RGB 0..1, tuned for high contrast on light CAD viewport background)
COLOR_MATCH = (0.08, 0.36, 0.78)      # 蓝色：与二维图纸比对一致
COLOR_MISMATCH = (0.82, 0.11, 0.11)   # 红色：与二维图纸比对不一致（超差）
COLOR_UNCERTAIN = (0.78, 0.52, 0.02)  # 黄色/琥珀金：二维图纸未标注或模糊/暂估

_STATUS_COLOR = {
    "match": COLOR_MATCH,
    "mismatch": COLOR_MISMATCH,
    "uncertain": COLOR_UNCERTAIN,
}

_ASSUMED_WORDS = ("assumed", "assumption", "model_interpreted", "暂定", "暂估", "推定", "假设", "未注", "缺少", "近似")


def _fmt(value):
    val = float(value)
    if abs(val - round(val)) < 0.015:
        return str(int(round(val)))
    if abs(val * 10 - round(val * 10)) < 0.015:
        return f"{val:.1f}"
    return f"{val:.2f}".rstrip("0").rstrip(".")


def _is_assumed(obj):
    if not obj:
        return False
    text = str(obj).lower()
    return any(w in text for w in _ASSUMED_WORDS)


def _part_geometry(mesh_data):
    parts = (mesh_data or {}).get("parts") or []
    info = {}
    all_lo, all_hi = [], []
    for part in parts:
        name = str(part.get("name", ""))
        verts = part.get("vertices") or []
        if not verts:
            continue
        arr = np.asarray(verts, dtype=float)
        lo = arr.min(axis=0)
        hi = arr.max(axis=0)
        center = arr.mean(axis=0)
        info[name] = {"lo": lo, "hi": hi, "center": center, "verts": arr}
        all_lo.append(lo)
        all_hi.append(hi)
    if not all_lo:
        return None, {}
    bbox = (np.min(all_lo, axis=0), np.max(all_hi, axis=0))
    return bbox, info


def _nearest_surface_point(part_info, target):
    if not part_info:
        return np.asarray(target, dtype=float)
    verts = part_info["verts"]
    t = np.asarray(target, dtype=float)
    d2 = np.sum((verts - t) ** 2, axis=1)
    return verts[int(np.argmin(d2))].copy()


def _unit(v):
    arr = np.asarray(v, dtype=float)
    n = float(np.linalg.norm(arr))
    return arr / n if n > 1e-8 else np.array([1.0, 0.0, 0.0])


def _measure_tube_mesh(part_info):
    verts = part_info["verts"]
    center = verts.mean(axis=0)
    centered = verts - center
    _, _, vt = np.linalg.svd(centered, full_matrices=False)
    axis = vt[0]
    if axis[0] < 0:
        axis = -axis
    proj = centered @ axis
    length = float(proj.max() - proj.min())
    band = np.abs(proj) <= max(4.0, length * 0.08)
    mid_pts = verts[band] if np.count_nonzero(band) >= 12 else verts
    mid_rel = mid_pts - mid_pts.mean(axis=0)
    mid_perp = mid_rel - np.outer(mid_rel @ axis, axis)
    xz_dir = _unit(np.array([axis[0], 0.0, axis[2]]))
    xz_perp = _unit(np.array([-xz_dir[2], 0.0, xz_dir[0]]))
    y_perp = _unit(np.cross(axis, xz_perp))
    height_xz = float((mid_perp @ xz_perp).max() - (mid_perp @ xz_perp).min())
    width_y = float((mid_perp @ y_perp).max() - (mid_perp @ y_perp).min())
    return {
        "axis": axis,
        "length": length,
        "width_y": width_y,
        "height_xz": height_xz,
        "mid_center": mid_pts.mean(axis=0),
    }


def _linear_3d(p1, p2, offset_vec, text, status="match", text_extra=6.0):
    a = np.asarray(p1, dtype=float)
    b = np.asarray(p2, dtype=float)
    off = np.asarray(offset_vec, dtype=float)
    q1 = a + off
    q2 = b + off
    off_u = _unit(off) if np.linalg.norm(off) > 1e-6 else np.array([0.0, 0.0, 1.0])
    tpos = (q1 + q2) * 0.5 + off_u * text_extra
    return {
        "kind": "linear",
        "text": text,
        "p1": a.tolist(),
        "p2": b.tolist(),
        "q1": q1.tolist(),
        "q2": q2.tolist(),
        "text_pos": tpos.tolist(),
        "color": _STATUS_COLOR.get(status, COLOR_UNCERTAIN),
        "status": status,
        "source": "measured_3d",
    }


def _leader_3d(surface_pt, offset_vec, text, status="match"):
    p = np.asarray(surface_pt, dtype=float)
    t = p + np.asarray(offset_vec, dtype=float)
    return {
        "kind": "leader",
        "text": text,
        "p1": p.tolist(),
        "text_pos": t.tolist(),
        "color": _STATUS_COLOR.get(status, COLOR_UNCERTAIN),
        "status": status,
        "source": "measured_3d",
    }


def _find_part(part_map, *keywords):
    for name, data in part_map.items():
        low = name.lower()
        if any(k in low or k in name for k in keywords):
            return name, data
    return None, None


def _eval_fields(fields, checks_by_field, evidence, tol=0.3):
    """Evaluate 3D measured status against 2D drawing checks & evidence -> ('match'|'mismatch'|'uncertain', expected_note)."""
    statuses = []
    mismatches = []
    for f in fields:
        ev = evidence.get(f)
        chk = checks_by_field.get(f)
        if ev is not None and _is_assumed(ev):
            statuses.append("uncertain")
            continue
        if chk is None:
            statuses.append("uncertain")
            continue
        exp = chk.get("expected")
        meas = chk.get("measured")
        passed = chk.get("passed")
        if exp is None or meas is None:
            statuses.append("uncertain")
        elif passed is False or abs(float(meas) - float(exp)) > tol:
            statuses.append("mismatch")
            mismatches.append(f"图{_fmt(exp)}")
        else:
            statuses.append("match")
    if "mismatch" in statuses:
        return "mismatch", " (" + "/".join(mismatches) + ")" if mismatches else ""
    if "uncertain" in statuses or not statuses:
        return "uncertain", ""
    return "match", ""


def extract_dimensions(mesh_data, *, validation=None, params=None, dxf_path=None):
    """Build 3D PMI dimensions strictly measured from the 3D model and color-coded vs the 2D drawing."""
    bbox, part_map = _part_geometry(mesh_data)
    if bbox is None:
        return []
    lo_all, hi_all = bbox
    plan = (validation or {}).get("drawing_plan") or {}
    side = plan.get("side") or {}
    lm = side.get("landmarks") or {}
    sec_block = plan.get("sections") or {}
    evidence = sec_block.get("evidence") or {}
    sections = sec_block.get("sections") or {}
    step_check = (validation or {}).get("independent_step_check") or {}
    checks_by_field = {
        str(c.get("field")): c
        for c in (step_check.get("parameter_checks") or [])
        if isinstance(c, dict) and c.get("field")
    }
    measured = {
        k: float(c["measured"])
        for k, c in checks_by_field.items()
        if isinstance(c.get("measured"), (int, float))
    }

    items = []

    # ------------------------------------------------------------------
    # 1. HEAD TUBE
    # ------------------------------------------------------------------
    _, head_part = _find_part(part_map, "head tube", "头管")
    if head_part:
        hm = _measure_tube_mesh(head_part)
        head_len = measured.get("head_length", hm["length"])
        head_od = measured.get("head_od", hm["width_y"])
        head_id = measured.get("head_id")
        h_axis = hm["axis"]
        if h_axis[2] < 0:
            h_axis = -h_axis
        proj = (head_part["verts"] - head_part["center"]) @ h_axis
        hb = head_part["center"] + h_axis * float(proj.min())
        ht = head_part["center"] + h_axis * float(proj.max())
        hb[1] = 0.0
        ht[1] = 0.0
        h_norm = _unit(np.array([h_axis[2], 0.0, -h_axis[0]]))
        if h_norm[0] < 0:
            h_norm = -h_norm
        p_bot = hb + h_norm * (head_od * 0.5)
        p_top = ht + h_norm * (head_od * 0.5)

        st_len, note_len = _eval_fields(["head_length"], checks_by_field, evidence)
        items.append(_linear_3d(p_bot, p_top, h_norm * 30.0, f"头管长 {_fmt(head_len)} mm{note_len}", st_len))

        h_angle = measured.get("head_angle", math.degrees(math.atan2(abs(h_axis[2]), abs(h_axis[0]))))
        st_ang, note_ang = _eval_fields(["head_angle"], checks_by_field, evidence, tol=0.35)
        items.append(_leader_3d(p_bot, np.array([28.0, 14.0, -24.0]), f"头管角 {_fmt(h_angle)}°{note_ang}", st_ang))

        rim_pt = _nearest_surface_point(head_part, ht + np.array([0.0, head_od * 0.5, 0.0]))
        od_fields = ["head_od", "head_id"] if head_id is not None else ["head_od"]
        st_od, note_od = _eval_fields(od_fields, checks_by_field, evidence)
        spec = f"头管 Ø{_fmt(head_od)}" + (f"/Ø{_fmt(head_id)}" if head_id is not None else "") + note_od
        items.append(_leader_3d(rim_pt, np.array([18.0, 32.0, 26.0]), spec, st_od))

    # ------------------------------------------------------------------
    # 2. BOTTOM BRACKET
    # ------------------------------------------------------------------
    _, bb_part = _find_part(part_map, "bottom bracket", "五通")
    bb_c = bb_part["center"].copy() if bb_part else np.zeros(3)
    if bb_part:
        bb_w = measured.get("bb_width", float(bb_part["hi"][1] - bb_part["lo"][1]))
        bb_od = measured.get("bb_od", float(bb_part["hi"][2] - bb_part["lo"][2]))
        bb_id = measured.get("bb_id")
        y_lo, y_hi = float(bb_part["lo"][1]), float(bb_part["hi"][1])
        p_l = np.array([bb_c[0], y_lo, float(bb_part["lo"][2])])
        p_r = np.array([bb_c[0], y_hi, float(bb_part["lo"][2])])
        st_w, note_w = _eval_fields(["bb_width"], checks_by_field, evidence)
        items.append(_linear_3d(p_l, p_r, np.array([0.0, 0.0, -34.0]), f"五通宽 {_fmt(bb_w)} mm{note_w}", st_w, text_extra=8.0))

        bb_rim = _nearest_surface_point(bb_part, [bb_c[0] + bb_od * 0.35, y_hi, bb_c[2] - bb_od * 0.35])
        bb_fields = ["bb_od", "bb_id"] if bb_id is not None else ["bb_od"]
        st_bb, note_bb = _eval_fields(bb_fields, checks_by_field, evidence)
        bb_spec = f"五通 Ø{_fmt(bb_od)}" + (f"/Ø{_fmt(bb_id)}" if bb_id is not None else "") + note_bb
        items.append(_leader_3d(bb_rim, np.array([32.0, 28.0, -24.0]), bb_spec, st_bb))

    # ------------------------------------------------------------------
    # 3. SEAT TUBE
    # ------------------------------------------------------------------
    _, seat_part = _find_part(part_map, "seat tube", "座管")
    if seat_part:
        sm = _measure_tube_mesh(seat_part)
        seat_od = measured.get("seat_od", sm["width_y"])
        seat_wall = measured.get("seat_wall")
        s_axis = sm["axis"]
        if s_axis[2] < 0:
            s_axis = -s_axis
        proj = (seat_part["verts"] - seat_part["center"]) @ s_axis
        st = seat_part["center"] + s_axis * float(proj.max())
        st[1] = 0.0
        sb = bb_c.copy() if float(np.linalg.norm(seat_part["center"] - bb_c)) < sm["length"] else (seat_part["center"] + s_axis * float(proj.min()))
        sb[1] = 0.0
        s_len = float(np.linalg.norm(st - sb))
        # Compare seat tube measured length against 2D drawing landmarks if available
        if lm.get("seat_top"):
            sb_lm = lm.get("seat_bottom") or lm.get("bb") or [0.0, 0.0]
            st_lm = lm["seat_top"]
            exp_slen = math.hypot(float(st_lm[0]) - float(sb_lm[0]), float(st_lm[1]) - float(sb_lm[1]))
            if abs(s_len - exp_slen) <= 0.8:
                st_sl, note_sl = "match", ""
            else:
                st_sl, note_sl = "mismatch", f" (图{_fmt(exp_slen)})"
        else:
            st_sl, note_sl = "uncertain", ""
        s_norm = _unit(np.array([-s_axis[2], 0.0, s_axis[0]]))
        if s_norm[0] > 0:
            s_norm = -s_norm
        p_sb = sb + s_norm * (seat_od * 0.5)
        p_st = st + s_norm * (seat_od * 0.5)
        items.append(_linear_3d(p_sb, p_st, s_norm * 34.0, f"座管长 {_fmt(s_len)} mm{note_sl}", st_sl))

        s_rim = _nearest_surface_point(seat_part, st + np.array([0.0, seat_od * 0.5, -10.0]))
        s_fields = ["seat_od", "seat_wall"] if seat_wall is not None else ["seat_od"]
        st_so, note_so = _eval_fields(s_fields, checks_by_field, evidence)
        s_spec = f"座管 Ø{_fmt(seat_od)}" + (f"×{_fmt(seat_wall)}T" if seat_wall is not None else "") + note_so
        items.append(_leader_3d(s_rim, np.array([-16.0, 36.0, 24.0]), s_spec, st_so))

        slot_d = measured.get("Seat tube mouth slot depth")
        slot_r = measured.get("Seat tube mouth slot tip radius")
        if slot_d is not None:
            s_slot_fields = ["Seat tube mouth slot depth"] + (["Seat tube mouth slot tip radius"] if slot_r is not None else [])
            st_slot, note_slot = _eval_fields(s_slot_fields, checks_by_field, evidence, tol=0.5)
            txt = f"座口开槽 深{_fmt(slot_d)}" + (f" R{_fmt(slot_r)}" if slot_r is not None else "") + note_slot
            items.append(_leader_3d(
                st - s_axis * 15.0 + s_norm * (seat_od * 0.5),
                s_norm * 42.0 + np.array([0.0, -24.0, 14.0]),
                txt, st_slot,
            ))

    # ------------------------------------------------------------------
    # 4. REAR DROPOUTS, SPACING, RC & BB DROP
    # ------------------------------------------------------------------
    _, drop_l = _find_part(part_map, "dropout l", "左后叉片")
    _, drop_r = _find_part(part_map, "dropout r", "右后叉片")
    if drop_l and drop_r:
        neg, pos = (drop_l, drop_r) if drop_l["center"][1] < drop_r["center"][1] else (drop_r, drop_l)
        rear_sp = measured.get("rear_spacing", float(pos["lo"][1] - neg["hi"][1]))
        drop_t = measured.get("dropout_thickness", float(pos["hi"][1] - pos["lo"][1]))
        axle = np.array([float(lm["rear_axle"][0]), 0.0, float(lm["rear_axle"][1])]) if lm.get("rear_axle") else np.array([
            0.5 * (neg["center"][0] + pos["center"][0]), 0.0, 0.5 * (neg["center"][2] + pos["center"][2])
        ])
        p_dl = np.array([axle[0], float(neg["hi"][1]), axle[2]])
        p_dr = np.array([axle[0], float(pos["lo"][1]), axle[2]])
        st_sp, note_sp = _eval_fields(["rear_spacing"], checks_by_field, evidence)
        items.append(_linear_3d(p_dl, p_dr, np.array([-34.0, 0.0, -24.0]), f"后叉净开档 {_fmt(rear_sp)} mm{note_sp}", st_sp, text_extra=8.0))

        st_dt, note_dt = _eval_fields(["dropout_thickness"], checks_by_field, evidence)
        p_out = np.array([axle[0], float(pos["hi"][1]), axle[2]])
        items.append(_leader_3d(p_out, np.array([-20.0, 28.0, 20.0]), f"后叉片厚 {_fmt(drop_t)} mm{note_dt}", st_dt))

        rc = float(np.linalg.norm(axle - bb_c))
        if rc > 50.0:
            exp_rc = math.hypot(float(lm["rear_axle"][0]) - float(lm["bb"][0]), float(lm["rear_axle"][1]) - float(lm["bb"][1])) if (lm.get("rear_axle") and lm.get("bb")) else None
            if exp_rc is None:
                st_rc, note_rc = "uncertain", ""
            elif abs(rc - exp_rc) <= 0.8:
                st_rc, note_rc = "match", ""
            else:
                st_rc, note_rc = "mismatch", f" (图{_fmt(exp_rc)})"
            items.append(_linear_3d(bb_c, axle, np.array([0.0, 0.0, -58.0]), f"后中心距 RC {_fmt(rc)}{note_rc}", st_rc, text_extra=8.0))

        bb_drop = float(bb_c[2] - axle[2])
        if abs(bb_drop) >= 2.0:
            exp_drop = (float(lm["bb"][1]) - float(lm["rear_axle"][1])) if (lm.get("rear_axle") and lm.get("bb")) else None
            if exp_drop is None:
                st_bd, note_bd = "uncertain", ""
            elif abs(bb_drop - exp_drop) <= 0.8:
                st_bd, note_bd = "match", ""
            else:
                st_bd, note_bd = "mismatch", f" (图{_fmt(abs(exp_drop))})"
            items.append(_linear_3d(np.array([bb_c[0], 0.0, axle[2]]), bb_c, np.array([52.0, 0.0, 0.0]), f"五通落差 {_fmt(abs(bb_drop))}{note_bd}", st_bd))

    # Build lookup from member name -> drawing spec for tube comparison
    member_specs = {}
    for idx, mem in enumerate(side.get("members") or [], 1):
        mname = f"{idx:02d} {mem.get('name', '')}"
        sec_key = mem.get("section") or mem.get("section_key") or mem.get("role", "")
        sec = sections.get(sec_key) or {}
        w_exp = mem.get("width_mm") or sec.get("width") or mem.get("diameter_mm") or sec.get("od")
        h_exp = mem.get("height_mm") or sec.get("height") or w_exp
        formed = mem.get("formed_wall_sections")
        h_range = None
        if formed and formed.get("stations"):
            hs = [float(s["height_mm"]) for s in formed["stations"] if "height_mm" in s]
            if hs:
                h_range = (min(hs), max(hs))
        member_specs[mname] = {"w": w_exp, "h": h_exp, "h_range": h_range, "assumed": _is_assumed(mem.get("profile_evidence"))}

    extrusion_meta = {f"Drawing extrusion {i}": ext for i, ext in enumerate(plan.get("profile_extrusions") or [], 1)}

    # ------------------------------------------------------------------
    # 5. EVERY OTHER 3D PART (compare 3D measured geometry vs 2D drawing target!)
    # ------------------------------------------------------------------
    handled_stays = set()
    for name, p_info in part_map.items():
        low = name.lower()
        if any(k in low for k in ("head tube", "bottom bracket", "seat tube", "dropout", "头管", "五通", "座管", "后叉片")):
            continue

        # Stay bridges
        if "bridge" in low or "桥" in name:
            idx_num = "".join(ch for ch in name if ch.isdigit()) or "1"
            bw = measured.get(f"bridge_{idx_num}_od", float(p_info["hi"][2] - p_info["lo"][2]))
            bh = measured.get(f"bridge_{idx_num}_hole")
            b_fields = [f"bridge_{idx_num}_od"] + ([f"bridge_{idx_num}_hole"] if bh is not None else [])
            st_b, note_b = _eval_fields(b_fields, checks_by_field, evidence)
            txt = f"后叉桥 Ø{_fmt(bw)}" + (f" 孔Ø{_fmt(bh)}" if bh is not None else "") + note_b
            surf = _nearest_surface_point(p_info, [p_info["center"][0], 0.0, p_info["hi"][2]])
            items.append(_leader_3d(surf, np.array([-18.0, 24.0, 32.0]), txt, st_b))
            continue

        # Extrusions / custom programs / collars
        if "extrusion" in low or "program" in low or "collar" in low or "耳板" in name or "台阶" in name:
            thick_y = float(p_info["hi"][1] - p_info["lo"][1])
            dx = float(p_info["hi"][0] - p_info["lo"][0])
            dz = float(p_info["hi"][2] - p_info["lo"][2])
            ext = extrusion_meta.get(name)
            if ext:
                reg = ext.get("registration") or {}
                if _is_assumed(reg) or _is_assumed(ext.get("reason")):
                    st_e = "uncertain"
                else:
                    idx_num = "".join(ch for ch in name if ch.isdigit()) or "1"
                    st_e, _ = _eval_fields([f"drawing_extrusion_{idx_num}_thickness"], checks_by_field, evidence)
            else:
                # Custom cad_programs with assumptions or unverified thickness -> yellow (uncertain)
                st_e = "uncertain"
            surf = _nearest_surface_point(p_info, p_info["center"])
            y_sign = 1.0 if surf[1] >= 0 else -1.0
            items.append(_leader_3d(
                surf, np.array([-24.0, y_sign * 30.0, 22.0]),
                f"{name} ({_fmt(dx)}×{_fmt(dz)}×厚{_fmt(thick_y)})",
                st_e,
            ))
            continue

        # Stays & Main/Brace tubes
        is_stay = any(k in low for k in ("chain", "seatstay", "seat stay", "后下叉", "后上叉"))
        base_key = name[:-2].strip() if (is_stay and name.endswith((" L", " R"))) else name
        if is_stay:
            if base_key in handled_stays:
                continue
            is_chain = ("chain" in low or "后下叉" in name)
            if is_chain and name.endswith(" L") and f"{base_key} R" in part_map:
                continue
            if (not is_chain) and name.endswith(" R") and f"{base_key} L" in part_map:
                continue
            handled_stays.add(base_key)

        tm = _measure_tube_mesh(p_info)
        w, h = tm["width_y"], tm["height_xz"]
        spec = member_specs.get(base_key)
        note_m = ""
        if not spec or spec.get("w") is None:
            st_m = "uncertain"
        elif spec.get("assumed"):
            st_m = "uncertain"
        else:
            w_exp = float(spec["w"])
            h_exp = float(spec["h"])
            w_ok = abs(w - w_exp) <= max(1.8, w_exp * 0.12)
            if spec.get("h_range"):
                h_lo, h_hi = spec["h_range"]
                h_ok = (h_lo - 2.0) <= h <= (h_hi + 2.0)
            else:
                h_ok = abs(h - h_exp) <= max(1.8, h_exp * 0.12)
            if w_ok and h_ok:
                st_m = "match"
            else:
                st_m = "mismatch"
                note_m = f" (图{_fmt(h_exp)}×{_fmt(w_exp)})"

        sec_txt = f"Ø{_fmt(0.5 * (w + h))}" if abs(w - h) < 0.8 else f"{_fmt(h)}×{_fmt(w)}"
        if is_stay:
            surf = _nearest_surface_point(p_info, tm["mid_center"])
            y_dir = 1.0 if surf[1] >= 0 else -1.0
            z_dir = -26.0 if ("chain" in low or "后下叉" in name) else 28.0
            items.append(_leader_3d(surf, np.array([-14.0, y_dir * 34.0, z_dir]), f"{base_key} {sec_txt}{note_m}", st_m))
        else:
            c = tm["mid_center"]
            is_upper = ("top" in low or "upper" in low or "上管" in name or c[2] > 0.5 * (lo_all[2] + hi_all[2]))
            probe = np.array([c[0], 0.0, c[2] + (h * 0.5 if is_upper else -h * 0.5)])
            surf = _nearest_surface_point(p_info, probe)
            off = np.array([0.0, 22.0, 34.0]) if is_upper else np.array([16.0, -24.0, -34.0])
            items.append(_leader_3d(surf, off, f"{name} {sec_txt}{note_m}", st_m))

    return items
