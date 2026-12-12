"""Connect one workbench conversation to an official DSH agent with a local CAD MCP."""
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import queue
import re
import subprocess
import tempfile
import threading
import time

from frame_dsh_runtime import agent_led_context, build_launch, runtime_status
from frame_provider import load_provider


TOOL_LABELS = {"inspect_drawing": "读取图纸尺寸和图元", "get_frame_recipe": "核对车型和参数依据",
               "survey_drawing":"浏览原图、视图与标注","submit_frame_plan":"提交模型判读的车架方案",
               "frame_evidence_cards":"读取工程图候选与尺寸","submit_frame_choices":"提交管路与截面选择",
               "inspect_frame_details":"核对原图局部视图和加工标注","audit_frame_details":"对照原图检查 STEP 细节",
               "build_frame": "构建参数化实体", "verify_frame": "重新打开 STEP 实测尺寸"}


def extended_path(path):
    """Give Windows file APIs access to nested conversation and evidence paths."""
    absolute = str(Path(path).resolve())
    if os.name != "nt" or absolute.startswith("\\\\?\\"):
        return absolute
    if absolute.startswith("\\\\"):
        return "\\\\?\\UNC\\" + absolute[2:]
    return "\\\\?\\" + absolute


def connection_status(settings, key=""):
    try:
        provider = load_provider(settings, key)
        engine = runtime_status(provider.reference_dir, provider.engine)
        if not engine["available"]:
            raise ValueError("请运行项目安装脚本，补全当前线路的运行组件。")
        return {"ready": True, "label": "本机配置就绪",
                "detail": "运行组件和访问密钥已就绪。可测试在线连接。"}
    except (OSError, ValueError) as exc:
        return {"ready": False, "label": "待配置", "detail": str(exc)}


class _JobLimits(ctypes.Structure):
    _fields_ = [("process_time", ctypes.c_longlong), ("job_time", ctypes.c_longlong),
                ("flags", wintypes.DWORD), ("working_min", ctypes.c_size_t),
                ("working_max", ctypes.c_size_t), ("processes", wintypes.DWORD),
                ("affinity", ctypes.c_size_t), ("priority", wintypes.DWORD),
                ("schedule", wintypes.DWORD)]


class _ExtendedLimits(ctypes.Structure):
    _fields_ = [("basic", _JobLimits), ("io_counters", ctypes.c_ulonglong * 6),
                ("memory_limits", ctypes.c_size_t * 4)]


def _process_job(process):
    """Keep the CAD subprocess tree bound to the desktop application's lifetime."""
    if os.name != "nt":
        return None
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    job = kernel.CreateJobObjectW(None, None)
    if not job:
        return None
    limits = _ExtendedLimits()
    limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if (kernel.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits))
            and kernel.AssignProcessToJobObject(job, int(process._handle))):
        return lambda: kernel.CloseHandle(job)
    kernel.CloseHandle(job)
    return None


def _diagnostic(message, key):
    # stderr can include model reasoning, before the actual connection error.
    clean = message.replace(key, "[已隐藏]") if key else message
    low = clean.lower()
    if re.search(r'\b(401|403)\b', low):
        return "在线服务拒绝了这次认证，请检查当前 API 密钥及其权限。"
    if re.search(r'\b402\b', low) or any(s in low for s in ("insufficient balance", "insufficient_balance", "余额不足")):
        return "在线服务返回余额或配额不足，请检查账户额度。"
    if re.search(r'\b429\b', low):
        return "在线服务限流，请稍后重试。"
    if re.search(r'\b404\b', low) or "model not found" in low:
        return "在线服务未找到请求的模型或 API 路径，请核对参考项目的模型设置。"
    if ("image" in low or "attachment" in low) and any(s in low for s in
            ("too large", "too many", "limit", "exceed", "unsupported", "invalid image", "decode")):
        return "在线服务无法接收这组图片。请减少图片数量、缩小尺寸或重新导出 PNG/JPEG 后发送。"
    if re.search(r'\b(400|422)\b', low):
        return "在线服务拒绝了请求格式，请核对模型名称及其工具调用支持。"
    if re.search(r'\b(500|502|503|504)\b', low):
        return "在线服务暂时未能完成请求，请稍后重试。"
    missing_module = re.search(r"""\bmodulenotfounderror:\s*no module named ['"]([a-z_][a-z0-9_.]{0,100})['"]""", low)
    if missing_module and ("frame_mcp.py" in low or ("mcp" in low and "connection closed" in low)):
        return f"本机车架工具加载失败，缺少 Python 模块 {missing_module[1]}。请核对工作台文件和 FreeCAD 环境。"
    if any(term in low for term in ("enotfound", "eai_again", "getaddrinfo", "connect_error",
                                     "eacces", "econnrefused", "failed to fetch", "fetch failed",
                                     "network error", "socket hang up", "connection error",
                                     "messages transport failed", "could not reach https://api.deepseek.com")):
        return "无法连接在线服务。请检查本机网络、DNS 或代理设置。"
    if "invalid request:" in low or "invalid_request" in low:
        return "在线服务拒绝了请求格式，请检查附件和工具配置。"
    if "timeout" in low or "timed out" in low:
        return "在线服务或本机工具响应超时。"
    if "session" in low and ("does not exist" in low or "recorded in" in low):
        return "原在线会话已移动或缺失，请新建建模会话。"
    if "工具目录" in clean or "mcp" in low:
        return "车架工具加载或执行失败，请检查工作台文件和 FreeCAD 环境。"
    return "本次在线请求失败。"  # Never persist raw native stderr or credentials.


MODEL_SILENCE_FLOOR = 240
MODEL_SILENCE_MARGIN = 45
TOOL_SILENCE_LIMIT = 650  # The MCP client's own timeout is 600 seconds.
EXIT_DRAIN_LIMIT = 3
POLL_SECONDS = .2


class MalformedToolReply(RuntimeError):
    """The official provider rejected the model's tool-argument JSON."""


def _stream_events(process, stop, post, key, timeout, receipt, trace=None, live_file=None):
    lines = queue.Queue()
    tail = bytearray()
    def read_out():
        try:
            for line in process.stdout:
                lines.put(line)
        finally:
            lines.put(None)
    def read_errors():
        while chunk := process.stderr.read1(4096):
            tail.extend(chunk)
            del tail[:-12000]
    reader = threading.Thread(target=read_out, daemon=True)
    errors = threading.Thread(target=read_errors, daemon=True)
    reader.start()
    errors.start()
    answer = ""
    problem = ""
    malformed = False
    last_receipts = {}
    last_event = time.monotonic()
    exit_seen = None
    active_calls = {}
    step_number = None
    last_display = 0.
    step_started = time.monotonic()
    provider_phases = {"provider_start","provider_chunk","provider_end","retry_wait","retry_start"}

    def progress(phase, **fields):
        if trace: trace(phase, fields)

    def check_cancel():
        if stop.is_set():
            receipt.with_name("cancel").touch()
            progress("cancelled")
            raise RuntimeError("本次请求已停止。")

    def check_idle(now):
        limit=TOOL_SILENCE_LIMIT if active_calls else max(MODEL_SILENCE_FLOOR,timeout+MODEL_SILENCE_MARGIN)
        if now-last_event > limit:
            phase=("cad" if any(n in ("build_frame","verify_frame") for n in active_calls.values())
                   else "drawing_tool" if active_calls else "provider")
            progress("idle_timeout",stage=phase,idle_s=round(now-last_event,1))
            stage={"cad":"本机 CAD","drawing_tool":"本机图纸工具","provider":"在线回复"}[phase]
            raise RuntimeError(f"等待{stage}超时，连续 {limit:g} 秒未收到进度。")
    def report_build():
        changed=[]
        targets=[("workflow",receipt.with_name("workflow.json")),("built",receipt),
                 ("verified",receipt.with_name("verified.json"))]
        if live_file is not None:
            targets.append(("build_step",live_file))
        for tag, file in targets:
            try:
                stamp=file.stat().st_mtime_ns
            except FileNotFoundError:
                continue
            if stamp!=last_receipts.get(tag):
                changed.append((stamp,tag,file))
        for stamp,tag,file in sorted(changed,key=lambda item:item[0]):
            try:
                payload=json.loads(file.read_bytes())
            except (OSError, ValueError):
                continue
            post(tag,payload)
            if tag!="build_step":
                progress(tag)
            last_receipts[tag]=stamp
    try:
        while True:
            check_cancel()
            report_build()
            try:
                line = lines.get(timeout=POLL_SECONDS)
            except queue.Empty:
                now=time.monotonic()
                if process.poll() is not None:
                    # A child can inherit a pipe and delay EOF after the runner exits.
                    if exit_seen is None: exit_seen=now
                    if now-exit_seen>=EXIT_DRAIN_LIMIT: break
                    continue
                check_idle(now)
                continue
            if line is None:
                break
            try:
                event = json.loads(line)
            except (UnicodeError, ValueError):
                check_idle(time.monotonic())
                continue
            if not isinstance(event, dict):
                check_idle(time.monotonic())
                continue
            tag = event.get("type")
            if tag=="frame_progress":
                phase=event.get("phase")
                if phase not in provider_phases:
                    check_idle(time.monotonic())
                    continue
                last_event=time.monotonic()
                fields={k:event[k] for k in ("turn","step","retry") if type(event.get(k)) is int}
                progress(phase,**fields)
                if phase=="provider_start":
                    step_number=fields.get("step")
                    step_started=last_event
                    last_display=0.
                if phase in ("provider_start","provider_chunk") and last_event-last_display>=12:
                    last_display=last_event
                    step_label=f"第 {step_number} 轮" if step_number else "当前轮次"
                    post("progress",f"助手正在判读 · {step_label} · {int(last_event-step_started)} 秒")
                elif phase=="retry_wait":
                    post("progress","在线服务等待重试…")
                continue
            if tag not in ("session","status","tool_call","tool_result","thinking","text","error","final"):
                check_idle(time.monotonic())
                continue
            last_event=time.monotonic()
            if tag == "session" and event.get("sessionId"):
                progress("session_bound")
                post("bind", event["sessionId"])
            elif tag=="status" and event.get("phase") in ("turn_start","step_start","step_end","turn_end"):
                progress(event["phase"],**{k:event[k] for k in ("turn","step") if type(event.get(k)) is int})
            elif tag == "tool_call":
                name = str(event.get("tool", "")).removeprefix("mcp__frame__")
                active_calls[event.get("callId")]=name
                progress("tool_call",tool=name if name in TOOL_LABELS else "other",
                         projection_truncated=bool(event.get("truncated")))
                post("activity", "车架工具 · " + TOOL_LABELS.get(name, "处理图纸"))
            elif tag == "tool_result":
                name=active_calls.pop(event.get("callId"),None)
                progress("tool_result",tool=name if name in TOOL_LABELS else "other",
                         ok=event.get("status")=="completed",projection_truncated=bool(event.get("truncated")))
            elif tag == "error":
                progress("runner_error")
                problem = str(event.get("message", ""))
            elif tag == "final":
                progress("final")
                answer = event.get("text") or ""
                reason = event.get("reason") or {}
                if reason.get("kind") == "error":
                    error=reason.get("error", "")
                    problem=str(error)
                    if isinstance(error,dict) and error.get("code")=="MALFORMED_RESPONSE":
                        detail=str(error.get("message","")).casefold()
                        malformed="json" in detail
                        if malformed:
                            progress("invalid_tool_json")
        until=time.monotonic()+8
        while process.poll() is None:
            check_cancel()
            if time.monotonic()>=until:
                raise RuntimeError("助手进程已关闭输出流，但未正常退出。")
            stop.wait(POLL_SECONDS)
        errors.join(.3)
        progress("process_exit",exit_code=process.returncode)
        if malformed:
            raise MalformedToolReply("在线服务发出的工具参数不是有效 JSON，本轮未完成。")
        if process.returncode or problem or not answer.strip():
            raise RuntimeError(_diagnostic(problem + "\n" + tail.decode("utf-8", "replace"), key))
        return answer.replace(key, "[已隐藏]") if key else answer
    finally:
        report_build()


def _harness_attempt(prompt, directory, binding, provider, post, stop, context, resume_count):
    if stop.is_set():
        raise RuntimeError("本次请求已停止。")
    directory = Path(directory).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=extended_path(directory), prefix="turn-") as temp:
        context_file = directory / Path(temp).name / "drawing.json"
        drawing = dict(context)
        images = drawing.pop("images", ())
        context_file.write_text(json.dumps(drawing, ensure_ascii=False, default=os.fspath), encoding="utf-8")
        command, env = build_launch(provider, directory, binding, context_file, images)
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        started=time.monotonic()
        def trace(phase, fields):
            # Session tool payloads remain in DSH. Persist only stage names and counters here.
            row={"run":context_file.parent.name,"utc":time.strftime("%Y-%m-%dT%H:%M:%SZ",time.gmtime()),
                 "elapsed_s":round(time.monotonic()-started,2),"phase":phase,**fields}
            try:
                with (directory/"frame_activity.jsonl").open("a",encoding="utf-8") as file:
                    file.write(json.dumps(row,ensure_ascii=False)+"\n")
            except OSError:
                pass  # Diagnostics must not break a model request.
        # Headless reads stdin to EOF before agent.followup. A seekable file delivers
        # both the full prompt and EOF without ever blocking the stdout/stderr pumps.
        with tempfile.TemporaryFile(dir=temp) as task_input:
            task_input.write(prompt.encode("utf-8"))
            task_input.seek(0)
            with subprocess.Popen(command, cwd=directory, env=env, stdin=task_input,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=flags) as process:
                close_job = _process_job(process)
                try:
                    if resume_count:
                        trace("resume_malformed",{"attempt":resume_count})
                    trace("launch",{})
                    return _stream_events(process, stop, post, provider.api_key, provider.timeout,
                                          context_file.with_name("built.json"),trace,
                                          live_file=(Path(context["output_dir"])/"live_build.json") if context.get("output_dir") else None)
                finally:
                    if close_job:
                        close_job()
                    elif process.poll() is None and os.name == "nt":
                        subprocess.run(["taskkill.exe", "/PID", str(process.pid), "/T", "/F"],
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                       creationflags=flags, timeout=10)
                    if process.poll() is None:
                        process.kill()


def _projection_followup(audit):
    projection=audit.get("projection_review") or {}
    markers=[r for r in projection.get("physical_markers",[]) if r["status"] in ("missing","mismatch")
             or (r["id"].startswith("aux-plane-") and r["status"]=="unresolved")]
    findings=sorted(projection.get("findings",[]),key=lambda row:
                    row.get("isolated_projection",{}).get("status")=="matched_in_isolation")
    if markers or findings:
        locations=[]
        for row in markers[:4]+findings[:3]:
            loc=row.get("location_xz_mm")
            if not loc: continue
            refs=row.get("handles") or [ref["handle"] for ref in row.get("source_refs",[]) if ref.get("handle")]
            label=row.get("label") or {"source_only":"原图实线待复核","model_only":"STEP 多出的投影边待复核"}.get(row.get("direction"),"投影待复核")
            locations.append(f"{label} {row['id']}（X {loc[0]:g}、Z {loc[1]:g} mm，"
                             f"{'、'.join(refs[:4] or row.get('parts',[])[:3]) or '已配准侧视'}）")
        if locations:
            has_closed=any(r.get("geometry")=="closed_source_contour" for r in findings[:6])
            closed_hint=(" 发现侧视原图存在未建的闭合轮廓（如座口夹紧耳板/夹环、凸台或支架）及/或管上圆孔，请核对 "
                         "inspect_frame_details(plan_sha256='current') 返回的 uncovered_closed_details 与 on_tube_through_holes："
                         "（1）与空心管重叠的夹环/套筒用 optional_features 或 cad.wrap_collar(...) 绕管外壁同轴包覆（严禁 y=0 穿模），"
                         "外贴耳板对称偏置到管壁外侧；（2）管件上的圆形默认用 cad.through_hole(existing[管件名], (x, z), d) 钻成贯穿通孔。"
                         "请将上述所有未建细节合并在同一次 submit_frame_plan(base_plan_sha256='current', cad_programs=[...]) 中实际补建并 verify_frame。"
                         if has_closed else "")
            return ("请沿本图回投差异定位原图和 STEP："+"；".join(locations)+"。"
                    "用 inspect_frame_details(family=projection) 分页查看图元与实测。独立视图须按该项 plane 的局部平面核对。"
                    "先处理实体复测确认的缺项。若 isolated_projection 列出完整重合的零件，先核对遮挡；其余线段再查变截面、简化画法和视图归属。"
                    +closed_hint
                    +"有图证的修订后重新构建、verify_frame 并复查原站位。缺少关键尺寸或视向时，写明该处未决依据。")
    return None


def _detail_followup(answer,receipts):
    original=_engineering_followup(answer,receipts)
    projection=_projection_followup(receipts.get("verified",{}).get("detail_audit",{}))
    if projection and original:
        return projection+"\n"+original
    return projection or original


def _engineering_followup(answer,receipts):
    work = receipts.get("workflow")
    if work and "built" not in receipts and "verified" not in receipts:
        pending = work.get("pending_ids", [])
        operations=work.get("operations_to_review") or []
        geometry=("先按当前方法页核对 "+ "、".join(r["topic"] for r in operations)
                  +"，把有依据的 proposal 实际提交给 submit_frame_plan(base_plan_sha256=current)，字段为 "
                  +"、".join(r["field"] for r in operations)+"。") if operations else ""
        ids = "、".join(str(uid) for uid in pending[:8])
        count = work.get("counts",{}).get("pending",len(pending))
        return (f"本图已保存主体和工作单，尚无 STEP。待核 {count} 项。"
                +geometry+ (f"图证清单从 {ids} 开始，" if ids else "")
                + "沿用当前方案和已保存的审阅记录，完成可定位的构件。原图确实缺尺寸或安装位置时，"
                  "用 build_scope=partial 提交带未决清单的模型，保留未审近似，随后实际调用 verify_frame。")
    if "built" in receipts and "verified" not in receipts:
        return "本轮已构建。请对当前 STEP 调用 verify_frame，按返回的图纸细节对照检查现有成果。"
    if "verified" in receipts:
        verification=receipts["verified"]
        audit=verification.get("detail_audit",{})
        undecided=[r for r in audit.get("method_review",{}).get("items",[]) if r.get("status")=="needs_review"]
        if undecided:
            topics="、".join(dict.fromkeys(r["topic"] for r in undecided))
            hints=" ".join(dict.fromkeys(r["review_hint"] for r in undecided if r.get("review_hint")))
            return ("STEP 已回读，原图还有方法候选未给出去向。请用 inspect_frame_details(family='methods',topic=对应题目)"
                    f" 核对 {topics}，依方法页所列的工具、字段提交选择并重建。成形板在 formed_plate_choices 记录站位取舍；"
                    "其余暂缓项在 method_decisions 记 candidate_id 和图上冲突的原因。"
                    "同时复查已有几何的超差和未经审阅的其他图证，再报告当前 STEP 的实测结果。"+hints)
        discrepancies=[c for c in audit.get("checks",[])
                       if c.get("status") in ("missing","mismatch")
                       or (c.get('status')=='unresolved' and str(c.get('id','')).startswith('source-section-'))]
        coverage=audit.get("source_coverage") or {}
        source_rows=coverage.get("items",[])
        pending=[row["id"] for row in source_rows if row.get("status")=="unreviewed" and row.get("id")]
        unreviewed=coverage.get("counts",{}).get("unreviewed",len(pending))
        inner_rings=[]
        for row in source_rows:
            hint=row.get("retry_hint") or {}
            if hint.get("code")=="missing_source_holes":
                handles=[str(h) for group in hint.get("missing_inner_handles",[]) for h in group]
                inner_rings.append(f"{row['id']} → {hint['target']}（{', '.join(handles[:12])}）")
        if unreviewed or inner_rings:
            ids="、".join(pending[:8])
            check_ids="、".join(str(c.get("id") or c.get("label")) for c in discrepancies[:8])
            return ((f"STEP 已回读，原图还有 {unreviewed} 项工程证据未经审阅。" if unreviewed else "STEP 已回读。")
                    +(f"本页包括 {ids}。" if ids else "")
                    +("已建轮廓在原图有尚未引用的内环："+"、".join(inner_rings[:6])+"。请查明其代表贯孔、其他加工或投影线。"
                      "能确认为贯孔时修订该件的 holes 后重新构建。" if inner_rings else "")
                    +(f"同时核对 STEP 检查 {check_ids}。" if check_ids else "")
                    +"请用 inspect_frame_details 的 coverage 分页核对，按图补建可定位的几何，在 build_frame 的 evidence_review 记录各项去向，再回读。"
                     "已说明缺少位置或尺寸的项可保留，报告具体缺少的证据。")
        if discrepancies or verification.get("feature_review"):
            items="、".join(str(c.get("id") or c.get("label")) for c in discrepancies[:12])
            has_source_section=any(str(c.get("id","")).startswith("source-section-") for c in discrepancies)
            wall_hint=("其中 source-section 项表明主梁/斜撑尚未按原图真实双壁构造变截面；"
                       "请查全每侧连续相连的真实外壁段（含端部延续段），用 submit_frame_plan 的 "
                       "side_walls:{first:[...],second:[...]} 修订并重建，同时核对 "
                       "inspect_frame_details(plan_sha256='current') 返回的 uncovered_closed_details，"
                       "将确属真实局部件的耳板、夹紧件或支架通过 profile_extrusions 或 cad_programs 补建。"
                       if has_source_section else "")
            identity_review=("先重新读取这些局部视图的图元、用料和跨视图对应，确认是否为已有零件的另一投影。"
                             "不能把视图直接拉伸为额外板件，也不能凭连通就认定装配正确。"
                             "撤销错误解释时仍须保留原图未决义务。"
                             if any(str(c.get("id","")).startswith("program-") for c in discrepancies) else "")
            return ("请核对上一轮 STEP 反查中的漏建、超差和未说明的附件取舍。"
                    +(f"当前需要复核的检查为 {items}。" if items else "")
                    +wall_hint+identity_review
                    +"原图依据支持修正时，修订方案、构建并回读。若是视图冲突或装配细节仍待确认，"
                    "保留当前实体，报告图元、实测偏差和具体缺少的依据。")
    elif (re.search(r"我[将会先]|接下来|先调用|马上|稍后",answer) and
          not re.search(r"[？?]|请.{0,4}(?:确认|提供|补充|上传)|无法|缺少",answer)):
        return "请实际执行上一轮承诺的读图、提交、建模与回读步骤。若源图有不可解歧义，请指出具体位置和缺少的证据。"
    return None


def remember_receipt(receipts, kind, value):
    if kind=="workflow":
        for tag in ("built","verified"):
            existing=receipts.get(tag)
            if existing and value.get("plan_sha256") and value["plan_sha256"]!=existing.get("plan_sha256"):
                receipts.pop(tag)
    if kind=="built":
        receipts.pop("workflow",None)
        receipts.pop("verified",None)
    receipts[kind]=value


def harness_turn(prompt, directory, binding, settings, key, post, stop, *, context):
    if stop.is_set():
        raise RuntimeError("本次请求已停止。")
    provider=load_provider(settings,key)
    received={}
    def observe(kind,value):
        nonlocal binding
        if kind=="bind":
            if binding and value!=binding:
                raise RuntimeError("助手进程未恢复指定会话，已停止本次请求。")
            binding=value
        elif kind in ("workflow","built","verified"):
            remember_receipt(received,kind,value)
        post(kind,value)

    repairs=0
    detail_requests=set()
    malformed_resume=0
    turn_started=time.monotonic()
    while True:
        try:
            answer=_harness_attempt(prompt,directory,binding,provider,observe,stop,context,malformed_resume)
            context = {k: v for k, v in context.items() if k != "images"}
            elapsed=time.monotonic()-turn_started
            ver_rec=received.get("verified",{})
            has_verified=bool(ver_rec.get("verified",{}).get("valid"))
            # Even if Turn 1 took > 5.5 min, still allow 1 targeted detail-completion pass when
            # projection_review still flags unbuilt closed contours (e.g., seat-clamp ear/collar)
            # or missing/mismatch details.
            pr_findings=(ver_rec.get("detail_audit",{}).get("projection_review") or {}).get("findings") or []
            has_unbuilt_closed=any(r.get("geometry")=="closed_source_contour" for r in pr_findings[:6])
            need_detail_pass=(len(detail_requests)==0 and has_unbuilt_closed and elapsed<780)
            within_budget=(not has_verified) or elapsed<330 or need_detail_pass
            if (len(detail_requests)<2 and within_budget and binding and context.get("detail_workflow")=="build_and_audit"
                    and agent_led_context(context) and not stop.is_set()):
                next_request=_detail_followup(answer,received)
                if next_request and next_request not in detail_requests:
                    detail_requests.add(next_request)
                    malformed_resume=0
                    prompt=next_request
                    post("progress","正在原会话复核建模和原图细节…")
                    continue
            return answer
        except MalformedToolReply:
            context = {k: v for k, v in context.items() if k != "images"}
            if stop.is_set():
                raise RuntimeError("本次请求已停止。") from None
            if repairs>=2 or not binding or not agent_led_context(context):
                raise
            repairs+=1
            malformed_resume=repairs
            post("progress",f"工具参数格式有误，正在原会话续接（{repairs}/2）…")
            prompt=("继续完成上一条用户请求。上一次工具参数不是有效 JSON，该调用未执行。"
                    "沿用本会话已取证的原图和已成功的工具结果，只补未完成的步骤。每次只发一个格式正确的工具调用。")
            if "verified" in received:
                prompt+="本轮已收到构建与回读结果，请直接总结成功回执。"
            elif "built" in received:
                prompt+="本轮已有成功构建回执；只需用当前方案核验现有 STEP 并报告。"
            else:
                prompt+=("若原请求需要建模，优先用 submit_frame_choices 简明提交你自己的方案；"
                         "若方案已受理，可从当前方案继续。仅查询图纸的请求则只答所问。")


def test_connection(settings, key, stop):
    """Make a real, drawing-free provider request via the same official Harness."""
    parent = Path(__file__).resolve().parent / "workbench_state" / "connection_checks"
    parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=extended_path(parent), prefix="test-") as temporary:
        folder = parent / Path(temporary).name
        context = {"model_id": None, "source": None, "output_dir": str(folder / "model")}
        harness_turn("这是联网检查，请仅回复 OK，无需调用工具。", folder, None, settings,
                     key, lambda *_: None, stop, context=context)
    return "在线连接成功，已收到助手回复。"
