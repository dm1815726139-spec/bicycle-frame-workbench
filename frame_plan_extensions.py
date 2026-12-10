"""Drawing operations submitted by the model alongside the structural frame proposal."""
import copy
import math
from frame_eye_links import EYE_LINK_SCHEMA, eye_link_refs, resolve_eye_links
from frame_pivot_carriers import PIVOT_SCHEMA, pivot_refs, resolve_pivot_carriers
from frame_agent_plan import _schema
from frame_drawing_drills import RADIAL_DRILL_SCHEMA, drill_refs, resolve_drills
from frame_drawing_turns import TURNED_PART_SCHEMA, turned_refs, resolve_turned_parts
from frame_drawn_tube_sections import DRAWN_SECTION_SCHEMA, section_refs, resolve_drawn_sections
from frame_profile_extrusions import PROFILE_EXTRUSION_SCHEMA, resolve_extrusions
from frame_cad_programs import CAD_PROGRAM_SCHEMA, resolve_programs, program_refs


SCHEMAS={"pivot_carriers":PIVOT_SCHEMA,"eye_links":EYE_LINK_SCHEMA,"profile_extrusions":PROFILE_EXTRUSION_SCHEMA,"turned_parts":TURNED_PART_SCHEMA,
         "radial_drills":RADIAL_DRILL_SCHEMA,"drawn_tube_sections":DRAWN_SECTION_SCHEMA,"cad_programs":CAD_PROGRAM_SCHEMA}
PREFIXES={"pivot_carriers":"pivot","eye_links":"eye-link","profile_extrusions":"profile","turned_parts":"turned","radial_drills":"drill",
          "drawn_tube_sections":"section","cad_programs":"program"}
DESCRIPTIONS={
    "pivot_carriers":"有原图两个视向支持的偏心枢轴套、配对衬套及孔板",
    "eye_links":"主视安装、由两眼和轴向宽长宽尺寸配准的弹簧组件",
    "profile_extrusions":"等厚轮廓件",
    "turned_parts":"轴对称车削件，每个有据的安装位分别提交",
    "radial_drills":"已定位在宿主管件上的径向钻孔",
    "drawn_tube_sections":"用图示真实闭环替换指定直管的近似截面",
    "cad_programs":"由建模模型提交的通用几何程序，可组合任意平面上的轮廓拉伸、旋转、扫掠、放样、局部布尔切除",
}


def array_schema(key):
    return {"type":"array","maxItems":24,"items":SCHEMAS[key],
            "description":DESCRIPTIONS[key]+"。修订时只替换这一类，显式 [] 可清除。"}


def _extrusion_refs(proposal):
    return [*proposal["outline"],*(e for loop in proposal["holes"] for e in loop),
            *(proposal[key] for key in ('span','axis') if key in proposal),*proposal.get("hand_labels",[])]


def validate_extensions(extensions):
    refs=set()
    readers={"pivot_carriers":pivot_refs,"eye_links":eye_link_refs,"profile_extrusions":_extrusion_refs,"turned_parts":turned_refs,
             "radial_drills":drill_refs,"drawn_tube_sections":section_refs,"cad_programs":program_refs}
    for key,items in extensions.items():
        if key not in readers:
            raise ValueError(f"未知的图纸操作：{key}")
        if not isinstance(items,list) or len(items)>24:
            raise ValueError(f"{key} 须为不超过24项的数组。")
        for i,item in enumerate(items,1):
            _schema(item,SCHEMAS[key],f"{PREFIXES[key]}-{i}")
            refs.update(ref.upper().replace("#","@") for ref in readers[key](item))
    return refs


def section_sizes(side, sections):
    """Every section size the plan already registered, for the tube/plate reading guard."""
    known=[]
    for key, value in (sections or {}).get("values", {}).items():
        if any(tag in key for tag in ("od", "width", "height", "dia", "bore", "spacing")):
            known.append((key, value))
    for key, value in (side or {}).get("dimensions", {}).items():
        if isinstance(value, (int, float)) and any(tag in key for tag in ("od", "width", "height", "dia", "bore")):
            known.append((key, value))
    return known


def resolve_extensions(path,side,sections,proposal,*,restoring=False):
    """Apply explicitly selected finished sections before registering operations on their hosts."""
    resolved={}
    if proposal.get('cad_programs'):
        resolved['cad_programs']=resolve_programs(path,proposal['cad_programs'],
            unit_scale=side.get('drawing_unit_to_mm',1),known=section_sizes(side,sections))
    if proposal.get("pivot_carriers"):
        resolved["pivot_carriers"]=resolve_pivot_carriers(path,side,proposal["pivot_carriers"])
    if proposal.get("eye_links"):
        resolved["eye_links"]=resolve_eye_links(path,side,proposal["eye_links"])
    tube_sections=proposal.get("drawn_tube_sections")
    if tube_sections:
        specs=resolve_drawn_sections(path,side,tube_sections,sections)
        if len(specs)!=len(tube_sections):
            raise ValueError("未能逐项配准提交的管截面。")
        for spec in specs:
            member=side["members"][spec["member_index"]-1]
            member.update(draft_section_mm=spec["draft_section_mm"],width_mm=spec["width_mm"],
                          height_mm=spec["height_mm"],wall_mm=spec["wall_mm"])
        resolved["drawn_tube_sections"]=specs
    for key in ("profile_extrusions","turned_parts","radial_drills"):
        items=proposal.get(key)
        if not items:
            continue
        if key=="profile_extrusions":
            values=resolve_extrusions(path,side,items)
        elif key=="turned_parts":
            values=resolve_turned_parts(path,side,items)
        else:
            values=resolve_drills(path,side,sections,items,enforce_direction=not restoring)
        if len(values)!=len(items):
            raise ValueError(f"{key} 的原图引用没有逐项得到唯一解。")
        resolved[key]=values
    return resolved


def extension_summary(plan):
    summary={}
    for key in SCHEMAS:
        rows=[]
        for i,item in enumerate(plan.get(key,[]),1):
            row={k:item[k] for k in ("name","host","member_index","registration","thickness_mm",
                                      "diameter_mm","width_mm","height_mm","wall_mm","draft_section_mm",
                                      "source_constraints","assumptions") if k in item}
            row["id"]=f"{PREFIXES[key]}-{i}"
            if key=="profile_extrusions":
                row["through_holes"]=len(item["holes"])
            if key=="eye_links":
                row.update(eye_distance_mm=item["eye_distance_mm"],
                           eye_widths_mm=[eye["width"] for eye in item["eyes"]],
                           spring_wire_diameter_mm=2*item["spring_wire_radius_mm"])
            if key=="pivot_carriers":
                row.update(center_distance_mm=item["center_distance_mm"],sleeve_width_mm=item["sleeve_width"],
                           sleeve_od_mm=item["sleeve_od"],sleeve_id_mm=item["sleeve_id"])
            rows.append(row)
        summary[key]=rows
    return summary


FORMING_CHOICE_SCHEMA={"type":"object","additionalProperties":False,
    "properties":{"bridge":{"type":"string"},"candidate":{"type":"string"},
                  "station_basis":{"type":"string","enum":["developed","section","defer"]},
                  "reason":{"type":"string","minLength":1,"maxLength":600}},
    "required":["bridge","candidate","station_basis","reason"]}


def formed_station_cards(feature_items):
    cards=[]
    for uid,(category,plate) in feature_items.items():
        if category!="bridge":
            continue
        for entry in plate.get("forming_candidates",[]):
            card={k:entry[k] for k in ("kind","drawing_station_mm","side_station_mm",
                  "station_delta_mm","handles","source_refs","basis","evidence","anchor_handles") if k in entry}
            card.setdefault("source_refs",[{"handle":h} for h in entry["handles"]])
            rib=entry["options"]["developed"]
            card.update(proposal={"bridge":uid,"candidate":entry["id"]},station_basis_choices=["developed","section","defer"],
                        width_mm=rib["width_mm"],length_mm=round(math.dist(*rib["ends_xyz"])+rib["width_mm"],5),
                        rise_mm=rib["rise_mm"],evidence_to_check=entry.get("reason",""),
                        instruction="两图站位有偏差。可用展开端形站位 developed、剖面凸弧站位 section 或暂缓 defer。请说明依据。")
            cards.append(card)
    return cards


def select_formed_bridges(feature_items,included,choices):
    if not isinstance(choices,list) or len(choices)>48:
        raise ValueError("formed_plate_choices 应是最多48项的数组。")
    bridges={k:copy.deepcopy(feature_items[k][1]) for k in included if feature_items[k][0]=="bridge"}
    for uid,bridge in bridges.items():
        if bridge.get("forming_candidates"):
            bridge["source_feature_id"]=uid
    seen=set()
    for choice in choices:
        _schema(choice,FORMING_CHOICE_SCHEMA,"formed_plate_choices")
        uid,uid_rib,basis=choice["bridge"],choice["candidate"],choice["station_basis"]
        if not choice["reason"].strip() or (uid,uid_rib) in seen:
            raise ValueError("每处候选只可选择一次，并说明如何处理两视图的位置差。")
        seen.add((uid,uid_rib))
        category,source=feature_items.get(uid,(None,{}))
        candidate=next((entry for entry in source.get("forming_candidates",[]) if entry["id"]==uid_rib),None)
        if category!="bridge" or candidate is None or (uid not in bridges and basis!="defer"):
            raise ValueError("压筋选择与本图的桥板候选不符；要构建该压筋，请同时选中对应桥板。")
        if basis=="defer":
            continue
        rib=copy.deepcopy(candidate["options"][basis])
        rib.update(forming_candidate=uid_rib,station_basis=basis)
        bridges[uid].setdefault("press_ribs",[]).append(rib)
        bridges[uid].setdefault("assumptions",[]).append(f"{uid_rib} 两图站位差 {candidate['station_delta_mm']:.3f} mm，"
                +("按展开图" if basis=="developed" else "按剖面图")+"定位。"+choice["reason"])
    return list(bridges.values())
