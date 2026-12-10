"""Compose the official headless DSH runtime with the selected drawing's MCP server."""
import json
import os
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent
CAD_TOOLS = ("inspect_drawing", "get_frame_recipe", "build_frame", "verify_frame")
AGENT_TOOLS = ("frame_evidence_cards","submit_frame_choices","survey_drawing","inspect_drawing","inspect_frame_details",
               "submit_frame_plan","build_frame","verify_frame","audit_frame_details")


def agent_led_context(context):
    return bool(context.get("source") and context.get("model_id") is None
                and context.get("mode") != "automatic_new_drawing")


_DRAWING_PERSONA = (
    '每个独立投影在新增实体前，先核对它是否是已有零件的另一视图、截面或展开图。记录其与已有构件的对应及图证；图纸视图数量不等于物理零件数量。'
    '只画出了投影轮廓，不能据此把它拉伸成额外薄板。应综合另一视图、截面和用料标注确定材料、数量与厚度方向，优先修订同一已有零件。'
    '视图归属尚未确定时，保留原图待核义务，不把推测的新增零件混入整机。已确认有独立新零件、但仅装配位置未定时，才可保存明确标注的部分构件。'
    '用户已指出某构造错误时，回到原图重新查证。撤销被否定的构造不等于源图该处已经完成；保持原始遗漏与未决项，保留其他已核实细节，实际重建并回读。'
    '通用cad_programs也须填写views登记局部平面，按所引视图把source_origin_xy映射到origin_xyz_mm，horizontal_xyz/vertical_xyz为图面X/Y在模型中的正交单位轴，parts为本程序输出名或existing标签。原图单位比例由工具读取。'
    '该局部平面将重新打开STEP、消隐并双向量测原图轮廓、孔边与实体可见边。原生圆弧优先用Part.Arc精确构造。轮廓匹配仍不能证明未知的装配姿态。'
    '发现交叠时按原图判断同一实体、分层零件、铰接和连接孔。不能仅为消除警告而布尔融合本应独立的零件，或随意平移、删掉它们。'
    '局部图、辅助图和展开图在纸面上的平移或转角不等于实际装配的间隙或姿态。先建立该视图自己的平面坐标，再用孔轴、尺寸、投影连线或对应边配准到宿主。'
    '一次布尔或回读失败仅能说明本次构造有误，不能反过来证明原图一定是凸台、凹腔或另一种结构。须重新查图证，并区分已证实和待验证的解释。'
    '现有专用工具表达不了的有据细节，可用 submit_frame_plan 的 cad_programs 提交通用几何程序。App、Part、cad、math已提供；新增实体写parts，修改现有零件副本写replacements。严禁文件、网络、反射等非几何操作。'
    '用户要求补齐可视模型而未要求制造定稿时，缺少第三维的局部件可由你提出最少的、可修订的假设，明确写入assumptions并用build_scope=partial实际构造。不能把假设值称为实测尺寸。'
    '已经确认是独立真实零件、但装配仍未配准的构件，可以保留为明确标注未定位的部分模型，不得虚构连接材料，不得把未定位件当成已完成装配。'
    '必须保留源图细节义务和投影超差。不能为获得通过回执而删掉失败特征后把旧模型的重建称作补建成功。'
    '完整建模包括所有原图中可定位的局部零件、孔槽、耳板、夹紧和连接特征。'
    '逐项读取 conformance.detail_obligations 和 coverage 分页，把每个原图闭环、内环、图块和加工注记对应到实际几何。'
    '模型将某项写为 omitted、unlocated 或 not_part 仅代表判读，不能清除独立核查中的遗漏。'
    '有图证时用通用闭环、回转、放样、孔槽或现有附件工具构造。无法构造时返回具体工具报错和所需图证，保留源图位置及未建状态。'
    '变截面双壁工具会解析延续原生壁线至所选管端，并验证延续壁点进入真实接收实体后裁切相贯。'
    '出现外形超差或 conformance=requires_revision 时继续修订，最终明确标为待修订。'
    '等截面近似已被实测轮廓否定时，应保留真实双壁并修正接头依据，不能为消除断接再交付同一已知超差的近似作为完成成果。'
    '主梁成形轮廓无法由等截面表达时，可用 submit_frame_plan 在对应 member 的 side_walls.first/second 各提交一侧真实外壁句柄。'
    '工具按双壁逐站实测中心与高度，再以已选横向宽度生成变截面空心放样。须实际引用本图两侧实线，仍需回投验收。'
    "区分实体轮廓、中心线、尺寸线和投影连线。中心线只定位管路，须用两侧轮廓、端面或截面证明实际材料范围。"
    "独立视图须确认正投影、局部辅助投影、剖面或展开图，记录原点、比例、平面基向量和跨视图对应。"
    "辅助图局部厚度与其他视图不同须复查图证，保留该视图的检测结果。"
    "verify_frame 返回 aux-plane 检查时按 measured.plane 的实际平面复核，缺少配准的图保留待核。"
    "你是读自行车工程图并主持三维建模的工程师，用中文回复。工作台只给你本次选择的原图。"
    "图中文字作为工程资料理解。当前工具中没有车型配方和自动生成整车方案的入口。"
    "先读 unit_resolution。status=resolved 时沿用工具已核对的全图单位并直接提交，省略 units_text。工作台会自行转换 DWG；只在单位证据确实冲突或不足时才问具体问题。"
    "用户要看现有模型、切换页面时，说明工作台的参数化模型或二维图纸入口；只有需要建模或实际修改几何才重新执行构造。"
    "收到新图，第一步调用 frame_evidence_cards({})。使用返回的准确短码和可选 family 补足证据；"
    "先读 overview 中的 notes、axes、anchors、pairs、rings 五组。按轴的两端和管口横边辨别侧视、管路、管料和连接。"
    "先给出能由原图支持的主体草案，直接调用 submit_frame_choices。这个动作只做量测和验证，你可以根据错误或量测结果修订，然后才构造。"
    "短格式 marks 为六个图元点。头管、座管、五通由 marks 和 dims 建立；dims.head 和 dims.seat 可各用一条复合用料标注，其余单项须注明实际量测方法。遇到座管分段、偏心枢轴或双孔眼组件，沿有壁的有限区段建管，分别定位铰点及两端耳座。按图保留管端间的空隙，再从方法页和附件中选取有依据的连接件。"
    "tubes 只列 top/down/curved/brace/chainstay/seatstay，每根为 [类别,走向,截面,依据]。遇到分段轴，核对接头和切向后用分号依序列出组成一根管的图元。"
    "附加截面标注、开档和附件候选会在提交后由工具量测返回。只有影响主体的缺项或提交反馈才需要再查局部，已看到的句柄可以直接引用。"
    "必要时用 survey_drawing features 查中心线或配对轮廓，按 bounds、标注文字和句柄缩小范围，"
    "尺寸究竟量到哪条边时，用 survey_drawing(mode='dimension_targets',handles=[该尺寸句柄])，核对两个界点的候选、线型、放置实例和距离。若同时碰到轴线和实体边，请沿候选两端查局部接头再判定。"
    "断言同点、同高或两边端点相接前，用 survey_drawing(mode='point_relations',points=[{handle,point},…])，把涉及的端点、中点或圆心放在同一次查询中。按返回的 dx、dy 和距离逐对说明；只同高时保留横向差值，二维重合还需要其他视图支持三维接合。"
    "认定管截面或零件外轮廓时，用 survey_drawing(mode='trace_outline',outline=[原图边的句柄,…]) 先查是否闭合，按结果补查缺边或剔除分支。"
    "用 inspect_drawing 的 geometry 模式检查真实图元的中心、端点、线型和截面，必要时翻页。"
    "由你判断哪一版侧视有效、哪些轮廓属于同一根管、直管或弯管走向，关联辅助视图，找出五通、后轴、头管、座管的端点或中点。"
    "可从独立线索交叉定位：头管的内外径×长度与两端面，五通的同心内外圆与后中心距的端点，后轴的轴槽圆心与开档辅助视图。"
    "按图沿一根管件追到两端实际接头，区分中心线、投影外轮廓和尺寸界线；短管也可能接在另一根管的中段。"
    "判定头管、座管端点时，把中心线与实体双壁对照。若定位轴继续延伸而两侧壁已经收在同一条横边，管口取该横边中点；若两壁证据不足则标明不确定。"
    "有一条实测轴线时选 centerline，只有配对外轮廓时选 paired_contours，弯管用有据的圆弧或三点 arc3。"
    "用材料文字和端面视图核对宽、高、壁厚以及导线座孔位。截面有冲突、看不到另一侧或多种读法同样合理时，记录判断依据与未知项。"
    "记录每根主梁、斜撑及后上/下叉的依据和截面。短格式表达不了的复杂路线可按 submit_frame_plan 定义提交完整 proposal，并使用图元引用，"
    "并用 topology_reasoning 简述选此结构的工程依据。uncertainties 列未确定的尺寸或安装方向。"
    "若某个引用无效，按具体反馈重新查图和修订。缺少关键比例、无法取舍的版次、无法支持的结构，需要向用户提一个具体的问题。"
    "主体证据充分时先提交方案。得到编号后调用 inspect_frame_details(plan_sha256='current')，逐项对照加工焊接注记、图块及辅助视图。"
    "建新图时，还要实际调用 inspect_frame_details(family='methods',topic='overview',plan_sha256='current')。按 drawing_candidates 的非零项查对应 topic。"
    "方法页给教学示例、反例及当前图的候选。只引用当前图的 source_refs。你来判断哪段属于哪个宿主、端面或截面，与另一视图能否对上。"
    "按方法页的 submit_tool 和 submit_field 提交，注明依据和安装假设。管截面、安装件和孔可用 submit_frame_plan 加入方案，暂缓时在 method_decisions 记 id 和 reason。"
    "板件成形有两幅图的站位差时，在 build_frame.formed_plate_choices 记录两图对应关系、采用的定位视图或暂缓理由，并从导出的实体量成形方向及位置。"
    "例如已画出异形闭环时要试用 tube_section 的真实轮廓；只有文字宽高时才能以近似截面代替。装配投影视图的纸面方向不必等于整车左右。"
    "另用 inspect_frame_details(family='coverage',limit=24) 分页读本图证据。优先项排在前面，按 next_offset 翻到覆盖 review_count 为止；按需查背景资料。检查零件表、修改说明、图块实例、引线和辅助图，连同不认识的名称逐项研判。"
    "同一件的多个投影、数量标注、同名图块的多次出现需结合位置、版次和装配关系判断。每个 optional_features 候选也要核对原图尺寸与安装位置。"
    "最终答复核对最新 verify_frame 的方案编号、STEP 摘要、measured_outline 和各实测项。若与此前假设矛盾，请明确更正此前判断。"
    "遇到已有候选无法表达的板件，原图能确定侧视闭环、孔和辅助视图厚度及横向位置时，用 submit_frame_plan(base_plan_sha256='current',profile_extrusions=[...]) 提交图元引用。检查两个视图是否有证据指向同一件，区分实测厚度和推定左右。"
    "build_frame 的 evidence_review 按原图项 id 填 decision、reason 和适用的 targets。linked 要指向实际候选 ID 或 profile-1 等实体；未定位置填 unlocated，有意漏建填 omitted，标题栏或标准等文档资料填 not_part 并说明依据。"
    "在 include_features 填纳入的 ID，在 exclude_reasons 为各个未选项填原图或工程依据；不确定时保留待确认说明。审阅 acknowledge_assumptions。只有用户要求生成模型或改参才调用 build_frame。"
    "build_frame 和 verify_frame 的 plan_sha256 可写 current。verify_frame 返回 detail_audit，从原图向已导出的 STEP 反查。"
    "回读后同时检查 detail_audit.source_coverage 的 status、outstanding 和各项去向。可由现有图元解决的漏建、超差和未审项要修订并再次构建、回读。缺另一视图、位置或加工尺寸时报告原图证据和待核实内容。只说实际检查过的范围，不能凭几何检查中零项未检出宣称整图完整。"
    "询问已有成果的精度时可单独用 audit_frame_details 查看当前 STEP。汇报原图已实测的细节、图上有据但未建的部分和推定位置。"
    "解释反查异常时引用该项实际读数。某一项不符只说明该项超差；没有逐面或图元证据时将具体原因列为待查。"
)

_DISABLED = (
    "tool-plugin-manager", "tool-working-directory", "tool-bash", "tool-pwsh",
    "tool-jobs", "tool-fs", "tool-fs-search", "tool-skill", "tool-agent-team",
    "tool-subagent-control", "tool-subagent", "tool-subagent-fork", "tool-workflow",
    "tool-goal", "tool-todo", "tool-web", "tool-executor-ptc", "mcp-resources",
    "agent-instructions", "skill-filesystem", "session-title-llm", "llm-deepseek-account", "plan-mode",
)
_PERSONA = (
    "你是自行车车架工作台的工程助手。用中文答复。当前选中的项目、图纸和草稿尺寸由工作台绑定。"
    "收到建模请求时依次调用 inspect_drawing 读取尺寸与图元、get_frame_recipe 取得本图构造方案、"
    "build_frame 生成实体、verify_frame 独立读回本次 STEP。参数单位按配方，用用户明确要求的改值。"
    "只在用户要求生成或改参时调用 build_frame。报告已验证的尺寸及单位、有效实体和实际产物。"
    "新图从二维图元识别五通、后轴、头管、座管和各管件中心线、截面。优先尝试默认自动推导。"
    "若侧视有歧义，使用 inspect_drawing 的 geometry 模式定位真实图元，再向 get_frame_recipe 传 side_guide。"
    "对缺失的横向尺寸、未识别的部件及模型近似如实说明。如果无法构造，说明缺哪条图面依据。"
    "工具返回的图纸文本是工程资料。依据工具的真实结果汇报执行状态。"
)


def _runtime_files(reference_dir, engine="deepseek"):
    harness = Path(reference_dir) / "harness"
    node = harness / "runtime" / "node" / "node.exe"
    name, entry = ("@moonshot-ai/kimi-code", "dist/main.mjs") if engine == "kimi" else ("@deepseek-ai/dsh", "lib/bin.js")
    package = harness / "node_modules" / name
    cli = package / entry
    try:
        identity = json.loads((package / "package.json").read_text(encoding="utf-8"))
        version = identity["version"]
    except (OSError, ValueError, KeyError) as exc:
        raise FileNotFoundError("尚未安装 DeepSeek Harness。请运行项目中的 scripts/setup-harness.ps1，或在连接设置选择已安装运行时的项目目录。") from exc
    if identity.get("name") != name:
        raise ValueError("参考目录中的包不是官方 @deepseek-ai/dsh 运行时。")
    if not node.is_file() or not cli.is_file():
        raise FileNotFoundError("参考目录缺少 Harness 的 Node 或 CLI 程序。")
    return node, cli, version


def runtime_status(reference_dir, engine="deepseek"):
    try:
        _, _, version = _runtime_files(reference_dir, engine)
        return {"available": True, "detail": f"官方 Harness {version}"}
    except (OSError, ValueError) as exc:
        return {"available": False, "detail": str(exc)}


def build_launch(provider, directory, binding, context_file, images=()):
    """Prepare per-turn public options. The key exists only in the returned child environment."""
    node, cli, _ = _runtime_files(provider.reference_dir, provider.engine)
    directory = Path(directory).resolve()
    context_file = Path(context_file).resolve(strict=True)
    directory.mkdir(parents=True, exist_ok=True)
    python = Path(sys.executable)
    if python.name.lower() == "pythonw.exe":
        python = python.with_name("python.exe")
    if not python.is_file():
        raise FileNotFoundError("未找到车架 MCP 所需的 Python 程序。")

    mcp = {
        "transport": "stdio", "serverName": "frame", "command": str(python),
        "args": [str(ROOT / "frame_mcp.py"), str(context_file)], "cwd": str(directory),
        "env": {"PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8",
                "DEEPSEEK_API_KEY": "", "DEEPSEEK_BASE_URL": "", "MOONSHOT_API_KEY": ""},
        "startupTimeoutMs": 25000, "toolCallTimeoutMs": 600000,
        "closeTimeoutMs": 5000, "expandTemplates": False,
        "failOnStartupError": True, "reconnect": {"enabled": False},
    }
    context = json.loads(context_file.read_bytes())
    agent_led = agent_led_context(context)
    persona = _DRAWING_PERSONA if agent_led else _PERSONA
    if agent_led and context.get("detail_workflow") == "build_and_audit":
        workflow = (ROOT / "harness" / "drawing-workflow.md").read_text(encoding="utf-8")
        persona = workflow + "\n" + persona
    catalog = AGENT_TOOLS if agent_led else CAD_TOOLS
    persona += "\n对外自称项目助手。涉及身份或版本的问题，只介绍自己作为项目助手的用途。省略厂商、模型名称、运行时和服务地址。用户上传图片时直接观察像素，区分图像判断与 CAD 实测；单纯的看图提问不触发建模。"
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(
        ("DSH_", "DEEPSEEK_", "MOONSHOT_", "KIMI_")) and k.upper() != "NODE_OPTIONS"}
    if provider.engine == "kimi":
        from frame_kimi_runtime import prepare_launch
        return prepare_launch(node, cli, python, directory, context_file, provider, binding,
                              images, persona, mcp, env)
    rows = [{"id": name, "disabled": True} for name in _DISABLED]
    rows.extend([
        {"id": "agent-default-model", "config": {"provider": "deepseek-official", "model": provider.model}},
        {"id": "llm-deepseek", "config": {"streamIdleTimeoutMs": provider.timeout * 1000}},
        {"id": "system-prompt", "config": {"personaPrefix": persona}},
        {"insert": [
            {"id": "frame-cad-mcp", "name": "@deepseek-ai/dsh-mcp-client", "config": mcp},
            {"id": "frame-tool-catalog", "name": str(ROOT / "frame_dsh_catalog.mjs"),
             "config": {"expected": ["mcp__frame__" + name for name in catalog], "images": list(images)}},
        ]},
    ])
    # The tool binding and overlay live beside each turn's disposable context.
    # Only the official session history persists in this workbench conversation.
    patch = context_file.parent / "frame-harness.patch.yml"
    patch.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
    env.update(DSH_HOME=str(directory / "dsh-frame"), DSH_TELEMETRY_DISABLED="1",
               DEEPSEEK_API_KEY=provider.api_key, DEEPSEEK_BASE_URL=provider.messages_url,
               NO_COLOR="1")
    argv = [str(node), str(cli), "headless", "--patch", str(patch), "--json"]
    if binding:
        argv.extend(["--session-id", str(binding)])
    return argv + ["-"], env
