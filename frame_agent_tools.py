"""Model-led drawing interpretation. The online catalog has no automatic frame planner."""
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import time
import uuid

from build import model_lock
from frame_assistant import extended_path
from frame_agent_evidence import SURVEY_SCHEMA, sketch_evidence
from frame_agent_plan import agent_tool_arguments_schema, resolve_model_plan
from frame_confirmed_dimensions import bound_dimensions
from frame_plan_extensions import (FORMING_CHOICE_SCHEMA, SCHEMAS, PREFIXES, array_schema, extension_summary,
                                   formed_station_cards, resolve_extensions, select_formed_bridges, validate_extensions)
from frame_choice_tools import CARDS_SCHEMA, CHOICES_SCHEMA, cards, expand_choices
from frame_detail_inventory import detail_inventory
from frame_drawing_apprentice import TOPICS, discover, method_card, review_choices
from frame_source_coverage import source_evidence
from frame_source_geometry_review import review_selected_geometry
from frame_coverage_review import compare_source, inventory_page
from frame_infer_fittings import infer_fittings
from frame_infer_sections import infer_sections
from frame_new_tools import ARTIFACTS, EDITABLE, DrawingReadbackError, NewDrawingTools, _digest, _read, _save
from frame_tool_schema import INSPECT_TOOL, _tool
from frame_units import bound_unit, drawing_unit_info
from frame_workflow_gate import intake, merge_sources, review_pipeline


def tool(name, description, properties, required=()):
    item = _tool(name, description, properties)
    if required:
        item["function"]["parameters"]["required"] = list(required)
    return item


ID = {"type":"string","pattern":"^(current|[0-9a-f]{64})$","description":"已提交方案的 SHA，或 current 指向本会话当前方案。"}
IDS = {"type":"array","uniqueItems":True,"items":{"type":"string"}}
PLAN_ARGUMENTS=agent_tool_arguments_schema()
PLAN_ARGUMENTS["properties"].update(base_plan_sha256=ID,**{k:array_schema(k) for k in SCHEMAS})
PLAN_ARGUMENTS.pop("required")
PLAN_ARGUMENTS["anyOf"]=[{"required":["proposal"]},*({"required":["base_plan_sha256",k]} for k in SCHEMAS)]
EVIDENCE_REVIEW = {"type":"array","items":{"type":"object","additionalProperties":False,
    "properties":{"id":{"type":"string","description":"填写 inspect_frame_details(family='coverage') 返回的原图条目 id。"},
        "decision":{"type":"string","enum":["linked","unlocated","omitted","not_part"]},
        "reason":{"type":"string","minLength":1,"maxLength":1000},"targets":IDS},
    "required":["id","decision","reason"]},
    "description":"逐项说明原图证据与建模方案的关系。linked.targets 只填方案返回的 review_targets 的键，附件须同时选中。未定位用 unlocated，省略用 omitted，参考信息用 not_part，这三种不填 targets。"}
inspect_tool=copy.deepcopy(INSPECT_TOOL)
for filter_name in ("kind","linetype","layer","text","near","near_on","radius","format"):
    inspect_tool["function"]["parameters"]["properties"][filter_name]=SURVEY_SCHEMA[filter_name]
TOOLS = [
    {"type":"function","function":{"name":"frame_evidence_cards",
        "description":"首次读图优先使用。按原图给出紧凑几何候选、实测坐标、截面文字及可引用的句柄，由你判断连接与角色。",
        "parameters":CARDS_SCHEMA}},
    {"type":"function","function":{"name":"submit_frame_choices",
        "description":"按证据卡上的短码提交你选择的基准、逐根管路和截面，并说明判断和未知项。与完整方案使用同一原图验证器。",
        "parameters":CHOICES_SCHEMA}},
    tool("survey_drawing","浏览原图。annotations 找尺寸，dimension_targets 追查尺寸界点。point_relations 核对原图点的横纵偏差和距离，判断是否同高或重合；trace_outline 检查选定的边是否构成闭合轮廓。两者均可在提交主体方案前调用。",SURVEY_SCHEMA),
    inspect_tool,
    tool("inspect_frame_details","按原图清点加工或焊接注记和局部图块，按 WCS 范围查看几何。提交主体后可用 plan_sha256=current 查看有多视图依据的可建附件、安装方法及待核对项。",{
        "family":{"type":"string","enum":["overview","notes","blocks","coverage","methods","projection","measurements"],
                  "description":"coverage 返回证据清单，methods 返回加工候选，projection 返回回投差异，measurements 分页读取当前实体核查原始记录。"},"plan_sha256":ID,
        "section":{"type":"string","enum":["parameter_checks","fitting_registration","connected_sets","closest_disconnections","checks"],"description":"family=measurements。checks 为详细审计；其余是重开 STEP 的测量。"},
        "item_index":{"type":"integer","minimum":0,"description":"family=measurements。读取指定记录的完整 JSON；长记录按 char_offset 续取。"},
        "char_offset":{"type":"integer","minimum":0},
        "topic":{"type":"string","enum":["overview",*TOPICS],"description":"family=methods 时使用；overview 汇总当前图纸各类加工与装配候选。"},
        "offset":{"type":"integer","minimum":0},"limit":{"type":"integer","minimum":1,"maximum":32}}),
    {"type":"function","function":{"name":"submit_frame_plan",
        "description":"把你从当前图纸得出的车架方案提交给 CAD。亲自选定基准、逐根管件的路线和截面，说明结构判断，引用先前查看过的图元。工具检核尺寸、返回可能的附件和未决项，供你决定。",
        "parameters":PLAN_ARGUMENTS}},
    tool("build_frame","逐项检查 optional_features，在 include_features 列出要建的 ID；未选项可用 exclude_reasons 按 ID 写明图纸或工程依据。acknowledge_assumptions 列出已审阅的近似项。",{
        "plan_sha256":ID,"include_features":IDS,"acknowledge_assumptions":IDS,"evidence_review":EVIDENCE_REVIEW,
        "build_scope":{"type":"string","enum":["reviewed","review_only","partial"],
                       "description":"reviewed 按已审阅结果建模。review_only 保存本批判断。partial 可先生成有图证的主体，未审阅的近似会逐项保留，可省略 acknowledge_assumptions。"},
        "formed_plate_choices":{"type":"array","maxItems":48,"items":FORMING_CHOICE_SCHEMA,
             "description":"展开轮廓和剖面凸冠的站位有偏差时，按 formed_plate 方法页的 bridge、candidate 逐项选择站位或暂缓，并填写依据。"},
        "method_decisions":{"type":"array","description":"只在图证不足或候选不属于本车时，写方法页 candidate_id 和具体理由；已经纳入的候选无需填写。",
            "items":{"type":"object","properties":{"id":{"type":"string"},"reason":{"type":"string","minLength":1,"maxLength":600}},
                     "required":["id","reason"],"additionalProperties":False}},
        "exclude_reasons":{"type":"object","description":"为未选 ID 给出省略依据，新图工作流可分批保存。",
                           "additionalProperties":{"type":"string","minLength":1,"maxLength":1000}},
        "overrides":{"type":"object","properties":{k:{"type":"number","exclusiveMinimum":0} for k in EDITABLE},
                     "additionalProperties":False}},["plan_sha256","include_features","acknowledge_assumptions"]),
    tool("verify_frame","重新打开当前方案生成的 STEP，回报实际测量、连通性及建模依据。",{"plan_sha256":ID},["plan_sha256"]),
    tool("audit_frame_details","将当前原图的局部细节与已经生成的 STEP 独立对照。查哪些孔、板、走线座有实测支持、哪些仍缺失或位置未定。按回报调整方案和附件选择。",{"plan_sha256":ID},["plan_sha256"]),
]


def plan_id(source_hash, proposal):
    data=json.dumps({"source_sha256":source_hash,"proposal":proposal},ensure_ascii=False,
                    sort_keys=True,separators=(",",":"),allow_nan=False).encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def measurement_page(output,source_sha,plan_sha,args):
    """Page stored B-rep measurements only when the original drawing, plan and STEP agree."""
    section=args.get("section","parameter_checks")
    if section not in ("parameter_checks","fitting_registration","connected_sets","closest_disconnections","checks"):
        raise ValueError("未知的 STEP 实测类别。")
    file=output/("detail_audit.json" if section=="checks" else "validation.json")
    step=output/"frame.step"
    if not file.is_file() or not step.is_file() or not plan_sha:
        raise ValueError("当前没有已核验的 STEP 和实测报告，请先运行 verify_frame。")
    data=_read(file)
    if section=="checks":
        record=data
        identity=(data.get("source_sha256"),data.get("plan_sha256"))
    else:
        decision=data.get("drawing_plan",{}).get("model_decision",{})
        identity=(decision.get("source_sha256"),decision.get("plan_sha256"))
        record=data.get("independent_step_check",{})
    step_sha=record.get("step_sha256")
    if identity!=(source_sha,plan_sha) or step_sha!=_digest(step):
        raise ValueError("原图、方案或 STEP 与实测报告不一致，请重新 verify_frame。")
    items=record.get(section,[])
    index=args.get("item_index")
    start=args.get("offset",0)
    limit=args.get("limit",10)
    char_offset=args.get("char_offset",0)
    if (type(start)!=int or start<0 or type(limit)!=int or not 1<=limit<=32 or type(char_offset)!=int or char_offset<0 or
        (index is not None and (type(index)!=int or not 0<=index<len(items))) or (index is None and char_offset)):
        raise ValueError("实测分页索引或范围无效。")
    page=dict(family="measurements",section=section,total=len(items))
    if index is None:
        keys=("id","label","status","field","passed","component","unit","expected","measured")
        page["items"]=[]
        bytes_used=0
        for i,value in enumerate(items[start:start+limit],start):
            brief={k:(v[:100] if isinstance(v,str) else v) for k,v in value.items()
                   if k in keys and isinstance(v,(str,float,int))} if isinstance(value,dict) else {}
            row={"item_index":i,**brief}
            bytes_used+=len(json.dumps(row,ensure_ascii=False).encode("utf8"))
            if bytes_used>16000 and page["items"]:break
            page["items"].append(row)
        following=start+len(page["items"])
        page["next_offset"]=following if following<len(items) else None
    else:
        raw=json.dumps(items[index],ensure_ascii=False,separators=(",",":"))
        if char_offset>len(raw):
            raise ValueError("实测记录文本偏移超过长度。")
        size=1800
        page.update(item_index=index,char_offset=char_offset,json_fragment=raw[char_offset:char_offset+size],
                    next_char_offset=char_offset+size if char_offset+size<len(raw) else None)
    return dict(ok=True,source_sha256=source_sha,plan_sha256=plan_sha,step_sha256=step_sha,evidence=page)


def _store_projection(output,temp,audit):
    from frame_projection_view import OVERLAY_FILENAME,render_projection_overlay
    projection=audit["projection_review"]
    png=temp/OVERLAY_FILENAME
    picture_sha=render_projection_overlay(projection,png)
    if picture_sha:
        projection["overlay_sha256"]=picture_sha
        archive=output/"agent_audits"
        archive.mkdir(exist_ok=True)
        snapshot=temp/"overlay_snapshot.png"
        shutil.copyfile(png,snapshot)
        os.replace(snapshot,archive/(picture_sha+".png"))
        os.replace(png,output/OVERLAY_FILENAME)
    identity={k:audit[k] for k in ("source_sha256","step_sha256","plan_sha256","decoded_dxf_sha256")}
    stored={k:v for k,v in projection.items() if k!="plot"}
    sidecar=temp/"projection_review.json"
    probe_ids={r["id"] for r in stored.get("physical_markers",[])}
    _save(sidecar,{**identity,"projection_review":stored,
                   "checks":[c for c in audit["checks"] if c["id"] in probe_ids]})
    os.replace(sidecar,output/sidecar.name)
    return stored


def recheck_projection(source,folder,expected_identity,*,stop=None,python=None,
                       confirmed_drawing_units=None,confirmed_dimensions=None):
    """Read the as-built model even when its proposal predates today's admission rules."""
    from frame_detail_audit import audit_drawing_step
    folder=Path(folder).resolve()
    if not isinstance(expected_identity,dict) or not all(expected_identity.get(k) for k in
                                                        ("source_sha256","step_sha256","plan_sha256")):
        raise ValueError("缺少绑定原图、方案与 STEP 的核验回执。")
    with model_lock(folder),tempfile.TemporaryDirectory(dir=folder.parent,prefix=".projection-") as scratch:
        temp=Path(scratch)
        actual=_read(folder/"validation.json")
        plan=actual["drawing_plan"]
        decision=plan["model_decision"]
        key=expected_identity["plan_sha256"]
        if (decision.get("plan_sha256")!=key or decision.get("provenance")!="model_submitted"
                or plan["source_sha256"]!=expected_identity["source_sha256"]
                or _digest(folder/"frame.step")!=expected_identity["step_sha256"]):
            raise ValueError("原图、已保存方案或 STEP 与当前会话不一致。")
        if not confirmed_drawing_units and decision.get("resolved_evidence",{}).get("unit_source")=="user_confirmed":
            confirmed_drawing_units={"source_sha256":plan["source_sha256"],"unit":decision["proposal"].get("drawing_units")}
        cad=FrameAgentTools(source,folder,scratch=temp,stop=stop,python=python,
                            confirmed_drawing_units=confirmed_drawing_units,confirmed_dimensions=confirmed_dimensions)
        try:
            cad._check_source()
            if cad.sha!=plan["source_sha256"]:
                raise ValueError("当前原图与生成 STEP 时使用的图纸内容不一致。")
            audit=audit_drawing_step(cad._decode(),folder,source_sha256=cad.sha,stop=stop,python=cad.python,
                                     project_outline=True,unit_resolution=cad._units())
            cad._check_source()
            if (any(audit.get(k)!=expected_identity[k] for k in ("source_sha256","plan_sha256","step_sha256"))
                    or _digest(folder/"frame.step")!=audit["step_sha256"]):
                raise ValueError("检查期间模型发生变化，请重新核对当前成果。")
            return _store_projection(folder,temp,audit)
        finally:
            cad.close()


def handles(value, fields):
    found=set()
    def visit(node):
        if isinstance(node,list):
            for item in node: visit(item)
        if isinstance(node,dict):
            for key,item in node.items():
                if key in fields:
                    for candidate in (item if isinstance(item,list) else [item]):
                        if isinstance(candidate,str) and re.fullmatch("[0-9a-fA-F]+",candidate):
                            found.add(candidate.upper())
                visit(item)
    visit(value)
    return found


def _read_occurrences(node):
    if isinstance(node,list):
        for row in node:
            yield from _read_occurrences(row)
    if isinstance(node,dict):
        pairs=[(node.get("handle"),node.get("occurrence"))]
        if isinstance(node.get("handles"),list) and isinstance(node.get("occurrences"),list):
            pairs.extend(zip(node["handles"],node["occurrences"]))
        for h,n in pairs:
            if isinstance(h,str) and type(n) is int and n>=0:
                yield f"{h.upper()}@{n}"
        for item in node.values():
            yield from _read_occurrences(item)


def feature_option(uid,category,item):
    option={"id":uid,"category":category,**{k:v for k,v in item.items() if k in (
        "name","kind","type","role","member_section","handles","width_mm","span_mm","length_mm","hole_mm",
        "id_mm","od_mm","bore_mm","center_xz","assumptions","method","thickness_mm","holes","host_side","member_role",
        "side_center_xz","section_center_offsets_mm","rear_outer_radius_mm","ear_hole_diameter_mm","strip_thickness_mm",
        "slot_width_mm","evidence_level","position_basis","slot_depth_mm","side_radial_depth_mm","relief_radius_mm",
        "assumed_cut_span_mm","wall_side","ear_relief_width_mm","ear_gap_assumed_mm","notch_diameter_mm",
        "registration_constraints","stepped_profile","lateral_sign_confirmed")}}
    def dim(key):
        return f"{item[key]:g} mm"
    if item.get("type")=="profile_joint_plate":
        label=item.get("name") or "图示连接板"
        desc=item.get("method") or "从局部图块读取板件外轮廓及内孔，并与另一视图配准。"
        if item.get("evidence_handles"):
            option["evidence_handles"]=item["evidence_handles"]
            desc+=(f" 展开外轮廓实测板宽 {dim('span_mm')}，侧视两板面法向间距 {dim('thickness_mm')}。"
                   "按 evidence_handles 分组取证：view_registration 用于对齐视图；板宽、板厚和孔径分别查 "
                   "plate_outline、plate_skin_spacing 和 plate_holes。")
        if item.get("forming_candidates"):
            option["forming_candidates"]=formed_station_cards({uid:(category,item)})
        for group,fields in (("press_ribs",("width_mm","rise_mm","handles")),
                             ("edge_bends",("inner_radius_mm","outer_radius_mm","handles"))):
            if item.get(group):
                option[group]=[{k:entry[k] for k in fields if k in entry} for entry in item[group]]
    elif category=="bridge":
        supports={"seatstay":"左、右后上叉","chainstay":"左、右后下叉"}.get(item.get("role"),"图示的左右叉管")
        label=f"{supports}之间的横桥管"
        desc=f"管外径 {dim('width_mm')}"
        if item.get("hole_mm"):
            desc+=f"，横桥上有直径 {dim('hole_mm')} 的通孔"
        if item.get("span_mm"):
            desc+=f"，展开视图中两端跨度 {dim('span_mm')}"
    elif item.get("kind")=="cable_guide":
        hosts={"top":"上管","down":"下管","curved":"弯主梁","brace":"斜撑","chainstay":"后下叉","seatstay":"后上叉"}
        tube=hosts.get(item.get("member_role")) or hosts.get(item.get("member_section"),"所选管件")
        label=f"{tube}上的走线座"
        desc=f"轴向长度 {dim('length_mm')}，外径 {dim('od_mm')}，端视孔径 {dim('id_mm')}"
        if item.get("stepped_profile"):
            step=item["stepped_profile"]
            desc+=f"，阶梯大孔直径 {step['wide_bore_mm']:g} mm、深 {step['wide_depth_mm']:g} mm，纵槽宽 {step['slot_width_mm']:g} mm"
    elif item.get("kind")=="seat_clamp":
        label="座管上端的夹环"
        desc=f"轴向长度 {dim('length_mm')}，配合内径 {dim('bore_mm')}"
        if item.get("ear_hole_diameter_mm"):
            desc+=f"，耳孔直径 {dim('ear_hole_diameter_mm')}"
    elif item.get("kind")=="seat_mouth_slot":
        label="座管口开槽"
        desc=f"在座管本体切槽，图示轴向深度 {dim('slot_depth_mm')}、侧视径向深度 {dim('side_radial_depth_mm')}。请核对横向尺寸的依据。"
    else:
        label=item.get("name") or "局部附件"
        desc=item.get("method") or "请结合原图句柄复核"
    option.update(label_zh=label,description_zh=desc)
    return option


def _feature_signature(category,item,label):
    return {"category":category,"class":item.get("kind") or item.get("type"),"label":label,
            "handles":sorted(set(item.get("handles",[]))),
            "site":{k:item[k] for k in ("side_center_xz","center_xz","host_side","member_role","role") if k in item}}


def _historical_features(decision,model):
    if "feature_catalog" in decision:
        return decision["feature_catalog"]
    prior=model.get("model_decision",{})
    if prior.get("plan_sha256")!=decision.get("plan_sha256"):
        return None
    if "feature_catalog" in prior:
        return prior["feature_catalog"]
    if "feature_decisions" not in prior and not prior.get("include_features"):
        return None
    chosen=prior.get("include_features",[])
    built={}
    for category,parts in (("fitting",model.get("fittings",[])),("bridge",model.get("sections",{}).get("bridges",[]))):
        ids=[key for key in chosen if key.startswith(category+"-")]
        if len(ids)==len(parts):
            built.update(zip(ids,parts))
    signatures={}
    for uid in dict.fromkeys([*prior.get("feature_decisions",{}),*chosen]):
        info=prior.get("feature_decisions",{}).get(uid,{})
        category=uid.partition("-")[0]
        item=built.get(uid,{"handles":info.get("handles",[])})
        signatures[uid]=_feature_signature(category,item,info.get("label_zh"))
    return signatures


def _stable_features(items,previous,legacy_without_ids=False):
    """Never let a new source feature acquire a previously issued but unproven ID."""
    signatures={k:_feature_signature(cat,item,feature_option(k,cat,item)["label_zh"])
                for k,(cat,item) in items.items()}
    if previous is None and not legacy_without_ids:
        return items,signatures
    old=dict(previous or {})
    matches={}
    for key,new in signatures.items():
        possibilities=[]
        for uid,former in old.items():
            if former["category"]!=new["category"] or not former.get("handles"):
                continue
            if former.get("class") and former["class"]!=new["class"]:
                continue
            if not former.get("class") and former.get("label")!=new["label"]:
                continue
            if any(new["site"].get(k)!=v for k,v in former.get("site",{}).items()):
                continue
            if set(former["handles"])<=set(new["handles"]):
                possibilities.append(uid)
        if len(possibilities)==1:
            matches[key]=possibilities[0]
    from collections import Counter
    counts=Counter(matches.values())
    assigned={key:uid for key,uid in matches.items() if counts[uid]==1}
    result={}
    for key,item in items.items():
        category=item[0]
        uid=assigned.get(key)
        if uid is None:
            if legacy_without_ids:
                digest=hashlib.sha256(json.dumps(signatures[key],sort_keys=True,ensure_ascii=False).encode()).hexdigest()[:16]
                uid=f"{category}-source-{digest}"
                if uid in result:
                    uid+="-"+key
            else:
                reserved={*old,*result}
                numbers=[int(k.split("-")[-1]) for k in reserved if re.fullmatch(category+r"-[0-9]+",k)]
                uid=f"{category}-{1+max(numbers,default=0)}"
        result[uid]=item
        old[uid]=signatures[key]
    return result,old


class FrameAgentTools(NewDrawingTools):
    definitions = TOOLS

    def __init__(self, *args, confirmed_drawing_units=None, confirmed_dimensions=None, detail_workflow=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.require_detail_review=detail_workflow=="build_and_audit"
        if self.require_detail_review:
            self.definitions=[copy.deepcopy(t) if t["function"]["name"]=="build_frame" else t for t in TOOLS]
            build=next(t["function"] for t in self.definitions if t["function"]["name"]=="build_frame")
            build["parameters"]["required"]=["plan_sha256"]
            build["description"]+=" review_only 可只提交本批判断。实际构造须先选择候选并审阅假设，已签的同源同方案选择可以沿用。"
        self.confirmed_drawing_units=confirmed_drawing_units
        self.confirmed_dimensions=confirmed_dimensions
        self._unit_info=None
        self.queries=[]
        self.seen=set()
        self.selected=None
        self.feature_items={}
        self._failed_builds={}
        self._method_candidates={}
        self.assumption_items={}
        self._restored=False

    def _units(self):
        if self._unit_info is None:
            confirmed=bound_unit(self.confirmed_drawing_units,self.sha)
            self._unit_info=drawing_unit_info(self._decode(),confirmed)
        return self._unit_info

    def _unit_args(self,args):
        info=self._units()
        if info["status"]!="resolved":
            raise ValueError(info["detail"])
        if isinstance(args,dict):
            # Unit evidence was already found in this drawing or its user's
            # source-bound decision. A model can accidentally cite a hole depth.
            args=dict(args)
            args.pop("units_text",None)
            if info["source"]=="user_confirmed":
                args.setdefault("drawing_units",info["unit"])
        return args

    def _restore_queries(self):
        if self._restored:
            return
        self._restored=True
        ledger=Path(extended_path(self.output/"agent_reads"/self.sha))
        if ledger.is_dir():
            for file in sorted(ledger.glob("*.json")):
                row=_read(file)
                self.seen.update(row["handles"])
                self.queries.append(row)

    def _record(self, name, args, data, intake_sent=False):
        shown=handles(data,{"handle","handles"})
        shown.update(_read_occurrences(data))
        self.seen.update(shown)
        row={"tool":name,"query":copy.deepcopy(args),"handles":sorted(shown)}
        if intake_sent:
            row["intake_version"]=1
        if name=="inspect_frame_details" and args.get("family")=="methods":
            row["method_evidence_versions"]={o["candidate_id"]:o["evidence_version"]
                    for o in data.get("candidates",[]) if "evidence_version" in o}
        self.queries.append(row)
        directory=Path(extended_path(self.output/"agent_reads"/self.sha))
        directory.mkdir(parents=True,exist_ok=True)
        event=directory/f"{time.time_ns()}-{uuid.uuid4().hex}.json"
        temporary=event.with_suffix(".tmp")
        _save(temporary,row)
        temporary.replace(event)

    def _previous(self):
        previous=super()._previous()
        decision=previous.get("model_decision",{})
        if decision.get("provenance")!="model_submitted":
            return {}
        if self.plan and decision.get("plan_sha256")!=self.plan["model_decision"]["plan_sha256"]:
            return {}
        return previous

    def _derive(self):
        if self.selected is None:
            raise ValueError("先提交选定图元、管路与截面的方案，再构造车架。")
        return self.selected

    def _prepare(self, proposal, queries, previous_decision=None, inherited_catalog=None):
        path=self._decode()
        info=self._units()
        base={k:v for k,v in proposal.items() if k not in SCHEMAS and k!="_confirmed_dimensions_mm"}
        if proposal.get("_confirmed_dimensions_mm") and isinstance(base.get("dimensions"),dict):
            base["dimensions"]={k:v for k,v in base["dimensions"].items() if k not in proposal["_confirmed_dimensions_mm"]}
        confirmed=proposal.get("_confirmed_dimensions_mm",{})
        if bound_dimensions({"source_sha256":self.sha,"values_mm":confirmed},self.sha)!=confirmed:
            raise ValueError("方案保存的用户尺寸无效。")
        side,metadata=resolve_model_plan(path,base,unit_info=info,bb_outer_mm=confirmed.get("bb_od"))
        if "revision_text" in base:
            side["evidence"]["revision_text"]=base["revision_text"]
        metadata["unit_evidence"]=dict(info)
        drawn=dict(side["dimensions"])
        side["dimensions"].update(confirmed)
        side["evidence"]["user_confirmed_dimensions_mm"]=dict(confirmed)
        # Auxiliary-view matching uses millimetre drawings and a single revision.
        # For a different scale or a selected revision, resolve the submitted references
        # directly instead of taking a dimension from a neighbouring drawing.
        use_auxiliary=metadata.get("units")=="mm" and not proposal.get("revision")
        conflicts=[]
        if use_auxiliary:
            sections=infer_sections(path,side,unit_info=info)
            for role,end in sections.get("stay_ends",{}).items():
                issue=end.get("placement_conflict")
                if issue:
                    basis="TP 尺寸、侧视肩线和双壁" if end.get("basis")=="dimensioned_taper" else "侧视、展开图"
                    axis=issue.get("axis_handle")
                    conflicts.append(f"{role}：所选管端与{basis}共同支持的封口 "
                                     f"{issue['side_cap_handle']} 相距 {issue['error_mm']:.3f} mm。"
                                     f"实测管端 XZ(mm)={end['side_end_xz']}，请核对肩线、壁线及端面，"
                                     "用该站的原图引用修订管路。"+(f"对应有限中心线 {axis}。" if axis else ""))
            if conflicts and previous_decision is None:
                raise ValueError("\n".join(conflicts))
        else:
            # A side-view plate can be proved by the selected axle instance even
            # when the other revisions' auxiliary drawings cannot be registered.
            plate=None
            plate_scope="尾片外形为近似。"
            if metadata.get("units")=="mm" and proposal.get("revision"):
                from frame_detail_profiles import registered_side_profile
                plate,unresolved=registered_side_profile(path,side)
                plate_scope=unresolved or "尾片外形按当前版次侧视图所选后轴实例的原始轮廓生成。"
            sections={"values":{},"evidence":{},"sections":{},"bridges":[],"transverse_paths":{},
                      "dropout_profile":plate,"assumptions":["辅助视图未在选定版次和比例下配准。后叉横向取接头间的插值。"+plate_scope]}
            fittings={"fittings":[],"unresolved":["请核对所选版次的附件详图及安装方向。"]}
        dims=side["dimensions"]
        for name, value in dims.items():
            if name in EDITABLE or name=="dropout_slot":
                earlier=sections["evidence"].get(name)
                sections["values"][name]=value
                if name in confirmed:
                    sections["evidence"][name]={"method":"user_confirmed","source_sha256":self.sha,"value_mm":value}
                    if name in drawn:
                        sections["evidence"][name]["model_selected_value_mm"]=drawn[name]
                    if earlier:
                        sections["evidence"][name]["drawing_evidence"]=earlier
                else:
                    sections["evidence"][name]={"method":"model_selected_drawing_geometry",
                                                "reference":proposal.get("dimensions",{}).get(name),
                                                "value_mm":value}
        values=sections["values"]
        if confirmed and (values.get("bb_id",0)>=values.get("bb_od",float("inf"))
                          or 2*values.get("seat_wall",0)>=values.get("seat_od",float("inf"))):
            raise ValueError("用户确认的尺寸与实测截面冲突。请核对五通内外径及座管壁厚。")
        extensions=resolve_extensions(path,side,sections,proposal,restoring=previous_decision is not None)
        conflicts.extend(str(d["selection_conflict"]) for d in extensions.get("radial_drills",[])
                         if d.get("selection_conflict"))
        if use_auxiliary:
            from frame_detail_joints import infer_joint_details
            joint_detail=infer_joint_details(path,side,sections,info)
            sections["bridges"]=joint_detail["bridges"]
            sections.setdefault("transverse_paths",{}).update(joint_detail.get("transverse_paths",{}))
            sections.setdefault("assumptions",[]).extend(joint_detail.get("unresolved",[]))
            fittings=infer_fittings(path,side,sections)
        needed=list(EDITABLE[:10])
        if not sections.get("dropout_profile"):
            needed.append("dropout_slot")
        missing=[key for key in needed if sections["values"].get(key) is None
                 or sections["evidence"].get(key,{}).get("method")=="assumed"]
        if missing:
            raise ValueError("当前图没有可核实的必要尺寸。请在方案中引用截面、端面或尺寸标注，或请用户补图："+"、".join(missing))
        sections["assumptions"]=[a for a in sections.get("assumptions",[])
                                 if not any(a.startswith(k+" = ") for k in dims)]
        available={}
        for index, item in enumerate(sections.pop("bridges",[]),1):
            available[f"bridge-{index}"]=("bridge",item)
        for index, item in enumerate(fittings["fittings"],1):
            available[f"fitting-{index}"]=("fitting",item)
        placement_notes=[note for _,item in available.values() for note in item.get("assumptions",[]) if isinstance(note,str)]
        unknowns=list(dict.fromkeys([*proposal["uncertainties"],*metadata.get("pending_confirmation",[]),
                    *side.get("assumptions",[]),*sections["assumptions"],*fittings["unresolved"],*placement_notes]))
        for i,item in enumerate(extensions.get("profile_extrusions",[]),1):
            if item["registration"]["lateral_basis"]=="model_interpreted":
                unknowns.append(f"profile-{i} {item['name']}：安装左右由模型判读，未引用可验证的左右文字。")
        for field,items in extensions.items():
            for i,item in enumerate(items,1):
                unknowns.extend(f"{PREFIXES[field]}-{i}：{note}" for note in item.get("assumptions",[]))
        pending={f"A{i}":value for i,value in enumerate(unknowns,1)}
        key=plan_id(self.sha,proposal)
        if previous_decision is None:
            saved=self.output/"agent_plans"/(key+".json")
            if saved.is_file():
                record=_read(saved)
                if (record.get("plan_sha256")==key and record.get("source_sha256")==self.sha
                        and plan_id(self.sha,record["proposal"])==key):
                    previous_decision=record
        catalog=inherited_catalog
        legacy_without_ids=any("-source-" in k for k in catalog or {})
        if previous_decision is not None:
            prior=super()._previous() if "feature_catalog" not in previous_decision else {}
            catalog=_historical_features(previous_decision,prior)
            history=prior.get("model_decision",{})
            legacy_without_ids=(catalog is None or previous_decision.get("source_ids_for_new_features",False)
                                or any("-source-" in k for k in catalog or {})
                                or ("feature_catalog" not in previous_decision and "feature_catalog" not in history
                                    and "feature_decisions" not in history))
        available,catalog=_stable_features(available,catalog,legacy_without_ids)
        decision={"provenance":"model_submitted","proposal":copy.deepcopy(proposal),"plan_sha256":key,
                  "source_sha256":self.sha,"topology_reasoning":proposal["topology_reasoning"],
                  "unknowns":unknowns,"evidence_queries":queries,"resolved_evidence":metadata,
                  "include_features":[],"acknowledge_assumptions":[],"feature_catalog":catalog,
                  "source_ids_for_new_features":legacy_without_ids}
        self.feature_items=available
        self.assumption_items=pending
        self.plan={"schema":3,"mode":"new_drawing","source":self.source.name,"source_sha256":self.sha,
                   "decoder":self.converter,"units":"mm","side":side,"sections":sections,"fittings":[],
                   "unresolved_fittings":fittings["unresolved"],"model_decision":decision,"geometry_conflicts":conflicts}
        self.plan.update(extensions)
        self.selected=None
        return key

    def _submit(self,proposal,choices=None,extensions=None,inherited_dimensions=None,inherited_catalog=None):
        if not isinstance(proposal,dict):
            raise ValueError("需要包含图元引用的 proposal。")
        if "_confirmed_dimensions_mm" in proposal or set(proposal).intersection(SCHEMAS):
            raise ValueError("主体方案内不可指定用户确认值或扩展加工项。原图扩展操作请与 proposal 同级提交。")
        proposal=copy.deepcopy(proposal)
        confirmed={**(inherited_dimensions or {}),**bound_dimensions(self.confirmed_dimensions,self.sha)}
        if confirmed:
            proposal["_confirmed_dimensions_mm"]=confirmed
            if isinstance(proposal.get("dimensions"),dict):
                proposal["dimensions"]={k:v for k,v in proposal["dimensions"].items() if k not in confirmed}
        extensions=extensions or {}
        feature_refs=validate_extensions(extensions)
        proposal.update(copy.deepcopy(extensions))
        read_cards=any(q["tool"]=="frame_evidence_cards" and q["handles"] for q in self.queries)
        if not read_cards and (not any(q["tool"]=="survey_drawing" for q in self.queries) or not any(
                q["tool"]=="inspect_drawing" and q["query"].get("mode")=="geometry" and q["handles"] for q in self.queries)):
            raise ValueError("请先浏览图幅，并用 inspect_drawing 的 geometry 模式查看所选图元。")
        refs=handles(proposal,{"handle","handles","intersection","stock_text","oval_text","units_text","revision_text"})
        refs.update(feature_refs)
        unseen=refs-self.seen
        # The evidence browser omits occurrence=0 for unique handles.
        if any(r.endswith("@0") and r[:-2] in self.seen for r in unseen):
            from collections import Counter
            from frame_agent_evidence import drawing_snapshot
            counts=Counter(r["handle"].upper() for r in drawing_snapshot(self._decode())[1])
            unseen={r for r in unseen if not(r.endswith("@0") and r[:-2] in self.seen and counts[r[:-2]]==1)}
        unseen=sorted(unseen)
        if unseen:
            raise ValueError("请先在当前图中查看方案涉及的图元："+"、".join(unseen[:32]))
        key=self._prepare(proposal,copy.deepcopy(self.queries),inherited_catalog=inherited_catalog)
        geometry_review=review_selected_geometry(self._decode(),proposal,self._units(),self.sha,key)
        self._check_source()
        self.plan["model_decision"]["source_geometry_review"]=geometry_review
        if choices is not None:
            self.plan["model_decision"]["submitted_choices"]=copy.deepcopy(choices)
        ledger=self.output/"agent_plans"
        ledger.mkdir(parents=True,exist_ok=True)
        with tempfile.TemporaryDirectory(dir=ledger) as folder:
            temp=Path(folder)/"accepted.json"
            _save(temp,self.plan["model_decision"])
            os.replace(temp,ledger/(key+".json"))
            current=ledger/"current"
            current.mkdir(exist_ok=True)
            _save(temp,{"source_sha256":self.sha,"plan_sha256":key})
            os.replace(temp,current/(self.sha+".json"))
        options=[feature_option(uid,*source) for uid,source in self.feature_items.items()]
        result={"ok":True,"plan_sha256":key,"provenance":"model_submitted","source_sha256":self.sha,
                "source_geometry_review":geometry_review,
                "landmarks":self.plan["side"]["landmarks"],"member_count":len(self.plan["side"]["members"]),
                "dimensions_mm":self.plan["sections"]["values"],"optional_features":options,
                "review_targets":self._review_targets(self.feature_items),
                "user_confirmed_dimensions_mm":confirmed,
                **extension_summary(self.plan),
                "feature_review":"请逐项核对以上每个 ID（包括桥管和安装件）的中文说明及 handles。按图选择要建的 ID；决定省略的请在 exclude_reasons 中记录各自依据。" if options else "本次没有检出的附件候选。",
                "methods_next":{"tool":"inspect_frame_details","family":"methods","topic":"overview","plan_sha256":"current",
                                "use":"核对原图异形截面、独立安装件和宿主加工；按来源选用，随后再构建。"},
                "assumptions_to_review":self.assumption_items}
        if self.require_detail_review:
            previous=self._saved_review(key)
            chosen=[k for k in previous.get("include_features",[]) if k in self.feature_items]
            review=self._review_batch(key,chosen,{},previous)
            result={"workflow":review["workflow"],**result}
        return result

    def _current_plan_key(self):
        ledger=self.output/"agent_plans"
        pointer=ledger/"current"/(self.sha+".json")
        if pointer.is_file():
            current=_read(pointer)
            if current.get("source_sha256")!=self.sha:
                raise ValueError("保存的当前方案与原图摘要不一致。")
            return current.get("plan_sha256")
        # Older releases saved each accepted decision (including unbuilt decisions)
        # before they supported a per-drawing current pointer.
        candidates=sorted(ledger.glob("*.json"),key=lambda p:(p.stat().st_mtime_ns,p.name),reverse=True)
        for path in candidates:
            if not re.fullmatch("[0-9a-f]{64}",path.stem):
                continue
            decision=_read(path)
            if decision.get("source_sha256")==self.sha and decision.get("provenance")=="model_submitted":
                return path.stem
        return self._previous().get("model_decision",{}).get("plan_sha256")

    def _stored_decision(self,key):
        if not isinstance(key,str) or not re.fullmatch("[0-9a-f]{64}",key):
            raise ValueError("请先 submit_frame_plan 并引用其 plan_sha256。")
        if self.plan and self.plan["model_decision"]["plan_sha256"]==key:
            return self.plan["model_decision"]
        path=self.output/"agent_plans"/(key+".json")
        decision=(_read(path) if path.is_file() else super()._previous().get("model_decision",{}))
        if not decision or decision.get("plan_sha256")!=key or decision.get("provenance")!="model_submitted":
            raise ValueError("当前会话中没有该方案。")
        if decision.get("source_sha256")!=self.sha or plan_id(self.sha,decision["proposal"])!=key:
            raise ValueError("当前原图和方案不一致，请重新读图提交。")
        return decision

    def _load_plan(self,key):
        decision=self._stored_decision(key)
        if self.plan and decision is self.plan["model_decision"]:
            return
        if self.confirmed_drawing_units is None and decision.get("resolved_evidence",{}).get("unit_source")=="user_confirmed":
            self.confirmed_drawing_units={"source_sha256":self.sha,"unit":decision["proposal"].get("drawing_units")}
            self._unit_info=None
        self._prepare(decision["proposal"],decision["evidence_queries"],previous_decision=decision)
        if "source_geometry_review" in decision:
            self.plan["model_decision"]["source_geometry_review"]=decision["source_geometry_review"]
        if "submitted_choices" in decision:
            self.plan["model_decision"]["submitted_choices"]=decision["submitted_choices"]

    def _update_plan(self,proposal,extensions,base_key=None,choices=None):
        # A follow-up call may revise the backbone or one kind of operation.
        # Leave untouched operation arrays exactly as signed in the base revision.
        if base_key=="current":
            base_key=self._current_plan_key()
            if not base_key:
                raise ValueError("当前图还没有可修订的已签方案。")
        elif base_key is None:
            base_key=self._current_plan_key()
        decision=self._stored_decision(base_key) if base_key is not None else {}
        old=decision.get("proposal",{})
        if proposal is None:
            if not decision:
                raise ValueError("尚未提交主体方案，无法补充局部操作。")
            proposal={k:v for k,v in old.items() if k not in SCHEMAS and k!="_confirmed_dimensions_mm"}
            choices=decision.get("submitted_choices")
        elif isinstance(proposal,dict):
            inherited_members=[(key,item[field]) for key,field in (("drawn_tube_sections","member"),("turned_parts","fit_hidden_to"))
                               if key not in extensions for item in old.get(key,[]) if item.get(field)]
            members=proposal.get("members",[])
            for key,member_id in inherited_members:
                index=int(member_id.removeprefix("member-"))-1
                original=old["members"][index]
                if (not isinstance(members,list) or index>=len(members) or not isinstance(members[index],dict)
                        or members[index].get("role")!=original["role"]
                        or (members[index].get("name")!=original["name"] and
                            members[index].get("segments")!=original["segments"])):
                    raise ValueError(f"主体构件排序或身份已改变，请同时重新提交 {key} 的构件关联。")
        retained={k:v for k,v in old.items() if k in SCHEMAS}
        retained.update(extensions)
        return self._submit(proposal,choices=choices,extensions=retained,
                            inherited_dimensions=old.get("_confirmed_dimensions_mm"),
                            inherited_catalog=decision.get("feature_catalog"))

    @staticmethod
    def _ids(args, field, available):
        value=args.get(field)
        if not isinstance(value,list) or not all(isinstance(k,str) and k in available for k in value) or len(set(value))!=len(value):
            ids=", ".join(available)
            hint="若先交付草模，可选 build_scope=partial 并省略该字段，未审阅的近似会逐项列出。" if field=="acknowledge_assumptions" else ""
            raise ValueError(f"{field} 含重复或过期的 ID。当前有效 ID 为 [{ids}]。"+hint)
        return value

    def _find_method_candidates(self,name):
        key=(self.plan["model_decision"]["plan_sha256"],name)
        if key not in self._method_candidates:
            self._method_candidates[key]=(formed_station_cards(self.feature_items) if name=="formed_plate"
                                           else discover(name,self._decode(),self.plan))
        return self._method_candidates[key]

    def _methods(self,topic,plan,offset=0,limit=4):
        return method_card(topic,plan,self._find_method_candidates,offset,limit)

    def _review_targets(self,chosen):
        parts={"base-head":"头管","base-bb":"五通","base-seat":"座管","base-dropouts":"后叉片"}
        parts.update({f"member-{i}":m.get("name") or m["role"]
                      for i,m in enumerate(self.plan["side"]["members"],1)})
        parts.update({k:feature_option(k,*self.feature_items[k])["label_zh"] for k in chosen})
        for key in SCHEMAS:
            parts.update({f"{PREFIXES[key]}-{i}":p["name"] for i,p in enumerate(self.plan.get(key,[]),1)})
        return parts

    def _feature_decisions(self,chosen,reasons):
        omitted=set(self.feature_items)-set(chosen)
        if reasons is not None and (not isinstance(reasons,dict) or set(reasons)!=omitted or
                any(not isinstance(v,str) or not v.strip() or len(v)>1000 for v in reasons.values())):
            expected=[f"{k}（{feature_option(k,*self.feature_items[k])['label_zh']}）" for k in sorted(omitted)]
            raise ValueError("exclude_reasons 应仅覆盖每个未选附件并给出依据："+"、".join(expected))
        return {k:{"included":k in chosen,"label_zh":feature_option(k,*item)["label_zh"],
                   "handles":item[1].get("handles",[]),"exclude_reason":(reasons or {}).get(k)}
                for k,item in self.feature_items.items()}

    def _review_path(self,key):
        # The signed plan key already includes the source hash. Avoid a second 64-character directory on Windows.
        return self.output/"workflow_reviews"/(key+".json")

    def _saved_review(self,key):
        path=self._review_path(key)
        if not path.is_file():
            path=path.parent/self.sha/path.name
        previous=_read(path) if path.is_file() else self._previous().get("model_decision",{})
        if previous.get("plan_sha256")==key and previous.get("source_sha256")==self.sha:
            return previous
        return {}

    def _feature_versions(self):
        return {uid:hashlib.sha256(json.dumps(source,sort_keys=True,ensure_ascii=False,
                    separators=(",",":")).encode("utf8")).hexdigest()
                for uid,(_,source) in self.feature_items.items()}

    def _review_batch(self,key,chosen,args,previous):
        inventory=source_evidence(self._decode())
        feature_versions=self._feature_versions()
        former_features=previous.get("feature_evidence_versions",{})
        old_records=[r for r in previous.get("source_review",[]) if all(t not in feature_versions
                     or feature_versions[t]==former_features.get(t) for t in r.get("targets",[]))]
        records,versions=merge_sources(inventory,old_records,
            previous.get("source_evidence_versions",{}),args.get("evidence_review",[]),self._review_targets(chosen))
        decisions=self._feature_decisions(chosen,None)
        reasons=args.get("exclude_reasons",{})
        if not isinstance(reasons,dict) or any(k not in decisions or decisions[k]["included"]
                or not isinstance(v,str) or not v.strip() or len(v)>1000 for k,v in reasons.items()):
            raise ValueError("exclude_reasons 仅能给本次未选的附件填写 1 至 1000 字的原图依据。")
        for uid,r in decisions.items():
            if not r["included"] and feature_versions[uid]==former_features.get(uid):
                r["exclude_reason"]=previous.get("exclude_reasons",{}).get(uid)
            if uid in reasons:
                r["exclude_reason"]=reasons[uid].strip()
        # An ID identifies the geometry. Its evidence may change when the interpretation tools improve.
        previous_versions=previous.get("method_evidence_versions",{})
        saved_methods=previous.get("method_decisions",[])
        current=review_choices(self.plan,self._find_method_candidates,saved_methods,strict=False,
                               versions=previous_versions)
        still_current={r["id"] for r in current["items"] if r["status"]=="deferred"}
        methods={r["id"]:r for r in saved_methods if r["id"] in still_current}
        method_versions={uid:previous_versions[uid] for uid in methods}
        updates=args.get("method_decisions",[])
        if "method_decisions" in args:
            review_choices(self.plan,self._find_method_candidates,updates)
            for row in updates:
                uid=row["id"]
                methods[uid]=row
                method_versions[uid]=sorted({q["method_evidence_versions"][uid] for q in self.queries
                                             if uid in q.get("method_evidence_versions",{})})
        # Match formed stations by their full evidence card, including geometry, before reusing a choice.
        from frame_drawing_apprentice import candidate_id
        form_versions={r["id"]:r["evidence_version"] for r in current["items"] if r["topic"]=="formed_plate"}
        forming={}
        for row in previous.get("formed_plate_choices",[]):
            uid=candidate_id("formed_plate",row,self.sha)
            if (uid in form_versions and form_versions[uid]==previous.get("formed_evidence_versions",{}).get(uid)
                    and (row["bridge"] in chosen or row["station_basis"]=="defer")):
                forming[(row["bridge"],row["candidate"])]=row
        if "formed_plate_choices" in args:
            fresh=args["formed_plate_choices"]
            select_formed_bridges(self.feature_items,chosen,fresh)
            forming.update({(r["bridge"],r["candidate"]):r for r in fresh})
        forming=list(forming.values())
        method_review=review_choices(self.plan,self._find_method_candidates,list(methods.values()),
                                     strict=False,versions=method_versions,formed_choices=forming)
        workflow=review_pipeline(inventory,records,method_review,decisions,self.sha,key,
            assumptions=self.assumption_items,members=self.plan["side"]["members"],
            pending_confirmation=self.plan["model_decision"]["resolved_evidence"].get("pending_confirmation",[]))
        return {"source_sha256":self.sha,"plan_sha256":key,"include_features":list(chosen),
                "source_review":records,"source_evidence_versions":versions,"feature_decisions":decisions,
                "feature_evidence_versions":feature_versions,
                "exclude_reasons":{k:r["exclude_reason"] for k,r in decisions.items() if r["exclude_reason"]},
                "method_decisions":list(methods.values()),"method_evidence_versions":method_versions,
                "formed_plate_choices":forming,"formed_evidence_versions":form_versions,"workflow":workflow}

    def call(self, name, arguments=None):
        args={} if arguments is None else arguments
        definition=next((t["function"] for t in self.definitions if t["function"]["name"]==name),None)
        if not definition or not isinstance(args,dict):
            raise ValueError("在线新图仅支持读图、提交方案、构造和回读。")
        schema=definition["parameters"]
        if set(args)-set(schema["properties"]) or set(schema.get("required",[]))-set(args):
            raise ValueError(f"{name} 参数与工具定义不一致，所需字段为 "+", ".join(schema.get("required",[])))
        self._check_source()
        self._restore_queries()
        if name=="inspect_frame_details":
            family=args.get("family","overview")
            if family!="methods" and "topic" in args:
                raise ValueError("topic 需与 family=methods 一起使用。")
            if family=="measurements":
                key=args.get("plan_sha256","current")
                return measurement_page(self.output,self.sha,self._current_plan_key() if key=="current" else key,args)
            if set(args).intersection(("section","item_index","char_offset")):
                raise ValueError("section、item_index 和 char_offset 仅供 family=measurements 使用。")
            if family=="projection":
                key=args.get("plan_sha256","current")
                if key=="current":
                    key=self._current_plan_key()
                step=self.output/"frame.step"
                step_sha=_digest(step) if step.is_file() else None
                reports=(self.output/"projection_review.json",self.output/"detail_audit.json")
                report=next((r for path in reports if path.is_file() and (r:=_read(path)).get("projection_review")
                             and key and step_sha and r.get("plan_sha256")==key
                             and r.get("source_sha256")==self.sha and r.get("step_sha256")==step_sha),None)
                if not report:
                    raise ValueError("当前原图和方案尚无对应的 STEP 回投，请先对已建模型调用 verify_frame 或 audit_frame_details。")
                projection=report["projection_review"]
                offset,limit=args.get("offset",0),args.get("limit",10)
                if type(offset)!=int or type(limit)!=int or offset<0 or not 1<=limit<=32:
                    raise ValueError("回投分页要求 offset 为非负整数，limit 为 1 到 32。")
                ids={r["id"] for r in projection.get("physical_markers",[])}
                items=[{"evidence_type":"solid_probe",**r} for r in report["checks"] if r["id"] in ids]
                items.extend({"evidence_type":"projected_edge",**r} for r in projection.get("findings",[]))
                return {"ok":True,"source_sha256":self.sha,"plan_sha256":key,"step_sha256":report["step_sha256"],
                        "evidence":{"family":family,"status":projection["status"],"view":projection["view"],
                                    "units":"mm","total":len(items),"items":items[offset:offset+limit],
                                    "next_offset":offset+limit if offset+limit<len(items) else None}}
            if family=="methods":
                key=args.get("plan_sha256","current")
                if key=="current":
                    key=self._current_plan_key()
                if key:
                    self._load_plan(key)
                evidence=self._methods(args.get("topic","overview"),self.plan if key else None,
                                       args.get("offset",0),args.get("limit",8))
                self._record(name,args,evidence)
                return {"ok":True,"source_sha256":self.sha,"plan_sha256":key,"evidence":evidence}
            if family=="coverage":
                evidence=inventory_page(source_evidence(self._decode()),args.get("offset",0),args.get("limit",24))
            else:
                evidence=detail_inventory(self._decode(),family,args.get("offset",0),args.get("limit",24))
                if family=="overview":
                    evidence["source_coverage"]=inventory_page(source_evidence(self._decode()),0,32)
            self._record(name,args,evidence)
            result={"ok":True,"source_sha256":self.sha,"evidence":evidence,"unit_resolution":self._units()}
            if "plan_sha256" in args:
                key=args["plan_sha256"]
                if key=="current":
                    key=self._current_plan_key()
                    if key is None:
                        result["plan_status"]="尚未提交主体方案。以上为原图注记和图块，主体提交后可在同一工具查看安装位置、候选尺寸和局限。"
                        return result
                self._load_plan(key)
                failure=self.output/"last_step_failure.json"
                receipt=self.output/"validation.json"
                if failure.is_file() and (not receipt.is_file() or failure.stat().st_mtime_ns>receipt.stat().st_mtime_ns):
                    prior=_read(failure)
                    if prior.get("source_sha256")==self.sha and prior.get("plan_sha256")==key:
                        result["last_step_failure"]=prior
                from frame_detail_profiles import profile_card
                result["rear_plate_profile"]=profile_card(self._decode(),self.plan["side"])
                try:
                    import frame_auto_details as auto_details
                    vals=self.plan.get("sections",{}).get("values",{})
                    known_d=[(k,float(vals[k])) for k in ("head_od","bb_od","seat_od") if isinstance(vals.get(k),(int,float))]
                    lm=self.plan.get("side",{}).get("landmarks",{})
                    hosts=[]
                    if lm.get("head_bottom") and lm.get("head_top") and vals.get("head_od"):
                        hosts.append(("Head tube",lm["head_bottom"],lm["head_top"],vals["head_od"]))
                    if lm.get("seat_top") and (lm.get("seat_bottom") or lm.get("bb")) and vals.get("seat_od"):
                        hosts.append(("Seat tube",lm.get("seat_bottom") or lm["bb"],lm["seat_top"],vals["seat_od"]))
                    if lm.get("bb") and vals.get("bb_od"):
                        hosts.append(("Bottom bracket",lm["bb"],lm["bb"],vals["bb_od"]))
                    uncovered=auto_details.candidates(self._decode(),self.plan["side"],known=known_d,hosts=hosts)
                    if uncovered:
                        result["uncovered_closed_details"]={
                            "count":len(uncovered),
                            "items":uncovered[:12],
                            "instruction":"以上为原图中未被主体管件覆盖的闭合轮廓及内孔候选（如夹紧耳板、支架、加强板等）。"
                                          "请逐项结合原图区分真实独立零件、已有构件的另一视图或圆管轮廓；"
                                          "若候选带有 overlaps_host_tube（与空心头管/座管/五通重叠），严禁以 y_offset_mm=0 直接拉伸穿模，"
                                          "应优先选用 optional_features 的夹环或在 cad_programs 中用 cad.wrap_collar(...) 绕管外壁同轴包覆，"
                                          "或按管外径对称偏置到管壁外侧。缺少第三维时给最少可修订假设并记入 assumptions。"
                        }
                    holes_on_tubes=auto_details.tube_circles(self._decode(),self.plan["side"],
                                                             members=self.plan["side"].get("members",[]),hosts=hosts)
                    if holes_on_tubes:
                        result["on_tube_through_holes"]={
                            "count":len(holes_on_tubes),
                            "items":holes_on_tubes[:16],
                            "instruction":"以上为落在管件轮廓上的圆形候选。用户规则：管上的圆形默认按贯穿通孔建模，"
                                          "除非原图另有剖视/端视明确限定为单壁孔或盲孔。可在 cad_programs 中用 "
                                          "replacements[host] = cad.through_hole(existing[host], center_xz_mm, diameter_mm) "
                                          "实际钻通，并在 assumptions 注明按贯穿通孔加工。"
                        }
                except Exception:
                    pass
                result["optional_features"]=[feature_option(uid,*item) for uid,item in self.feature_items.items()]
                try:
                    result["methods_overview"]=self._methods("overview",self.plan,0,8)
                except Exception:
                    pass
                if self.plan.get("geometry_conflicts"):
                    result["geometry_conflicts"]=self.plan["geometry_conflicts"]
                result["review_targets"]=self._review_targets(self.feature_items)
                result["assumptions_to_review"]=self.assumption_items
            return result
        if name in ("inspect_drawing","survey_drawing","frame_evidence_cards"):
            if name=="frame_evidence_cards":
                result={"ok":True,"evidence":cards(self._decode(),args,unit_info=self._units())}
            elif name=="inspect_drawing" and args.get("mode","dimensions")=="dimensions" and not set(args).intersection(("kind","layer","linetype","text","near","handles","bounds")):
                result=self._inspect(args)
            else:
                filters=dict(args)
                if name=="inspect_drawing":
                    filters["mode"]="geometry" if args.get("mode","geometry")=="geometry" else "annotations"
                result={"ok":True,"evidence":sketch_evidence(self._decode(),filters,unit_info=self._units())}
                if name=="inspect_drawing" and filters["mode"]=="geometry":
                    data=result["evidence"]
                    if "items" in data:
                        data["geometry"]=data.pop("items")
                        data["matched_count"]=data.get("matched",len(data["geometry"]))
            evidence=result.get("evidence",{})
            if name=="frame_evidence_cards":
                if args.get("family","overview")=="overview" and not args.get("offset"):
                    evidence["drawing_methods"]={"tool":"inspect_frame_details","family":"methods",
                        "after_draft":"提交主体后读 overview 的 drawing_candidates，再选 topic 看合成示范、反例和本图的可提交图元。"}
                    if not args.get("bounds") and self._units().get("status")=="resolved":
                        from frame_eye_links import eye_link_candidates
                        from frame_pivot_carriers import pivot_carrier_candidates
                        for topic,finder in (("eye_link",eye_link_candidates),("pivot_carrier",pivot_carrier_candidates)):
                            clues=finder(self._decode(),unit_info=self._units())
                            if clues:
                                evidence["drawing_methods"][topic]={"count":len(clues),"drawing_clues":clues[:2],
                                    "next":f"确定侧视基准后查 {topic} 方法页复核安装位置，选择与本图一致的组件。"}
                evidence["source_review"]={"tool":"inspect_frame_details","family":"coverage",
                    "requires_review":source_evidence(self._decode())["review_count"],
                    "instruction":"分页核对原图的零件、修订、加工注记和详图，尤其是候选附件清单之外的项。"}
                if args.get("family","overview")=="overview" and not args.get("bounds") and self._units().get("unit")=="mm":
                    from frame_infer_sections import projection_dimension_choices
                    evidence["projection_measurements"]=projection_dimension_choices(self._decode(),self._units())
            confirmed=bound_dimensions(self.confirmed_dimensions,self.sha)
            if confirmed:
                evidence["user_confirmed_dimensions_mm"]=confirmed
            info=self._units()
            evidence["unit_resolution"]=dict(info)
            if info["status"]=="resolved":
                for key in ("units","drawing_units"):
                    if key in evidence:
                        evidence[key]=info["unit"]
            result.pop("next_step",None)
            first=self.require_detail_review and result.get("ok") and not any(q.get("intake_version")==1 for q in self.queries)
            if first:
                result={"workflow":intake(source_evidence(self._decode()),self.sha,info),**result}
            self._record(name,args,evidence,intake_sent=first)
            if not self.require_detail_review and not self.plan and len(self.queries) in (3,8,16,32):
                result["workflow"]=("已记录本图读过的图元。若能辨认六个基准点、主体管路和用料，请先调用 submit_frame_choices"
                    " 交付自己的可修订草案；提交仅校验引用并回报尺寸、近似和附件，还未构造。缺哪一项再按句柄查哪一项。")
            return result
        if name=="submit_frame_choices":
            return self._update_plan(expand_choices(self._decode(),self._unit_args(args)),{},choices=args)
        if name=="submit_frame_plan":
            extensions={k:args[k] for k in SCHEMAS if k in args}
            if "proposal" not in args and ("base_plan_sha256" not in args or not extensions):
                raise ValueError("请提交 proposal，或用 base_plan_sha256 和本次要修改的操作数组修订方案。")
            proposal=self._unit_args(args["proposal"]) if "proposal" in args else None
            if "proposal" in args and not isinstance(proposal,dict):
                raise ValueError("proposal 应是带原图引用的主体方案。")
            if "base_plan_sha256" in args and not isinstance(args["base_plan_sha256"],str):
                raise ValueError("base_plan_sha256 应为方案 SHA 或 current。")
            return self._update_plan(proposal,extensions,args.get("base_plan_sha256"))
        key=args["plan_sha256"]
        if key=="current":
            key=self._current_plan_key()
        self._load_plan(key)
        with model_lock(self.output), tempfile.TemporaryDirectory(dir=self.output.parent,prefix=".agent-cad-") as temp:
            if name=="build_frame":
                if self.plan.get("geometry_conflicts"):
                    raise ValueError("\n".join(self.plan["geometry_conflicts"]))
                scope=args.get("build_scope","reviewed")
                if scope not in ("reviewed","partial","review_only"):
                    raise ValueError("build_scope 应选择 reviewed、review_only 或 partial。")
                if not self.require_detail_review and scope!="reviewed":
                    self.require_detail_review=True
                previous=self._saved_review(key) if self.require_detail_review else {}
                if self.require_detail_review:
                    args=dict(args)
                    signed_selection=(previous.get("feature_selection_signed",False) and
                                      self._feature_versions()==previous.get("feature_evidence_versions",{}))
                    missing_msgs=[]
                    if "include_features" not in args:
                        if signed_selection:
                            args["include_features"]=[uid for uid in previous["include_features"] if uid in self.feature_items]
                        elif scope=="review_only" or not self.feature_items:
                            args["include_features"]=[]
                        else:
                            missing_msgs.append("首次实际构造需核对本图附件，在 include_features 中列出选用的 ID（可用空列表 [] 表示暂不选用，并在 exclude_reasons 说明理由）。")
                    acknowledged=previous.get("acknowledged_notes",{})
                    retained=[uid for uid,note in self.assumption_items.items() if acknowledged.get(uid)==note]
                    fresh=self._ids(args,"acknowledge_assumptions",self.assumption_items) if "acknowledge_assumptions" in args else []
                    args["acknowledge_assumptions"]=list(dict.fromkeys([*retained,*fresh]))
                    if scope=="reviewed" and set(args["acknowledge_assumptions"])!=set(self.assumption_items):
                        pending=[f"{k} {note}" for k,note in self.assumption_items.items() if k not in set(args["acknowledge_assumptions"])]
                        missing_msgs.append("请核对以下尚未审阅的近似项，在 acknowledge_assumptions 中提交完整 ID 列表：\n"+"\n".join(pending))
                    if missing_msgs:
                        raise ValueError("\n\n".join(missing_msgs))
                chosen=self._ids(args,"include_features",self.feature_items)
                reviewed=self._ids(args,"acknowledge_assumptions",self.assumption_items)
                if scope=="reviewed" and set(reviewed)!=set(self.assumption_items):
                    pending=[f"{k} {note}" for k,note in self.assumption_items.items() if k not in reviewed]
                    raise ValueError("请核对以下尚未审阅的近似项，在 acknowledge_assumptions 中提交完整 ID 列表；若缺关键依据请说明。\n"+"\n".join(pending))
                self.selected=copy.deepcopy(self.plan)
                prior=self._previous()
                if self.require_detail_review:
                    batch=self._review_batch(key,chosen,args,previous)
                    batch["acknowledged_notes"]={uid:self.assumption_items[uid] for uid in reviewed}
                    batch["feature_selection_signed"]=signed_selection or "include_features" in arguments
                    workflow=batch["workflow"]
                    workflow["unreviewed_assumptions"]={uid:note for uid,note in self.assumption_items.items()
                                                        if uid not in reviewed}
                    path=self._review_path(key)
                    path.parent.mkdir(parents=True,exist_ok=True)
                    staged=Path(temp)/"review.json"
                    _save(staged,batch)
                    os.replace(staged,path)
                    first_empty_partial=(scope=="partial" and not previous.get("workflow") and not any(
                        args.get(k) for k in ("evidence_review","method_decisions","exclude_reasons","formed_plate_choices")))
                    if scope=="review_only" or (workflow["status"]=="awaiting_review" and (scope=="reviewed" or first_empty_partial)):
                        return {"ok":scope=="review_only","built":False,"workflow":workflow,"plan_sha256":key}
                    workflow["stage"]="built"
                    workflow["status"]="partial" if scope=="partial" or workflow["status"]!="reviewed" else "reviewed"
                    workflow["next_action"]="调用 verify_frame，用实际生成的 STEP 对照原图逐项回读。"
                    self.selected["model_decision"].update(batch)
                    forming=batch["formed_plate_choices"]
                else:
                    prior_decision=prior.get("model_decision",{})
                    decisions=self._feature_decisions(chosen,args.get("exclude_reasons"))
                    feature_versions=self._feature_versions()
                    if "exclude_reasons" not in args:
                        for uid,r in decisions.items():
                            if not r["included"] and feature_versions[uid]==prior_decision.get("feature_evidence_versions",{}).get(uid):
                                r["exclude_reason"]=prior_decision.get("exclude_reasons",{}).get(uid)
                    old_methods=prior_decision.get("method_decisions",[])
                    method_versions=copy.deepcopy(prior_decision.get("method_evidence_versions",{}))
                    if "method_decisions" in args:
                        old_methods=args["method_decisions"]
                        review_choices(self.plan,self._find_method_candidates,old_methods)
                        method_versions={r["id"]:sorted({q["method_evidence_versions"][r["id"]] for q in self.queries
                            if r["id"] in q.get("method_evidence_versions",{})}) for r in old_methods}
                    inventory=source_evidence(self._decode())
                    records,versions=merge_sources(inventory,prior_decision.get("source_review",[]),
                        prior_decision.get("source_evidence_versions",{}),args.get("evidence_review",[]),
                        self._review_targets(chosen))
                    self.selected["model_decision"].update(include_features=chosen,feature_decisions=decisions,
                        feature_evidence_versions=feature_versions,
                        method_decisions=old_methods,method_evidence_versions=method_versions,
                        source_review=records,source_evidence_versions=versions,
                        exclude_reasons={k:r["exclude_reason"] for k,r in decisions.items() if r["exclude_reason"]})
                    old_choices=prior_decision.get("formed_plate_choices",[])
                    forming=args.get("formed_plate_choices",[c for c in old_choices if c["bridge"] in chosen])
                self.selected["model_decision"]["acknowledge_assumptions"]=reviewed
                self.selected["model_decision"]["build_scope"]=scope
                self.selected["sections"]["bridges"]=select_formed_bridges(self.feature_items,chosen,forming)
                self.selected["model_decision"]["formed_plate_choices"]=copy.deepcopy(forming)
                self.selected["fittings"]=[self.feature_items[k][1] for k in chosen if self.feature_items[k][0]=="fitting"]
                overrides=args.get("overrides",{})
                signature=json.dumps([key,scope,sorted(chosen),forming,prior.get("user_overrides",{}),overrides],sort_keys=True)
                if signature in self._failed_builds:
                    raise DrawingReadbackError("本轮已实测相同的几何输入。请修订下列失败构件的原图引用或安装方案。\n"+
                                               self._failed_builds[signature])
                try:
                    measured=self._build(overrides,Path(temp))
                except DrawingReadbackError as exc:
                    if len(self._failed_builds)>=16:
                        self._failed_builds.pop(next(iter(self._failed_builds)))
                    self._failed_builds[signature]=str(exc)
                    reading=Path(temp)/"step_check.json"
                    if reading.is_file():
                        raw=_read(reading)
                        failed={"plan_sha256":key,"source_sha256":self.sha,"include_features":chosen,
                                "step_sha256":raw.get("step_sha256"),"valid":False,"error":str(exc),
                                "closest_disconnections":raw.get("closest_disconnections",[])}
                        staged=Path(temp)/"last_step_failure.json"
                        _save(staged,failed)
                        os.replace(staged,self.output/"last_step_failure.json")
                    raise
            else:
                if self._previous().get("model_decision",{}).get("plan_sha256")!=key:
                    raise ValueError("当前会话尚未构造此方案的 STEP。")
                if name=="audit_frame_details":
                    return {"ok":True,"detail_audit":self._audit_details(key,Path(temp),project_outline=True)}
                cached_report=self._previous()
                cached_check=cached_report.get("independent_step_check") if isinstance(cached_report,dict) else None
                step_file=self.output/"frame.step"
                if (isinstance(cached_check,dict) and cached_check.get("valid") and step_file.is_file()
                        and cached_check.get("step_sha256")==_digest(step_file)):
                    measured=cached_check
                else:
                    measured=self._verify(self.output,Path(temp))
            report=_read(self.output/"validation.json")
            decision=report["drawing_plan"]["model_decision"]
            review=[f"{k} {v['label_zh']} 已省略且未记录理由。请复核原图 {', '.join(v['handles'])}；可用同一方案编号调整选择并重新构建。"
                    for k,v in decision.get("feature_decisions",{}).items() if not v["included"] and not v["exclude_reason"]]
            result={"ok":True,"source_sha256":self.sha,"plan_sha256":key,"provenance":decision["provenance"],
                    "feature_decisions":decision.get("feature_decisions",{}),"feature_review":review,
                    "formed_plate_choices":decision.get("formed_plate_choices",[]),
                    "verified":measured,"unknowns":decision["unknowns"],"artifact_source":"conversation",
                    "artifacts":{key:str(self.output/file) for key,file in ARTIFACTS.items()}}
            if name=="verify_frame":
                result["detail_audit"]=self._audit_details(key,Path(temp))
                result["artifacts"]["detail_audit"]=str(self.output/"detail_audit.json")
            if decision.get("workflow") or (self.require_detail_review and name=="verify_frame"):
                workflow=copy.deepcopy(decision.get("workflow",{}))
                if name=="verify_frame":
                    audit=result["detail_audit"]
                    workflow=audit.pop("prebuild_review",workflow)
                    workflow.update(stage="verified",audit_counts=audit["counts"],
                                    audit_open_ids=audit["audit_open_ids"])
                    if (workflow["status"]!="reviewed" or decision.get("build_scope")=="partial" or
                            audit["audit_open_ids"] or audit["source_coverage"]["status"]=="incomplete"):
                        workflow["status"]="partial"
                    workflow["next_action"]="按实测缺项回到对应原图和候选，修订后再构建和回读。" if workflow["status"]=="partial" else "报告当前图纸与实测结果。"
                result={"workflow":workflow,**result}
            return result

    def _audit_details(self,key,temp,*,project_outline=False):
        from frame_detail_audit import audit_drawing_step
        decision=self._previous()["model_decision"]
        audit=audit_drawing_step(self._decode(),self.output,source_sha256=self.sha,python=self.python,
                                 stop=self.stop,feature_items=self.feature_items,
                                 project_outline=True,
                                 unit_resolution=self._units())
        if (audit.get("source_sha256")!=self.sha or audit.get("plan_sha256")!=key
                or audit.get("step_sha256")!=_digest(self.output/"frame.step")):
            raise ValueError("图纸反查结果与当前原图、方案或 STEP 不一致。")
        self._check_source()
        audit["method_review"]=review_choices(self.plan,self._find_method_candidates,
                                              decision.get("method_decisions",[]),strict=False,
                                              versions=decision.get("method_evidence_versions",{}),
                                              formed_choices=decision.get("formed_plate_choices",[]))
        inventory=source_evidence(self._decode())
        source_decisions=decision.get("source_review",[])
        if decision.get("workflow") or self.require_detail_review:
            chosen=[uid for uid in decision["include_features"] if uid in self.feature_items]
            live=self._review_batch(key,chosen,{},decision)
            source_decisions=live["source_review"]
            audit["prebuild_review"]=live["workflow"]
            reviewed_notes=decision.get("acknowledged_notes",{})
            audit["prebuild_review"]["unreviewed_assumptions"]={uid:note for uid,note in self.assumption_items.items()
                                                               if reviewed_notes.get(uid)!=note}
            audit["method_review"]=review_choices(self.plan,self._find_method_candidates,live["method_decisions"],
                                                  strict=False,versions=live["method_evidence_versions"],
                                                  formed_choices=live["formed_plate_choices"])
        audit["source_coverage"]=compare_source(inventory,source_decisions,audit["checks"])
        detail_open=[{'id':row['id'],'label':row.get('label',''),'status':row['status'],
                      'handles':row.get('handles',[]),'reason':row.get('finding',''),
                      'model_decision':row.get('decision'),'model_reason':row.get('reason','')}
                     for row in audit['source_coverage']['items'] if row.get('requires_review',True)
                     and row.get('outstanding')]
        conformance=audit.setdefault('conformance',{'status':'within_assessed_scope','blockers':[]})
        conformance['unresolved_source_details']=len(detail_open)
        conformance['detail_obligations']=detail_open
        if detail_open:
            conformance['status']='requires_revision'
        audit["audit_open_ids"]=list(dict.fromkeys([r["id"] for r in audit["checks"] if r["status"]!="matched"]+
            [r["id"] for r in audit["source_coverage"]["items"] if r["outstanding"]]+
            [r["id"] for r in audit["method_review"]["items"] if r["status"]!="in_plan"]))
        archive=self.output/"agent_audits"
        archive.mkdir(exist_ok=True)
        projection=audit.get("projection_review")
        if projection:
            _store_projection(self.output,temp,audit)
        staged=temp/"detail_audit.json"
        _save(staged,audit)
        sha=_digest(staged)
        snapshot=temp/"audit_snapshot.json"
        shutil.copyfile(staged,snapshot)
        os.replace(snapshot,archive/(sha+".json"))
        os.replace(staged,self.output/"detail_audit.json")
        summary={k:audit[k] for k in ("source_sha256","plan_sha256","step_sha256","counts","audit_open_ids")}
        if 'conformance' in audit:
            summary['conformance']={k:v for k,v in audit['conformance'].items() if k!='detail_obligations'}
            summary['conformance']['detail_obligations']=audit['conformance'].get('detail_obligations',[])[:8]
            summary['conformance']['detail_page']="inspect_frame_details(family='coverage',plan_sha256='current')"
        if "prebuild_review" in audit:
            summary["prebuild_review"]=audit["prebuild_review"]
        summary["report_sha256"]=sha
        if projection:
            compact={k:projection[k] for k in ("status","view","tolerance_mm","coverage","limitations","overlay_sha256")
                     if k in projection}
            ordered=[r for direction in ("source_only","model_only")
                     for r in [f for f in projection.get("findings",[]) if f["direction"]==direction][:4]]
            compact["findings"]=[{k:r[k] for k in ("id","direction","geometry","edge_count","location_xz_mm","source_refs","parts",
                                                     "max_gap_mm","length_mm") if k in r}
                                 for r in ordered]
            compact["detail_page"]="inspect_frame_details(family=projection, plan_sha256=current)"
            compact["physical_markers"]=sorted(projection.get("physical_markers",[]),
                                                key=lambda r:r["status"] not in ("missing","mismatch"))[:8]
            summary["projection_review"]=compact
        summary["method_review"]=audit["method_review"]
        outline=next((r for r in audit["checks"] if r["id"]=="dropout-outline" and r["status"]=="matched"),None)
        if outline and outline.get("plates"):
            summary["measured_outline"]={"component":"后叉片","outer_edges":outline["outer_edge_count"],
                "inner_loops":len(outline["hole_edge_counts"]),"finding":outline.get("reason")}
        coverage=audit["source_coverage"]
        summary["source_coverage"]={k:v for k,v in coverage.items() if k!="items"}
        review_rows=sorted((r for r in coverage.get("items",[]) if r.get("requires_review",True)),
                           key=lambda r:(not bool(r.get("retry_hint")),not r["outstanding"],not (r.get("quantity_changes") or
                               r.get("stated_quantities") or r.get("quantity") is not None),
                               r.get("status")!="unreviewed",r["id"]))
        summary["source_coverage"]["items"]=[
            {k:r[k] for k in ("id","label","status","decision","reason","targets","finding","outstanding",
                              "quantity","quantity_changes","stated_quantities","target_readback","retry_hint") if k in r}
            for r in review_rows[:16]]
        summary["checks"]=[]
        for row in audit["checks"]:
            check={k:row[k] for k in ("id","label","status","reason","next_action","station_basis","view_clip",
                                      "drawing_station_mm","side_station_mm","station_delta_mm") if k in row}
            direction_refs=[note["handle"] for rule in row.get("source_constraints",{}).values()
                            for note in rule.get("evidence",[]) if note.get("handle")]
            check["handles"]=list(dict.fromkeys([*direction_refs,*row.get("handles",[])]))[:10]
            for key in ("expected","measured"):
                detail=row.get(key)
                if isinstance(detail,dict) and "physical_face" in detail:
                    check[key+"_physical_face"]=detail["physical_face"]
            if row.get("repair_refs"):
                check["repair_refs"]=row["repair_refs"]
            summary["checks"].append(check)
        return summary
