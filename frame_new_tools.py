"""Derive a new frame from the selected drawing without consulting a model catalog."""
import copy
import hashlib
import json
import math
import os
from pathlib import Path
import sys
import tempfile

from build import model_lock, publish_build, recover_pending, run_cad_process
from dwg_import import convert_drawing
from frame_drawing_evidence import inspect_dxf, query_geometry
from frame_drawing_guide import DIMENSION_REF, GUIDE_SCHEMA, dimension_from_entity, guided_side
from frame_tool_schema import INSPECT_TOOL, _tool


ROOT = Path(__file__).resolve().parent
ARTIFACTS = {"step":"frame.step", "parametric":"parametric.FCStd", "mesh":"mesh.json",
             "validation":"validation.json", "parameters":"parameters.json"}
EDITABLE = ("head_length","head_od","head_id","bb_width","bb_od","bb_id","seat_od","seat_wall",
            "rear_spacing","dropout_thickness","seat_ream_dia","seat_ream_depth")
NEW_TOOLS = [
    INSPECT_TOOL,
    _tool("get_frame_recipe", "首次建模。直接从本图识别五通、头管、座管、后轴、管路、截面及横向尺寸。默认自动提取。布局不明确时可传 side_guide 选择图元点，尺寸可传 dimension_guide 指定实测图元。返回证据与假设。", {"side_guide":GUIDE_SCHEMA,
          "dimension_guide":{"type":"object","properties":{key:DIMENSION_REF for key in EDITABLE},"additionalProperties":False}}),
    _tool("build_frame","使用本图新提取的构造方案生成 STEP 和参数化 FreeCAD 实体。默认不改原图尺寸。仅在用户要求改型时传 overrides。",{
        "overrides":{"type":"object","properties":{k:{"type":"number","exclusiveMinimum":0} for k in EDITABLE},
                     "additionalProperties":False}}),
    _tool("verify_frame","独立进程重新打开本会话从新图生成的 STEP，实测几何并标出尚未验证的特征。"),
]


def _read(file):
    return json.loads(Path(file).read_text(encoding="utf-8-sig"))


def _save(file,value):
    Path(file).write_text(json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2),encoding="utf-8")


def _digest(file):
    with Path(file).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


class DrawingReadbackError(ValueError):
    """The exported geometry failed an independent, reproducible STEP measurement."""


class NewDrawingTools:
    definitions = NEW_TOOLS

    def __init__(self, source, output_dir, stop=None, python=None, scratch=None, confirmed_drawing_units=None):
        self.source = Path(source).resolve() if source else None
        self.output = Path(output_dir).resolve()
        self.python = python or sys.executable
        self.stop = stop
        self.scratch = scratch
        self.session = None
        self.sha = None
        self.dxf = None
        self.converter = None
        self.plan = None
        self.confirmed_drawing_units = confirmed_drawing_units
        self._unit_info = None

    def close(self):
        if self.session:
            self.session.cleanup()
            self.session = None
            self.dxf = None

    def _check_source(self):
        if self.stop is not None and self.stop.is_set():
            raise RuntimeError("本次建模已取消。")
        if not self.source or not self.source.is_file() or self.source.suffix.lower() not in (".dwg",".dxf"):
            raise ValueError("请选择可读取的 DWG 或 DXF 原图。")
        sha = _digest(self.source)
        if self.sha and self.sha != sha:
            raise ValueError("此次操作期间源图发生变化，请重新发起读图。")
        self.sha = sha

    def _decode(self):
        if not self.dxf:
            self.session = tempfile.TemporaryDirectory(dir=self.scratch, prefix="frame-sheet-")
            target = Path(self.session.name)/"sheet.dxf"
            self.converter = convert_drawing(self.source,target)
            self._check_source()
            self.dxf = target
        return self.dxf

    def _inspect(self, args):
        path = self._decode()
        mode = args.get("mode","dimensions")
        if mode=="geometry":
            evidence=query_geometry(path, handles=args.get("handles"),bounds=args.get("bounds"),
                                    offset=args.get("offset",0),limit=args.get("limit",16))
        elif mode=="dimensions" and not {"handles","bounds"}.intersection(args):
            evidence=inspect_dxf(path,offset=args.get("offset",0),limit=args.get("limit",16))
        else:
            raise ValueError("尺寸读取使用 dimensions，查找句柄或图面范围请使用 geometry。")
        return {"ok":evidence.get("status")!="unsupported_binary","mode":"new_drawing","source":self.source.name,
                "sha256":self.sha,"decoder":self.converter,"evidence":evidence,
                "unit_resolution":self._units(),"next_step":"get_frame_recipe"}

    def _units(self):
        from frame_units import bound_unit, drawing_unit_info
        if self._unit_info is None:
            self._unit_info=drawing_unit_info(self._decode(),bound_unit(self.confirmed_drawing_units,self.sha))
        return self._unit_info

    def _previous(self):
        report=self.output/"validation.json"
        if report.is_file():
            plan=_read(report).get("drawing_plan",{})
            if plan.get("mode")=="new_drawing" and plan.get("source_sha256")==self.sha:
                return plan
        return {}

    def _derive(self, guide=None, dimension_guide=None):
        from frame_infer_fittings import infer_fittings
        from frame_infer_sections import infer_sections
        from frame_infer_side import infer_side
        path=self._decode()
        units=self._units()
        if units["status"]!="resolved":
            raise ValueError(units["detail"])
        if self.plan is None or guide is not None or dimension_guide is not None:
            prior=self.plan or self._previous()
            if guide is None: guide=prior.get("side_guide")
            if dimension_guide is None: dimension_guide=prior.get("dimension_guide",{})
            if not isinstance(dimension_guide,dict) or set(dimension_guide)-set(EDITABLE):
                raise ValueError("尺寸指引含未支持的参数。")
            side=guided_side(path,guide,unit_info=units) if guide is not None else infer_side(path,unit_info=units)
            side['lateral_axis']='positive_y_rider_left'
            sections=infer_sections(path,side,unit_info=units)
            for key,ref in dimension_guide.items():
                value=dimension_from_entity(path,ref,unit_info=units)
                if value<=0: raise ValueError("驱动尺寸必须大于零。")
                sections["values"][key]=round(value,6)
                sections["evidence"][key]={"method":"selected_drawing_geometry","handles":[ref["handle"]],
                                           "measurement":ref["measure"],"value_mm":value}
            fittings=infer_fittings(path,side,sections)
            plan={"schema":2,"mode":"new_drawing","source":self.source.name,"source_sha256":self.sha,
                  "decoder":self.converter,"units":"mm","unit_resolution":units,"side":side,"sections":sections,
                  "dimension_guide":dimension_guide,"fittings":fittings["fittings"],
                  "unresolved_fittings":fittings["unresolved"]}
            if guide is not None:
                plan["side_guide"]=guide
            self.plan=plan
        return self.plan

    def _recipe(self, args):
        plan=self._derive(args.get("side_guide"),args.get("dimension_guide"))
        side,sections=plan["side"],plan["sections"]
        values={**side.get("dimensions",{}),**sections["values"]}
        return {"ok":True,"mode":"new_drawing","source":self.source.name,"landmarks_xz_mm":side["landmarks"],
                "members":[{k:m[k] for k in ("name","role","section","handles") if k in m} for m in side["members"]],
                "drawing_dimensions":values,"editable_parameters":[key for key in EDITABLE if values.get(key) is not None],
                "prior_user_overrides":self._previous().get("user_overrides",{}),
                "dimension_evidence":sections.get("evidence",{}),
                "fittings":[{key:f[key] for key in ("kind","name","length_mm","od_mm","id_mm","bore_mm","handles") if key in f}
                            for f in plan["fittings"]],
                "unresolved_fittings":plan["unresolved_fittings"],
                "assumptions":[*side.get("assumptions",[]),*sections.get("assumptions",[])],
                "next_step":"build_frame"}

    def _verify(self, directory, work):
        report=_read(directory/"validation.json")
        plan=report.get("drawing_plan",{})
        if plan.get("mode")!="new_drawing" or plan.get("source_sha256")!=self.sha:
            raise ValueError("当前 STEP 与所选新图来源不一致，请重新构造。")
        result=work/"step_check.json"
        run_cad_process(self.python,[ROOT/"frame_new_kernel.py","verify",directory,result],self.stop)
        measured=_read(result)
        if not measured.get("valid"):
            failed=[{k:entry[k] for k in ("field","expected","measured","unit","tolerance") if k in entry}
                    for entry in measured.get("parameter_checks",[]) if not entry.get("passed")]
            problems=[]
            if measured.get("connected") is False:
                groups=measured.get("connected_sets",[])
                problems.append("在接触容差 "+str(measured.get("contact_tolerance_mm"))+
                                " mm 下分为 "+str(len(groups))+" 组："+json.dumps(groups,ensure_ascii=False))
                if measured.get("closest_disconnections"):
                    problems.append("分离零件最近实测距离和两边界点 (mm)："+
                                    json.dumps(measured["closest_disconnections"],ensure_ascii=False))
            if failed:
                problems.append("不符的实测项："+json.dumps(failed[:16],ensure_ascii=False))
            detail="\n".join(problems) or "回读未能取得有效实体。"
            raise DrawingReadbackError("本次 STEP 未通过独立回读。\n"+detail+"\n请根据原图修改相关构件或登记仍未建的部位。")
        return measured

    def _build(self, overrides, work):
        plan=copy.deepcopy(self._derive())
        fields=plan["sections"]["values"]
        if not isinstance(overrides,dict) or set(overrides)-set(EDITABLE):
            raise ValueError("只能修改已登记的可编辑尺寸。")
        changes={**self._previous().get("user_overrides",{}),**overrides}
        for key,value in changes.items():
            if fields.get(key) is None and key not in plan["side"].get("dimensions",{}):
                raise ValueError("图纸未建立该尺寸的驱动关系：" + key)
            if type(value) not in (int,float) or not 0<value<math.inf:
                raise ValueError("尺寸应为有限正数：" + key)
        plan["user_overrides"]=changes
        plan["drawing_values"]=dict(fields)
        fields.update(changes)
        stage=work/"model"
        stage.mkdir()
        plan_file=work/"plan.json"
        _save(plan_file,plan)
        live_file=self.output/"live_build.json"
        try:
            run_cad_process(self.python,[ROOT/"frame_new_kernel.py","build",plan_file,stage,"--live-file",live_file],self.stop)
            measured=self._verify(stage,work)
            report=_read(stage/"validation.json")
            report["independent_step_check"]=measured
            _save(stage/"validation.json",report)
            self._check_source()
            publish_build(stage,self.output)
            steps_file=stage/"build_steps.json"
            if steps_file.is_file():
                try:
                    os.replace(steps_file,self.output/"build_steps.json")
                except OSError:
                    pass
        finally:
            try:
                live_file.unlink()
            except OSError:
                pass
        return measured

    def call(self, name, arguments=None):
        args={} if arguments is None else arguments
        definition=next((t["function"] for t in NEW_TOOLS if t["function"]["name"]==name),None)
        if not definition or not isinstance(args,dict) or set(args)-set(definition["parameters"]["properties"]):
            raise ValueError("无法识别该新图工具或参数。")
        self._check_source()
        if name=="inspect_drawing":
            return self._inspect(args)
        if name=="get_frame_recipe":
            if recover_pending(self.output) is None: raise RuntimeError("本会话正在发布模型。")
            return self._recipe(args)
        with model_lock(self.output), tempfile.TemporaryDirectory(dir=self.output.parent,prefix=".new-frame-") as tmp:
            if name=="build_frame":
                measured=self._build(args.get("overrides",{}),Path(tmp))
            else:
                if not (self.output/"frame.step").is_file():
                    raise ValueError("本会话尚未生成新图的 STEP。")
                measured=self._verify(self.output,Path(tmp))
                self._check_source()
            params=_read(self.output/"parameters.json")
        return {"ok":True,"mode":"new_drawing","source":self.source.name,"source_sha256":self.sha,
                "verified":measured,"parameters":params,"artifact_source":"conversation",
                "artifacts":{key:str(self.output/name) for key,name in ARTIFACTS.items()}}


def run_new_drawing(context, post, stop):
    """Offline UI command using the same four methods exposed to the official agent."""
    tools=NewDrawingTools(context["source"],context["output_dir"],stop=stop,
                          confirmed_drawing_units=context.get("confirmed_drawing_units"))
    try:
        for name,label in (("inspect_drawing","读取当前图纸"),("get_frame_recipe","从图面识别车架"),
                           ("build_frame","构建参数化实体"),("verify_frame","重新打开 STEP 实测尺寸")):
            post("activity","本机工具 · "+label)
            result=tools.call(name)
            if not result["ok"]:
                raise ValueError("无法取得有效新图证据。")
            if name=="build_frame":
                post("built",result)
        check=result["verified"]
        count=check["solid_count"]
        measurements=len(check["parameter_checks"])
        report=_read(tools.output/"validation.json")
        plan=report["drawing_plan"]
        pending=list(dict.fromkeys([*plan.get("unresolved_fittings",[]),
                                   *plan["sections"].get("assumptions",[])]))
        summary=f"已按当前图纸生成 STEP 和可编辑 FreeCAD 模型。重新打开 STEP 后，{count} 个有效实体相接，{measurements} 项尺寸及位置检查通过。"
        if pending:
            summary += "\n图上还有待确认之处，例如 " + pending[0]
        return summary+"\n可在「图纸依据」查看图元、推定值和未决项。"
    finally:
        tools.close()
