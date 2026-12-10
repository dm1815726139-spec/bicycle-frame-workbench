"""Construct and measure accessories from drawing-local section and elevation evidence."""
import math

import FreeCAD as App
import Part

import cad_kernel as cad


def vector_xz(pair):
    x, z = (float(n) for n in pair)
    if not all(math.isfinite(n) for n in (x, z)):
        raise ValueError("Non-finite fitting location")
    return App.Vector(x, 0, z)


def direction(pair):
    axis = vector_xz(pair)
    if axis.Length < 1e-8:
        raise ValueError("Missing fitting axis")
    return axis / axis.Length


def fitting_specs(plan):
    counts = {}
    for item in plan.get("fittings", []):
        kind = item["kind"]
        if kind=='eye_mount_plate':
            continue  # One drawing item creates a pair of separately measured plates.
        if kind=='seat_mouth_slot':
            continue  # This feature is machined into the seat tube itself.
        if kind in ("cable_guide","dual_cable_guide"):
            section = item["member_section"]
            hand=item.get("host_side")
            foot = vector_xz(item["axis_foot_xz"])
            candidates = []
            for index, member in enumerate(plan["side"]["members"], 1):
                if member.get("section") != section or (member["role"] in ("seatstay","chainstay")) != (hand in ("L","R")):
                    continue
                if item.get("member_role") and member["role"]!=item["member_role"]:
                    continue
                path = [vector_xz(pt) for pt in member["path"]]
                for a, b in zip(path, path[1:]):
                    delta = b - a
                    t = max(0., min(1., (foot-a).dot(delta)/delta.dot(delta)))
                    candidates.append(((a + delta*t - foot).Length, f"{index:02d} {member['name']}"+(f" {hand}" if hand else "")))
            if not candidates:
                raise ValueError(f"Missing cable guide support for section {section!r}")
            support = min(candidates)[1]
            prefix = "Dual cable guide" if kind=="dual_cable_guide" else "Cable guide"
        elif kind == "seat_clamp":
            support, prefix = "Seat tube", "Seat collar"
        else:
            raise ValueError(f"Unsupported drawing fitting {kind!r}")
        counts[kind] = counts.get(kind, 0) + 1
        yield f"{prefix} {counts[kind]}", item, support


def sleeve(center, axis, length, outer, inner):
    if not all(math.isfinite(v) for v in (length, outer, inner)) or length <= 0 or not 0 < inner < outer:
        raise ValueError("Invalid dimensions for drawing sleeve")
    half = axis * (length / 2)
    return cad.tube(center-half, center+half, outer, (outer-inner)/2)


def _guide_basis(item, support):
    flat=direction(item['axis_xz'])
    normal=App.Vector(-flat.z,0,flat.x)
    foot=vector_xz(item['axis_foot_xz'])
    if not item.get('host_side'):
        return foot,flat,normal,App.Vector(0,1,0)
    # Register the side station to this specific L/R solid. Two transverse
    # sections give the local plan-view slope without assuming a stock spacing.
    def center_y(p):
        b=support.BoundBox
        ray=Part.makeLine(App.Vector(p.x,b.YMin-2,p.z),App.Vector(p.x,b.YMax+2,p.z))
        points=[v.Point.y for v in support.section(ray).Vertexes]
        if len(points)<2:
            raise ValueError("走线座的侧视站位未穿过选定叉管的两侧管壁，请核对路线。")
        return (min(points)+max(points))/2
    step=min(2.,float(item['length_mm'])/4)
    slope=(center_y(foot+flat*step)-center_y(foot-flat*step))/(2*step)
    axis=flat+App.Vector(0,slope,0); axis.normalize()
    foot.y=center_y(foot)
    lateral=normal.cross(axis)
    if item.get('stepped_profile'):
        # A curved or swept stay can have an actual section centre displaced from
        # its side-view polyline. Register section offsets to the physical section.
        # Leave the original side-view station in the separate readback.
        w,h=item['host_section_wh_mm']
        extent=2*max(w,h)+20
        plane=Part.makePlane(extent,extent,foot,axis)
        plane.translate(foot-plane.BoundBox.Center)
        loop=support.section(plane)
        points=[p for edge in loop.Edges for p in edge.discretize(Deflection=.02)]
        if not points:
            raise ValueError("Cannot section the specified guide host at its side station")
        for basis,expected in ((lateral,w),(normal,h)):
            vals=[(p-foot).dot(basis) for p in points]
            lo,hi=min(vals),max(vals)
            if abs(hi-lo-expected)>max(1.,.06*expected):
                raise ValueError("Actual stay section differs from the measured guide section")
            foot+=basis*((hi+lo)/2)
    return foot,axis,normal,lateral


def cable_guide(item, support, label, notes):
    foot,axis,normal,lateral = _guide_basis(item,support)
    dy, dz = map(float, item["section_center_offsets_mm"])
    center = foot + lateral*dy + normal*dz
    length, outer, inner = (float(item[k]) for k in ("length_mm", "od_mm", "id_mm"))
    # The side symbol fixes the longitudinal station. Its radial displacement is
    # diagrammatic; the tube cross-section explicitly locates the bore in Y and Z.
    half = axis*(length/2)
    line = Part.makeLine(center-half, center+half)
    distance, points, _ = line.distToShape(support)
    if not points or distance <= 1e-7:
        raise ValueError(f"{label}: section places the guide axis inside its supporting wall")
    bore_pt, skin_pt = points[0]
    outward = (bore_pt - skin_pt) / distance
    # A small fit to the measured wall reconciles an idealized tube section with
    # the section drawn at this station. A large difference signals bad registration.
    correction = outer/2-distance
    if abs(correction) > outer/4:
        raise ValueError(f"{label}: section center requires a {correction:.3f} mm shift to reach the tube")
    center += outward*correction
    if item.get("stepped_profile"):
        from frame_stepped_guides_cad import stepped_shape
        shape = stepped_shape(center,axis,lateral,normal,item)
    else:
        shape = sleeve(center, axis, length, outer, inner)
    if abs(correction) > .01:
        notes.append(f"{label}：剖面上的孔心位置按实建管面法向微调 {correction:+.3f} mm，以贴合管壁。")
    if not item.get("lateral_sign_confirmed"):
        notes.append(f"{label}：按截面图示左右安装；整车左右手性缺少定位证据。")
    return shape


def collar_dimensions(item, params):
    stock_id = float(item["bore_mm"])
    wall = float(item["outer_radius_mm"]) - stock_id/2
    bore = float(params["seat_od"])
    return bore+2*wall, bore


def _ear_collar(item,params):
    od,bore=collar_dimensions(item,params)
    z=direction(item['axis_xz']); x=App.Vector(z.z,0,-z.x)
    origin=vector_xz(item['center_xz']); half=float(item['length_mm'])/2
    rear=vector_xz(item['rear_lug_center_xz'])-origin
    h=vector_xz(item['ear_hole_center_xz'])-origin
    # Keep ear stand-off from the bore as its parameter changes.
    shift=(bore-float(item['bore_mm']))/2
    ux,uz=rear.dot(x)-shift,rear.dot(z); hx,hz=h.dot(x)-shift,h.dot(z)
    gap=float(item['ear_gap_assumed_mm']); gauge=float(item['strip_thickness_mm']); r=float(item['rear_outer_radius_mm'])
    if min(half,r,gap,gauge,bore)<=0 or not ux<0:
        raise ValueError('座箍耳片参数无效。')
    y_axis=App.Vector(0,1,0)
    ring=Part.makeCylinder(od/2,2*half,App.Vector(0,0,-half))
    ring=ring.cut(Part.makeBox(od,gap,2*half+2,App.Vector(-od,-gap/2,-half-1)))
    for y0 in (-gap/2-gauge,gap/2):
        rear_arc=Part.makeCylinder(r,gauge,App.Vector(ux,y0,uz),y_axis)
        tab=Part.makeBox(-ux,gauge,2*r,App.Vector(ux,y0,uz-r))
        ring=ring.fuse(rear_arc.fuse(tab))
    hole_radius=float(item['ear_hole_diameter_mm'])/2
    ring=ring.cut(Part.makeCylinder(bore/2,2*half+2,App.Vector(0,0,-half-1)))
    ring=ring.cut(Part.makeCylinder(hole_radius,od,App.Vector(hx,-od/2,hz),y_axis))
    if 'ear_relief_width_mm' in item:
        width=float(item['ear_relief_width_mm']); end=vector_xz(item['ear_relief_end_xz'])-origin
        xmax=end.dot(x)-shift
        if xmax>hx:
            ring=ring.cut(Part.makeBox(xmax-hx,od,width,App.Vector(hx,-od/2,hz-width/2)))
    ring=ring.removeSplitter()
    ring.Placement=App.Placement(origin,App.Rotation(App.Vector(0,1,0),math.degrees(math.atan2(z.x,z.z))))
    return ring


def _slot_axes(item,params):
    top=vector_xz(item['center_xz']); z=direction(item['axis_xz']); x=App.Vector(z.z,0,-z.x)
    sign=-1 if item['wall_side']=='rear' else 1
    shift=sign*(params['seat_od']-item['bore_mm'])/2
    return top,x,z,sign,shift


def machine_seat_slot(seat,plan,params,notes):
    for item in plan.get('fittings',[]):
        if item['kind']!='seat_mouth_slot':continue
        top,x,z,sign,shift=_slot_axes(item,params); span=float(item['assumed_cut_span_mm'])
        def vertex(u,axial):return top+x*(u+shift)+z*axial+App.Vector(0,-span/2,0)
        lip,edge,mid,tip=item['slot_profile_uz']
        a=vertex(lip[0],1); b=vertex(*edge); c=vertex(*tip)
        outside=tip[0]+sign*(float(item['relief_radius_mm'])+2)
        d=vertex(outside,tip[1]); e=vertex(outside,1)
        edges=[Part.makeLine(a,b),Part.Arc(b,vertex(*mid),c).toShape(),Part.makeLine(c,d),Part.makeLine(d,e),Part.makeLine(e,a)]
        cutter=Part.Face(Part.Wire(edges)).extrude(App.Vector(0,span,0))
        machined=seat.cut(cutter)
        if seat.Volume-machined.Volume<1e-3 or len(machined.Solids)!=1 or not machined.isValid():
            raise ValueError('座口槽与座管壁未正确相交，请检查管口端点与选定侧。')
        seat=machined.removeSplitter()
        notes.extend(item.get('assumptions',[]))
    return seat


def make_fittings(plan, params, parts, notes):
    supports = dict(parts)
    result = []
    for label, item, host in fitting_specs(plan):
        support = supports[host]
        if item["kind"] == "dual_cable_guide":
            from frame_paired_guides_cad import make_paired_guide
            shape=make_paired_guide(item,support)
        elif item["kind"] == "cable_guide":
            shape = cable_guide(item, support, label, notes)
        elif item.get('ear_hole_diameter_mm'):
            shape=_ear_collar(item,params)
        else:
            outer, bore = collar_dimensions(item, params)
            shape = sleeve(vector_xz(item["center_xz"]), direction(item["axis_xz"]),
                           float(item["length_mm"]), outer, bore)
            notes.append(f"{label}：重建座管夹的圆筒包络；开缝、侧耳的横向尺寸与紧固件位置缺少图据。")
        if len(shape.Solids) != 1 or not shape.isValid() or shape.Volume <= 0:
            raise ValueError(f"Invalid drawing fitting {label}")
        gap = shape.distToShape(support)[0]
        if gap > .1:
            raise ValueError(f"{label} does not contact {host}: {gap:.3f} mm apart")
        result.append((label, shape))
        notes.extend(item.get("assumptions", []))
    from frame_eye_mounts_cad import make_mounts
    return result+make_mounts(plan,params,parts,notes)


def measure_fittings(plan, params, shapes):
    """Read named B-rep faces and support distances from the reopened STEP."""
    checks = []
    for label, item, host in fitting_specs(plan):
        if item["kind"]=="dual_cable_guide":
            from frame_paired_guides_cad import measure_paired_guide
            checks.extend(measure_paired_guide(shapes[label],item,shapes[host],label))
            continue
        axis = (_guide_basis(item,shapes[host])[1] if item['kind']=='cable_guide'
                else direction(item["axis_xz"]))
        shape = shapes[label]
        faces = [f.Surface for f in shape.Faces if f.Surface.TypeId == "Part::GeomCylinder"
                 and abs(f.Surface.Axis.dot(axis)) > .99999]
        if len(faces) < 2:
            raise ValueError(f"Missing bore or concentric exterior surface on reopened {label}")
        radii = [s.Radius for s in faces]
        stations = [v.Point.dot(axis) for v in shape.Vertexes]
        if item["kind"] == "cable_guide":
            od, bore = float(item["od_mm"]), float(item["id_mm"])
        else:
            od, bore = collar_dimensions(item, params)
        for feature, expected, measured, tolerance in (
                ("bore", bore, 2*min(radii), .08), ("outside diameter", od, 2*max(radii), .08),
                ("length", float(item["length_mm"]), max(stations)-min(stations), .08),
                (f"gap to {host}", 0., shape.distToShape(shapes[host])[0], .1)):
            checks.append({"field":f"{label} {feature}", "expected":round(expected,5),
                           "measured":round(measured,5), "unit":"mm", "passed":abs(measured-expected)<=tolerance})
        if item.get("stepped_profile"):
            from frame_stepped_guides_cad import stepped_measurements
            _,guide_axis,normal,lateral=_guide_basis(item,shapes[host])
            for row in stepped_measurements(shape,guide_axis,lateral,normal,item):
                checks.append({**row,"field":f"{label} {row['field']}"})
        if item.get('ear_hole_diameter_mm'):
            # Distinct transverse cylinders delineate the punched hole and the
            # rounded back of each ear. Use the reimported B-rep surfaces.
            transverse=[f.Surface for f in shape.Faces if f.Surface.TypeId=='Part::GeomCylinder'
                        and abs(f.Surface.Axis.y)>.99999]
            for field,expected in [('ear hole',item['ear_hole_diameter_mm']),('ear outside',2*item['rear_outer_radius_mm'])]:
                measured=min((2*s.Radius for s in transverse),key=lambda d:abs(d-expected),default=0.)
                checks.append({'field':f'{label} {field}','expected':expected,'measured':round(measured,5),'unit':'mm',
                               'passed':abs(measured-expected)<.08})
    for item in plan.get('fittings',[]):
        if item['kind']!='seat_mouth_slot':continue
        shape=shapes['Seat tube']; top,x,z,sign,shift=_slot_axes(item,params)
        _,edge,mid,tip=item['slot_profile_uz']
        points=[top+x*(u+shift)+z*axial for u,axial in (edge,mid,tip)]
        expected_center=Part.Arc(*points).toShape().Curve.Center
        # A rounded relief must be present on the expected side and at its lip
        # station. A same-radius fillet elsewhere cannot credit this operation.
        radii=[]
        for face in shape.Faces:
            surf=face.Surface
            if surf.TypeId!='Part::GeomCylinder' or abs(surf.Axis.y)<.9999:continue
            delta=surf.Center-expected_center
            if math.hypot(delta.dot(x),delta.dot(z))>.15:continue
            depth=-(surf.Center-top).dot(z)+surf.Radius
            radii.append((depth,surf.Radius))
        depth,radius=min(radii,key=lambda pair:abs(pair[0]-item['slot_depth_mm']),default=(0.,0.))
        for field,expected,measured in [('depth',item['slot_depth_mm'],depth),('tip radius',item['relief_radius_mm'],radius)]:
            checks.append({'field':'Seat tube mouth slot '+field,'expected':expected,'measured':round(measured,5),'unit':'mm',
                           'passed':abs(measured-expected)<.12})
    from frame_eye_mounts_cad import measure_mounts
    return checks+measure_mounts(plan,params,shapes)


def registration_readback(plan,shapes):
    """Report both source-view constraints independently of the connectivity gate."""
    results=[]
    for name,item,host in fitting_specs(plan):
        if item['kind']!='cable_guide' or 'side_center_xz' not in item:continue
        foot,axis,normal,lateral=_guide_basis(item,shapes[host]); dy,dz=item['section_center_offsets_mm']
        from_end=foot+lateral*dy+normal*dz
        shape=shapes[name]
        surfaces=[f.Surface for f in shape.Faces if f.Surface.TypeId=='Part::GeomCylinder'
                  and abs(f.Surface.Axis.dot(axis))>.99999]
        if not surfaces:continue
        anchor=min(surfaces,key=lambda s:s.Radius).Center
        stations=[v.Point.dot(axis) for v in shape.Vertexes];station=(min(stations)+max(stations))/2
        actual=anchor+axis*(station-anchor.dot(axis)); side=vector_xz(item['side_center_xz'])
        both=App.Vector(side.x,from_end.y,side.z); half=axis*(item['length_mm']/2)
        dist=Part.makeLine(both-half,both+half).distToShape(shapes[host])[0]
        results.append({'component':name,'support':host,'side_expected_xz_mm':item['side_center_xz'],
                        'host_side':item.get('host_side'),'host_station_y_mm':round(foot.y,4),
                        'rider_right_is_negative_y':plan['side'].get('lateral_axis')=='positive_y_rider_left',
                        'end_lateral_observed':bool(item.get('lateral_sign_confirmed')),
                        'step_local_lateral_mm':round((actual-foot).dot(lateral),4),
                        'step_axis_center_xyz_mm':[round(v,4) for v in (actual.x,actual.y,actual.z)],
                        'side_projection_error_mm':round(math.hypot(actual.x-side.x,actual.z-side.z),4),
                        'end_expected_lateral_normal_mm':[dy,dz],
                        'end_section_adjustment_mm':round((actual-from_end).Length,4),
                        'signed_gap_if_side_xz_and_end_y_mm':round(dist-item['od_mm']/2,4),
                        'actual_surface_gap_mm':round(shape.distToShape(shapes[host])[0],4)})
    return results
