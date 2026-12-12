"""Native three-pane workbench for the parametric bicycle frame library."""
import copy
import hashlib
import io
import json
import math
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk

from PIL import Image, ImageGrab, ImageTk
from frame_chat_media import image_payload, public_text, save_image
from build import recover_pending
from frame_assistant import connection_status, harness_turn, remember_receipt, test_connection
from frame_projection_view import OVERLAY_FILENAME, SHEET_TITLE, bound_projection, projection_caption
from frame_view import FrameView
from live_controller import LiveModels
from frame_parallel_tasks import DrawingTaskQueue


ROOT = Path(__file__).resolve().parent
PAPER, BACK, INK, DIM, BLUE = "#ffffff", "#f1f4f7", "#193044", "#5e7183", "#2563a7"
FONT = "Microsoft YaHei UI"
_LEGACY_NEW_DRAWING_PROMPTS = (
    "请独立读取当前这张新图。用图上实体和标注判断各管件、接头的连接关系，"
    "提交你自己的建模方案，说明判断依据与仍待确认的部分。"
    "核对辅助视图和加工标注后，生成 STEP 和可编辑 FreeCAD 模型。把导出的实体逐项反查原图，对有据的遗漏进行修订，报告实测及仍缺的细节。",
    "请独立读取当前这张新图。用图上实体和标注判断各管件、接头的连接关系，"
    "提交你自己的建模方案，说明判断依据与仍待确认的部分。"
    "随后调用建模工具生成 STEP 和可编辑 FreeCAD 模型，重新打开 STEP 核验，并报告实测结果。",
)
NEW_DRAWING_PROMPT = (
    "请独立读取当前这张新图。用图上实体和标注判断各管件、接头的连接关系，"
    "提交你自己的建模方案，说明判断依据与仍待确认的部分。"
    "核对辅助视图和加工标注后，生成 STEP 和可编辑 FreeCAD 模型。把导出的实体逐项反查原图，对有据的遗漏进行修订，报告实测及仍缺的细节。"
    "\n判图纪律（对任意图纸成立，无需再向用户确认）："
    "\n1 先分清各独立视图的平面与投影关系。视图数量不等于零件数量：新增实体前先说明它与已有构件的对应关系，"
    "若只是同一零件的另一视图就修订原构件，不要复制成一个额外零件。"
    "\n2 本图把圆管画成两条等距壁线，间距即外径。等距、无孔的壁线带先按圆管判断，"
    "不要默认按某个假定厚度拉伸成薄板；确需板材时须有剖面或端视图支持，并写明依据。"
    "\n3 独立局部视图在纸面上的平移与转角不是装配间隙。装配位置须由孔轴、投影连线、对应边或尺寸关联到宿主后再确定。"
    "\n4 一次失败的布尔或回读只说明该构造有误，不能当作图纸证据，也不能据此否定图中其余图元；重新读图元、线型和关联视图后再判断。"
    "\n5 第三维未标注时，自主取最少的可修订假设，逐条写进 assumptions 并保留待核，不要因此整件不建，也不要为单个未标厚度中断建模。"
    "不能把假设冒充图纸已证实的尺寸。"
    "\n6 主梁/斜撑若在原图有弯曲或变截面双壁，主动查全每侧连续相连的真实外壁段（可能由多段 LINE/ARC 拼接），"
    "用 submit_frame_plan 的 side_walls 构造变截面空心管；若遇端部延续校验报错，先核查提示的邻接可见边，不要轻易退回超差的等截面近似。"
    "\n7 提交主体后核对 inspect_frame_details(plan_sha256='current') 返回的 uncovered_closed_details 与 detail_obligations，"
    "对确属真实局部件的耳板、夹紧件、支架、孔槽等用 profile_extrusions 或 cad_programs 补建。"
    "\n8 每次构造后必须调用 verify_frame 重新打开 STEP 实测，再按需调用 audit_frame_details；"
    "若实测仍有可定位且工具可表达的错漏，在本次任务内自主修订并再次 build_frame + verify_frame，直到交付完整可核模型，不要只做草模就停下等用户提醒。"
    "报告实际新增或修订了什么、哪些项未通过、哪些是假设。确有不可解的多解时，说明具体缺哪一项图证。"
)
_PREVIOUS_NEW_DRAWING_PROMPT = _LEGACY_NEW_DRAWING_PROMPTS[1]
PARAMETER_NAMES = {
    "head_length":"头管长度","head_od":"头管外径","head_bore":"头管内径",
    "bb_width":"五通宽度","bb_od":"五通外径","bb_bore":"五通内径",
    "seat_od":"座管外径","seat_wall":"座管壁厚","rear_spacing":"后叉开档",
    "dropout_thickness":"后叉片厚度","tube_wall":"主管壁厚","top_width":"上管截面宽度",
    "top_height":"上管截面高度","down_width":"下管截面宽度","down_height":"下管截面高度",
    "seatstay_od":"后上叉外径","chainstay_height":"后下叉高度","chainstay_width":"后下叉宽度",
    "bridge_gauge":"桥片厚度","shock_eye_spacing":"减震器安装孔距","bracket_gauge":"支架厚度",
    "spring_wire":"弹簧线径","seat_slot_width":"座管开槽宽度","seat_slot_length":"座管开槽长度",
}
EVIDENCE_NAMES = {
    "unit":"单位","units":"单位","origin_dwg":"原图原点","datum":"坐标基准",
    "dimension_handles":"尺寸与图元编号","assumed_parameters":"推定参数",
    "tube_spec_handles":"管材规格图元","seat_axis":"座管轴线","head_size":"头管尺寸",
    "plate_insert":"后叉片图块","brake":"制动结构","chainstay_plan":"后下叉展开图",
}


def read(path, fallback):
    if path.is_file():
        return json.loads(path.read_text(encoding="utf-8-sig"))
    return fallback


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=path.parent, encoding="utf-8",
                                     delete=False, suffix=".tmp") as file:
        json.dump(value, file, ensure_ascii=False, indent=2)
    Path(file.name).replace(path)


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def drawing_workflow_for_chat(chat,standard=False):
    """Enable the full build_and_audit workflow for all new-drawing agent sessions."""
    if chat.get("drawing_mode")!="new_drawing" or chat.get("drawing_agent") not in ("deepseek","kimi"):
        return None
    return "build_and_audit"


def windows_boot_time():
    if sys.platform != "win32":
        return None
    import ctypes
    uptime=ctypes.windll.kernel32.GetTickCount64
    uptime.restype=ctypes.c_ulonglong
    return time.time()-uptime()/1000


def interrupted_plan(chat,folder,source_hash,boot_time):
    if (not boot_time or not source_hash or not chat or chat.get("drawing_agent") not in ("deepseek","kimi")
            or not chat.get("frame_harness_session") or not chat.get("messages")
            or chat["messages"][-1].get("role") not in ("tool","user")):
        return None
    if not isinstance(source_hash,str) or len(source_hash)!=64 or any(c not in "0123456789abcdef" for c in source_hash):
        return None
    try:
        if (folder.parent/"frame_activity.jsonl").stat().st_mtime>=boot_time:
            return None
        ledger=folder/"agent_plans"
        pointer=read(ledger/"current"/(source_hash+".json"),{})
        plan=pointer.get("plan_sha256")
        if (pointer.get("source_sha256")==source_hash and isinstance(plan,str) and len(plan)==64
                and all(c in "0123456789abcdef" for c in plan) and (ledger/(plan+".json")).is_file()):
            return plan
    except (OSError,ValueError,AttributeError):
        pass
    return None


def label(parent, text="", size=10, bold=False, color=INK, **kwargs):
    return tk.Label(parent, text=text, fg=color, bg=kwargs.pop("bg", PAPER), anchor="w",
                    font=(FONT, size, "bold" if bold else "normal"), **kwargs)


def button(parent, text, command, primary=False):
    return ttk.Button(parent, text=text, command=command,
                      style="Primary.TButton" if primary else "TButton", takefocus=True)


def scroll_text(parent):
    area = tk.Frame(parent, bg=PAPER)
    box = tk.Text(area, font=(FONT, 10), fg=INK, bg=PAPER, relief="flat", wrap="word",
                  padx=12, pady=10, height=5, width=16, spacing3=4)
    bar = ttk.Scrollbar(area, orient="vertical", command=box.yview)
    box.configure(yscrollcommand=bar.set)
    bar.pack(side="right", fill="y")
    box.pack(side="left", fill="both", expand=True)
    area.pack(fill="both", expand=True)
    box.configure(state="disabled")
    return box


class DrawingView(tk.Canvas):
    def __init__(self, parent):
        super().__init__(parent, bg="#f4f6f8", highlightthickness=0, width=150, height=140)
        self.source = None
        self.notice = "此图纸暂无平面预览，可打开源文件"
        self.zoom = 1.
        self.x = self.y = 0
        self.job = None
        self.bind("<Configure>", self.schedule)
        self.bind("<MouseWheel>", self.wheel)
        self.bind("<ButtonPress-1>", lambda e: setattr(self, "last", (e.x,e.y)))
        self.bind("<B1-Motion>", self.drag)
        self.bind("<Double-Button-1>", lambda _: self.fit())

    def set_image(self, path, notice="", *, expected_sha256=None):
        self.source = None
        self.notice = notice or "此图纸暂无平面预览，可打开源文件"
        if path and path.is_file():
            try:
                data=path
                if expected_sha256:
                    content=path.read_bytes()
                    if hashlib.sha256(content).hexdigest()!=expected_sha256:
                        raise ValueError("回投图已改变，请重新核验本会话的 STEP。")
                    data=io.BytesIO(content)
                with Image.open(data) as file:
                    self.source = file.copy() if file.mode=="L" else file.convert("RGB")
            except (OSError,ValueError) as exc:
                self.notice = f"二维预览文件读取失败：{exc}"
        self.fit()

    def fit(self):
        self.x = self.y = 0
        self.zoom = 1.
        self.schedule()

    def wheel(self, event):
        previous = self.zoom
        self.zoom = min(30., max(.6, self.zoom * (1.3 if event.delta > 0 else 1/1.3)))
        ratio = self.zoom / previous
        self.x = ratio*self.x + (1-ratio)*(event.x-self.winfo_width()/2)
        self.y = ratio*self.y + (1-ratio)*(event.y-self.winfo_height()/2)
        self.schedule()

    def drag(self, event):
        self.x += event.x-self.last[0]
        self.y += event.y-self.last[1]
        self.last = (event.x, event.y)
        self.schedule()

    def schedule(self, _event=None):
        if self.job:
            self.after_cancel(self.job)
        self.job = self.after(14, self.draw)

    def draw(self):
        self.job = None
        self.delete("all")
        w, h = self.winfo_width(), self.winfo_height()
        if not self.source or min(w,h) < 4:
            self.create_text(w/2,h/2,text=self.notice,width=max(100,w-32),fill=DIM,font=(FONT,10))
            return
        sw, sh = self.source.size
        scale = min(w/sw,h/sh)*self.zoom
        left = (w-sw*scale)/2+self.x
        top = (h-sh*scale)/2+self.y
        crop = (-left/scale,-top/scale,(w-left)/scale,(h-top)/scale)
        raster = self.source.transform((w,h), Image.Transform.EXTENT, crop,
                                      resample=Image.Resampling.BILINEAR, fillcolor="white")
        self.photo = ImageTk.PhotoImage(raster)
        self.create_image(0,0,image=self.photo,anchor="nw")


def _part_step_title(name):
    low = str(name).lower()
    if "head" in low or "头管" in name:
        return "拉伸头管"
    if "bottom bracket" in low or "五通" in name:
        return "拉伸五通套筒"
    if "seat tube" in low or "座管" in name:
        return "拉伸座管并加工开槽"
    if "dropout" in low or "叉片" in name or "尾片" in name:
        return "拉伸后叉片并切孔"
    if "bridge" in low or "桥" in name:
        return "构造后叉桥管/连接板"
    if "extrusion" in low or "耳板" in name:
        return "拉伸闭合轮廓并打孔"
    if "program" in low or "台阶" in name:
        return "执行通用几何构造"
    if "turn" in low:
        return "车削回转零件"
    if "eye link" in low or "coil" in low:
        return "构造双眼连杆与弹簧"
    if "chain" in low or "seat stay" in low or "seatstay" in low or "后下叉" in name or "后上叉" in name:
        return "扫掠后叉管并相贯裁切"
    return "放样管件并相贯裁切"


def _synthesize_build_steps(mesh_data):
    parts = (mesh_data or {}).get("parts") or []
    if not parts:
        return None
    meshes = {str(i): p for i, p in enumerate(parts)}
    steps = []
    for i, part in enumerate(parts):
        name = str(part.get("name", f"部件 {i + 1}"))
        steps.append({
            "index": i + 1,
            "stage": "part",
            "title": _part_step_title(name),
            "detail": name,
            "active_part": name,
            "mesh_ids": [str(k) for k in range(i + 1)],
        })
    return {"version": 1, "unit": (mesh_data or {}).get("unit", "mm"), "meshes": meshes, "steps": steps}


def _step_mesh_payload(steps_data, step_idx):
    steps = (steps_data or {}).get("steps") or []
    if not steps:
        return None, None
    idx = max(0, min(len(steps) - 1, int(step_idx)))
    step = steps[idx]
    meshes = steps_data.get("meshes") or {}
    parts = [meshes[mid] for mid in step.get("mesh_ids", []) if mid in meshes]
    return {"unit": steps_data.get("unit", "mm"), "parts": parts}, step


class Workbench:
    def __init__(self, window, root=ROOT):
        self.window, self.root = window, root
        self.boot_time=windows_boot_time()
        self.home = root/"workbench_state"
        self.store = read(self.home/"workspace.json", {})
        if "projects" not in self.store:
            previous=self.store
            self.store={"connection":previous.pop("connection",{}),
                        "projects":{"default":dict(previous,name="原图车型库")},"current":"default"}
        self.projects=self.store["projects"]
        self._relocate_workspace_paths()
        self.pid=self.store.get("current","default")
        if self.pid not in self.projects: self.pid="default"
        self.state=self.projects[self.pid]
        self.config=self.store.setdefault("connection",{})
        self.events = queue.Queue()
        self.models, self.assets, self.matches = {}, {}, {}
        self.source_state = {}
        self.preview_results = {}
        self.preview_tasks = set()
        self.preview_lock = threading.Lock()
        self.preview_key = None
        self.active = None
        self._task_manager = DrawingTaskQueue(self.store.get('parallel_models',2))
        self.task_window = None
        self.jobs = set()
        self.unknown = {}
        self.session_keys = {}
        self.image_drafts = {}
        self.input_drafts = {}
        self.composer_key = None
        self.edit = None
        self.closed = False
        self.closing = False
        self._steps_data = None
        self._step_index = 0
        self._step_playing = False
        self._step_after = None
        self._step_live = False
        self._step_slider_lock = False
        self._current_mesh_path = None
        self._current_mesh_data = None
        self._dim_cache = {}
        self.window.title("车架工程工作台  ·  二维图纸与参数化建模")
        self.window.geometry("1490x850")
        self.window.minsize(1020,620)
        self.window.protocol("WM_DELETE_WINDOW", self.close)
        self.style()
        self.layout()
        self.select_project(self.pid,save=False)
        self.window.after(60,self.pump)

    def current_task_key(self):
        chat=self.selected_chat() if hasattr(self,'convos') else None
        return (self.pid,self.active or '@assistant',chat['id']) if chat else None

    @property
    def request(self):
        manager=self.__dict__.get('_task_manager')
        task=manager.active.get(self.current_task_key()) if manager else None
        return task.request if task else None

    @request.setter
    def request(self,value):
        # Lightweight preview fixtures constructed without a task registry.
        if value is not None or '_task_manager' in self.__dict__:
            raise AttributeError('请通过任务队列提交或停止建模。')

    @property
    def projection_request(self):
        manager=self.__dict__.get('_task_manager')
        task=manager.active.get(self.current_task_key()) if manager else None
        return task.request if task and task.kind=='projection' else None

    @property
    def request_status(self):
        manager=self.__dict__.get('_task_manager')
        task=manager.active.get(self.current_task_key()) if manager else None
        return task.status if task else ''

    def enqueue_task(self,key,target,*,label='',kind='model',stop=None):
        manager=self.__dict__.get('_task_manager')
        if manager is None:
            manager=self._task_manager=DrawingTaskQueue()
        task=manager.submit(key,target,label=label,kind=kind,stop=stop)
        return task

    def launch_tasks(self):
        if self.__dict__.get('closing',False):return
        for task in self._task_manager.ready():
            def execute(job=task):
                try:
                    job.target()
                except BaseException:
                    # The regular worker reports redacted errors itself.
                    self.events.put(('task_crash',job.event_key,None))
                finally:
                    self.events.put(('task_finished',job.event_key,None))
            try:
                threading.Thread(target=execute,daemon=True).start()
            except Exception:
                self.events.put(('task_crash',task.event_key,None))
        self.refresh_task_view()

    def refresh_task_view(self):
        counts=self._task_manager.counts()
        self.tasks_btn.configure(text=f"任务 {counts['running']}/{self._task_manager.limit}"
                                 +(f" · 排队 {counts['queued']}" if counts['queued'] else ''))
        if self.task_window is None or not self.task_window.winfo_exists():
            return
        selected=self.task_tree.selection()
        for iid in self.task_tree.get_children():
            self.task_tree.delete(iid)
        states={'queued':'排队中','running':'运行中','stopping':'停止中','finished':'已完成',
                'cancelled':'已停止','failed':'失败'}
        for task in [*self._task_manager.active.values(),*self._task_manager.history]:
            self.task_tree.insert('','end',iid=task.generation,
                                  values=(task.label,states[task.state],public_text(task.status)))
        if selected and self.task_tree.exists(selected[0]):
            self.task_tree.selection_set(selected)
        self.task_summary.configure(text=f"正在运行 {counts['running']} 个任务，排队 {counts['queued']} 个。切换图纸不会停止任务。")

    def show_tasks(self):
        if self.task_window is not None and self.task_window.winfo_exists():
            self.task_window.lift();self.refresh_task_view();return
        win=self.task_window=tk.Toplevel(self.window)
        win.title('多图建模任务');win.geometry('790x360');win.configure(bg=PAPER)
        row=tk.Frame(win,bg=PAPER);row.pack(fill='x',padx=12,pady=10)
        label(row,'同时运行',10).pack(side='left')
        limit=ttk.Combobox(row,state='readonly',width=3,values=(1,2,3,4))
        limit.set(str(self._task_manager.limit));limit.pack(side='left',padx=6)
        label(row,'张图，超过的自动排队',9,color=DIM).pack(side='left')
        def set_limit(_):
            self._task_manager.limit=int(limit.get())
            self.store['parallel_models']=self._task_manager.limit
            self.persist();self.launch_tasks();self.on_chat()
        limit.bind('<<ComboboxSelected>>',set_limit)
        self.task_summary=label(win,'',9,color=DIM)
        self.task_summary.pack(fill='x',padx=12,pady=(0,6))
        self.task_tree=ttk.Treeview(win,columns=('drawing','state','status'),show='headings',selectmode='browse')
        for name,title,width in [('drawing','图纸 / 会话',230),('state','状态',75),('status','进度',430)]:
            self.task_tree.heading(name,text=title);self.task_tree.column(name,width=width)
        self.task_tree.pack(fill='both',expand=True,padx=12)
        def chosen():
            ids=self.task_tree.selection()
            return next((t for t in [*self._task_manager.active.values(),*self._task_manager.history]
                         if ids and t.generation==ids[0]),None)
        def visit():
            task=chosen()
            if task is None:return
            pid,mid,token=task.key
            if pid!=self.pid:self.select_project(pid)
            if self.pid!=pid:return
            if mid=='@assistant':self.active=None;self.refresh_model()
            if mid!='@assistant' and self.tree.exists(mid):
                self.tree.selection_set(mid);self.tree.see(mid);self.on_model()
            chats=self.state['chats'].get(mid,[])
            index=next((i for i,c in enumerate(chats) if c['id']==token),None)
            if index is not None:self.refresh_chats(index)
        def stop_chosen():
            task=chosen()
            if task:self.stop_task(task.key)
        row=tk.Frame(win,bg=PAPER);row.pack(fill='x',padx=12,pady=10)
        button(row,'查看图纸',visit).pack(side='left')
        button(row,'停止所选任务',stop_chosen).pack(side='right')
        self.refresh_task_view()

    def style(self):
        style = ttk.Style(self.window)
        style.theme_use("clam")
        style.configure(".",font=(FONT,9))
        style.configure("TButton",background=PAPER,foreground=INK, bordercolor="#ccd8e3",
                        lightcolor=PAPER,darkcolor=PAPER, padding=(8,5),focuscolor=BLUE)
        style.map("TButton", background=[("active","#eaf2fc")])
        style.configure("Primary.TButton",background=BLUE,foreground=PAPER,
                        darkcolor=BLUE,lightcolor=BLUE,bordercolor=BLUE)
        style.map("Primary.TButton", background=[("disabled","#b0c1d4"),("active","#174f86")],
                  foreground=[("disabled","#f4f7fb"),("active",PAPER)])
        style.configure("Treeview",background=PAPER,fieldbackground=PAPER,foreground=INK,
                        rowheight=28,borderwidth=0, font=(FONT,9))
        style.map("Treeview",background=[("selected","#dceafb")],foreground=[("selected","#1c558d")])
        style.configure("Treeview.Heading",background="#eff4f8",padding=(4,5))
        style.configure("TNotebook",background=PAPER,borderwidth=0)
        style.configure("TNotebook.Tab",padding=(9,7),background="#f1f5f8")
        style.map("TNotebook.Tab",background=[("selected",PAPER)],foreground=[("selected",BLUE)])

    def layout(self):
        self.window.configure(bg=BACK)
        header = tk.Frame(self.window,bg=PAPER,height=56)
        header.pack(fill="x")
        tk.Label(header,text="F",bg=BLUE,fg=PAPER,font=("Segoe UI",16,"bold"),
                 width=2).pack(side="left",padx=(16,10),pady=10)
        label(header,"车架工程工作台",15,True).pack(side="left")
        label(header,"二维图纸  /  参数化模型",10,color=DIM).pack(side="left",padx=16)
        tk.Frame(self.window,bg=BLUE,height=2).pack(fill="x")
        self.panes = tk.PanedWindow(self.window,orient="horizontal",sashwidth=6,bg=BACK,
                                    relief="flat",bd=0,opaqueresize=True)
        self.panes.pack(fill="both",expand=True,padx=8,pady=(8,0))
        left,center,right = [tk.Frame(self.panes,bg=PAPER) for _ in range(3)]
        for pane, width, minimum in ((left,220,160),(center,380,260),(right,830,445)):
            self.panes.add(pane,width=width,minsize=minimum,stretch="always")
        self.left_panel(left)
        self.window.update_idletasks()
        nav_width = max(220, self.project_actions.winfo_reqwidth() + 24)
        self.panes.paneconfigure(left, width=nav_width, minsize=nav_width, stretch="never")
        self.center_panel(center)
        self.right_panel(right)
        self.status = tk.StringVar(value="就绪")
        tk.Label(self.window,textvariable=self.status,font=(FONT,8),fg=DIM,bg=BACK,anchor="w",
                 padx=12,pady=4).pack(fill="x")

    def left_panel(self, panel):
        row = tk.Frame(panel,bg=PAPER); row.pack(fill="x",padx=12,pady=(12,6))
        label(row,"项目导航",13,True).pack(side="left")
        self.project_picker=ttk.Combobox(panel,state="readonly",width=15)
        self.project_picker.pack(fill="x",padx=12,pady=(2,3))
        self.project_picker.bind("<<ComboboxSelected>>",lambda _:
                                self.select_project(list(self.projects)[self.project_picker.current()]))
        row = tk.Frame(panel,bg=PAPER);row.pack(fill="x",padx=12,pady=(1,5))
        button(row,"新建项目",lambda:self.prompt_project(False)).pack(side="left")
        button(row,"另存副本",lambda:self.prompt_project(True)).pack(side="left",padx=4)
        self.project_actions = row
        row = tk.Frame(panel,bg=PAPER); row.pack(fill="x",padx=12,pady=(5,1))
        button(row,"按新图导入",self.import_files,True).pack(side="left")
        button(row,"添加车型",self.pick_models).pack(side="left",padx=4)
        row=tk.Frame(panel,bg=PAPER); row.pack(fill="x",padx=12,pady=(3,1))
        button(row,"按已有车型匹配导入",lambda:self.import_files(as_new=False)).pack(side="left")
        label(panel,"车型与图纸",9,color=DIM).pack(fill="x",padx=12,pady=(6,1))
        area = tk.Frame(panel,bg=PAPER); area.pack(fill="both",expand=True,padx=6,pady=3)
        self.tree = ttk.Treeview(area,show="tree",selectmode="extended",height=8)
        bar=ttk.Scrollbar(area,orient="vertical",command=self.tree.yview)
        self.tree.column("#0",width=170,minwidth=90,stretch=True)
        self.tree.configure(yscrollcommand=bar.set)
        bar.pack(side="right",fill="y"); self.tree.pack(fill="both",expand=True)
        self._tree_drag_anchor=None
        self.tree.bind("<<TreeviewSelect>>",self.on_model)
        self.tree.bind("<ButtonPress-1>",self._tree_drag_start,add="+")
        self.tree.bind("<B1-Motion>",self._tree_drag_motion,add="+")
        self.tree.bind("<ButtonRelease-1>",lambda _:setattr(self,"_tree_drag_anchor",None),add="+")
        self.tree.bind("<Button-3>",self.on_tree_right_click)
        self.tree.bind("<Delete>",lambda _:self.delete_selected_drawings())
        sep = ttk.Separator(panel); sep.pack(fill="x",padx=10,pady=6)
        row = tk.Frame(panel,bg=PAPER); row.pack(fill="x",padx=12,pady=(2,4))
        label(row,"项目会话",11,True).pack(side="left")
        button(row,"新会话",self.new_chat).pack(side="right")
        self.convos = tk.Listbox(panel,height=4,font=(FONT,9),bd=0,highlightthickness=0,
                                 activestyle="none",exportselection=False, selectbackground="#e3effb",
                                 selectforeground=BLUE,fg=INK)
        self.convos.pack(fill="x",padx=10,pady=(1,8))
        self.convos.bind("<<ListboxSelect>>",self.on_chat)
        self.convos.bind("<Button-3>",self.on_chat_right_click)

    def center_panel(self, panel):
        row = tk.Frame(panel,bg=PAPER); row.pack(fill="x",padx=12,pady=(12,8))
        label(row,"项目助手",13,True).pack(side="left")
        button(row,"连接设置",self.settings).pack(side="right")
        connection_bar = tk.Frame(panel,bg="#edf4fb")
        connection_bar.pack(fill="x",padx=8)
        self.route = ttk.Combobox(connection_bar, state="readonly", width=7, values=("线路 A", "线路 B"))
        self.route.pack(side="left",padx=(2,3),pady=2)
        self.route.current(int(self.engine == "kimi"))
        self.route.bind("<<ComboboxSelected>>", self.switch_route)
        self.conn = label(connection_bar,"",9,color=BLUE,bg="#edf4fb",pady=4)
        self.tasks_btn=button(connection_bar,'任务 0/2',self.show_tasks)
        self.tasks_btn.pack(side='right',padx=3)
        self.conn.pack(side="left",fill="x",expand=True)
        self.chat_text = scroll_text(panel)
        self.chat_text.tag_configure("who",foreground=BLUE,font=(FONT,9,"bold"),spacing1=8)
        self.chat_text.tag_configure("fail",foreground="#9e4a32")
        self.chat_text.tag_configure("note",foreground=DIM)
        self.chat_info = label(panel,"",9,color=DIM,wraplength=275)
        self.chat_info.pack(fill="x",padx=12,pady=4)
        self.result_bar=tk.Frame(panel,bg=PAPER)
        self.result_bar.pack(fill="x",padx=10)
        self.preview_result_btn=button(self.result_bar,"查看建模结果",self.preview_result)
        self.parametric_result_btn=button(self.result_bar,"编辑参数",lambda: self.tabs.select(self.live.page))
        self.result_dir_btn=button(self.result_bar,"打开结果目录",self.open_result_directory)
        composer = tk.Frame(panel,bg="#a4bed9",padx=1,pady=1)
        composer.pack(fill="x",padx=10,pady=(0,7))
        self.input = tk.Text(composer,height=4,font=(FONT,10),fg=INK,bg=PAPER, relief="flat",
                             wrap="word",padx=8,pady=7)
        self.input.pack(fill="x")
        self.input.bind("<Control-Return>",self.keyboard_send)
        self.input.bind("<<Paste>>",self.paste_image)
        self.attachment_list = tk.Frame(panel,bg=PAPER)
        self.attachment_list.pack(fill="x",padx=10)
        row=tk.Frame(panel,bg=PAPER); row.pack(fill="x",padx=10,pady=(0,12))
        button(row,"添加图片",self.pick_images).pack(side="left")
        self.send_btn=button(row,"发送",self.send,True); self.send_btn.pack(side="right")
        self.stop_btn=button(row,"停止",self.stop); self.stop_btn.pack(side="right",padx=6)
        self.stop_btn.state(["disabled"])
        self.connection_status()

    def right_panel(self, panel):
        self.heading = label(panel,"车型工作区",14,True)
        self.heading.pack(fill="x",padx=16,pady=(13,1))
        self.subhead = label(panel,"",9,color=DIM)
        self.subhead.pack(fill="x",padx=16,pady=(0,9))
        bar=tk.Frame(panel,bg=PAPER); bar.pack(fill="x",padx=12,pady=(0,8))
        self.deepseek_build_btn=button(bar,"在线读图建模",self.deepseek_new_model,True)
        self.build_btn=button(bar,"按参数重建",self.build,True); self.build_btn.pack(side="left")
        self.export_btn=button(bar,"导出 STEP",self.export); self.export_btn.pack(side="left",padx=5)
        self.open_btn=button(bar,"打开源图",self.open_source); self.open_btn.pack(side="left")
        self.tabs=ttk.Notebook(panel); self.tabs.pack(fill="both",expand=True,padx=10,pady=(0,10))
        view,draw,params,notes,logs=[tk.Frame(self.tabs,bg=PAPER) for _ in range(5)]
        for tab,title in zip((view,draw,params,notes,logs),("三维模型","二维图纸","建模参数","图纸依据","执行记录")):
            self.tabs.add(tab,text=title)
        self.live = LiveModels(self, self.tabs)
        self.tabs.insert(1,self.live.page,text="参数化模型")
        self.tabs.bind("<<NotebookTabChanged>>", self.sync_live_tab)
        self.drawing_page=draw
        self.tabs.bind("<<NotebookTabChanged>>", self.on_drawing_tab, add="+")
        controls=tk.Frame(view,bg=PAPER); controls.pack(fill="x",pady=(6,5))
        for name in ("轴测","侧视","俯视","正视"):
            button(controls,name,lambda n=name:self.viewer.set_view(n)).pack(side="left",padx=(0,3))
        self.dim_toggle_var=tk.BooleanVar(value=False)
        self.dim_toggle=ttk.Checkbutton(controls,text="显示尺寸标注",variable=self.dim_toggle_var,
                                        command=self.toggle_dimensions)
        self.dim_toggle.pack(side="left",padx=(10,0))
        self.part=ttk.Combobox(controls,state="readonly",width=13)
        self.part.pack(side="right")
        self.part.bind("<<ComboboxSelected>>",self.part_change)
        self.viewer=FrameView(view); self.viewer.pack(fill="both",expand=True)
        self.build_bar=tk.Frame(view,bg="#f4f8fb",highlightthickness=1,highlightbackground="#d6e2ec")
        self.build_bar.pack(fill="x",pady=(4,0))
        row1=tk.Frame(self.build_bar,bg="#f4f8fb"); row1.pack(fill="x",padx=6,pady=(4,2))
        self.step_play_btn=button(row1,"▶ 播放过程",self.toggle_step_play,True)
        self.step_play_btn.pack(side="left",padx=(0,4))
        self.step_prev_btn=button(row1,"⏮",self.step_prev)
        self.step_prev_btn.pack(side="left",padx=(0,2))
        self.step_next_btn=button(row1,"⏭",self.step_next)
        self.step_next_btn.pack(side="left",padx=(0,6))
        self.step_speed=ttk.Combobox(row1,state="readonly",width=5,values=("0.5x","1x","2x"))
        self.step_speed.current(1)
        self.step_speed.pack(side="left",padx=(0,8))
        self.step_scale=ttk.Scale(row1,from_=1,to=1,orient="horizontal",command=self.on_step_scale)
        self.step_scale.pack(side="left",fill="x",expand=True,padx=(0,8))
        self.step_count_lbl=label(row1,"步骤 0/0",9,bold=True,color=INK,bg="#f4f8fb")
        self.step_count_lbl.pack(side="right")
        self.step_caption=label(self.build_bar,"暂无建模过程记录",9,color=BLUE,bg="#f4f8fb")
        self.step_caption.pack(fill="x",padx=8,pady=(0,4))
        self.view_info=label(view,"左键旋转  ·  滚轮缩放  ·  右键平移",8,color=DIM,padx=4,pady=4)
        self.view_info.pack(fill="x")
        tools=tk.Frame(draw,bg=PAPER);tools.pack(fill="x",pady=5)
        self.sheet=ttk.Combobox(tools,state="readonly",width=27)
        self.sheet.pack(side="left")
        self.sheet.bind("<<ComboboxSelected>>",lambda e:self.show_sheet())
        button(tools,"适配窗口",lambda:self.drawing.fit()).pack(side="right")
        self.dxf_btn=button(tools,"打开解码 DXF",self.open_dxf)
        self.dxf_btn.pack(side="left",padx=5)
        self.drawing=DrawingView(draw); self.drawing.pack(fill="both",expand=True)
        label(draw,"滚轮放大图纸  ·  拖动平移  ·  双击适配",8,color=DIM,pady=4).pack(fill="x")
        self.param_hint=label(params,"",9,color=DIM,pady=6)
        self.param_hint.pack(fill="x")
        area=tk.Frame(params,bg=PAPER); area.pack(fill="both",expand=True)
        self.params=ttk.Treeview(area,columns=("name","value","unit","source"),show="headings",
                                 selectmode="browse")
        for key,title,width in (("name","参数",185),("value","数值",75),("unit","单位",55),("source","依据",215)):
            self.params.heading(key,text=title); self.params.column(key,width=width,minwidth=40,
                stretch=key in ("name","source"),anchor="w")
        bar=ttk.Scrollbar(area,command=self.params.yview,orient="vertical")
        self.params.configure(yscrollcommand=bar.set);bar.pack(side="right",fill="y")
        self.params.pack(fill="both",expand=True)
        self.params.bind("<Double-Button-1>",self.edit_param)
        self.params.bind("<Return>",self.edit_param)
        self.reset_btn=button(params,"恢复图纸初始值",self.reset_values)
        self.reset_btn.pack(anchor="w",pady=6)
        self.projection_btn=button(notes,"查看原图与 STEP 回投",self.open_projection)
        self.projection_sheet=None
        self.notes_box=scroll_text(notes)
        self.log_box=scroll_text(logs)

    def sync_live_tab(self, _event=None):
        on_live = self.tabs.select() == str(self.live.page)
        spec = self.models.get(self.active)
        key = (self.pid,self.active) if spec else None
        fresh=self.active in self.unknown
        chat=self.selected_chat() if fresh else None
        result=self.current_result() if chat and chat.get("has_model") else None
        if on_live and result:
            self.live.select_drawing(self.pid,self.active,chat["id"],result,
                                     Path(self.unknown[self.active]["path"]).name)
        elif on_live and spec:
            self.live.select(key,spec,self.output(self.active),spec["parameters"])
        elif not fresh or not result or not self.live.active or self.live.active[:3]!=(self.pid,self.active,chat["id"]):
            if not (spec and self.live.active==key):
                self.live.select(None,None,None,{})
        available = bool(spec and key not in self.jobs and not on_live)
        if fresh:
            self.deepseek_build_btn.pack(side="left",before=self.build_btn,padx=(0,4))
        else:
            self.deepseek_build_btn.pack_forget()
        self.deepseek_build_btn.state(["!disabled" if fresh and self.request is None else "disabled"])
        self.build_btn.configure(text="本机从新图建模" if fresh else "按参数重建",
                                 style="TButton" if fresh else "Primary.TButton",
                                 command=self.local_new_model if fresh else self.build)
        self.build_btn.state(["!disabled" if (fresh and self.request is None) or available else "disabled"])
        exportable=result if fresh else (available and (self.output(self.active)/"frame.step").is_file())
        self.export_btn.configure(text="导出参数模型" if fresh and on_live else "导出 STEP")
        self.export_btn.state(["!disabled" if exportable else "disabled"])

    def source_paths(self, spec):
        raw = spec.get("source", "")
        raw = raw if isinstance(raw,list) else [raw]
        result = []
        for value in raw:
            if isinstance(value,dict):
                value = value.get("file") or value.get("path") or value.get("name") or ""
            if not isinstance(value,str) or not value:
                continue
            path=Path(value)
            for candidate in (self.root/path,self.root/"example"/path.name):
                if candidate.is_file():
                    result.append(candidate)
                    break
        return result

    def project_home(self,pid=None):
        pid=pid or self.pid
        return self.home if pid=="default" else self.home/"projects"/pid

    def select_project(self,pid,save=True):
        if save and not self.finish_edit(True): return
        if self.composer_key is not None:
            self.input_drafts[self.composer_key]=self.input.get('1.0','end-1c')
            self.composer_key=None
        self.pid=pid;self.state=self.projects[pid]
        self.state.setdefault("imported",{});self.state.setdefault("chats",{})
        self.restore_verified_chats()
        self.drafts=self.state.setdefault("drafts",{})
        self.logs=self.state.setdefault("logs",{})
        self.store["current"]=pid
        self.project_picker["values"]=[p["name"] for p in self.projects.values()]
        self.project_picker.current(list(self.projects).index(pid))
        self.active=None;self.mesh_stamp=None
        self.input.delete("1.0","end")
        self.load_catalog()
        self.refresh_chats()
        if save:self.persist()

    def prompt_project(self,clone):
        value=simpledialog.askstring("另存项目副本" if clone else "新建项目","项目名称",
            initialvalue=(self.state["name"]+" 副本" if clone else ""),parent=self.window)
        if value is None: return
        try:
            self.create_project(value,clone)
        except (OSError,ValueError) as exc:
            messagebox.showerror("项目管理",str(exc),parent=self.window)

    def create_project(self,name,clone=False):
        name=name.strip()
        if not name or any(p["name"].casefold()==name.casefold() for p in self.projects.values()):
            raise ValueError("请输入尚未使用的项目名称。")
        if clone and (any(pid==self.pid for pid,_ in self.jobs) or any(key[0]==self.pid for key in self.live.jobs) or
                      any(t.key[0]==self.pid for t in self._task_manager.active.values())):
            raise ValueError("当前项目正在重建，完成后可保存包含最新模型的副本。")
        if not self.finish_edit(True): return
        pid=uuid.uuid4().hex
        data={"name":name,"models":[],"chats":{},"imported":{},"drafts":{},"logs":{}}
        if clone:
            self.live.flush()
            data=copy.deepcopy(self.state)
            data.update(name=name,models=self.visible_models())
            folder=self.project_home(pid)
            folder.parent.mkdir(parents=True,exist_ok=True)
            with tempfile.TemporaryDirectory(dir=folder.parent) as temp:
                staged=Path(temp)/"project";staged.mkdir()
                for mid,chats in data["chats"].items():
                    for chat in chats:
                        old_id=chat["id"]
                        chat["id"]=uuid.uuid4().hex
                        chat.pop("harness_session",None)
                        chat.pop("frame_harness_session",None)
                        if chat.get("has_model"):
                            target=staged/"frame_chats"/chat["id"]/"model"
                            chat["has_model"]=self.copy_assets(
                                self.chat_output(self.pid,old_id),target)
                            variants=self.chat_output(self.pid,old_id).parent/"parametric"
                            if chat["has_model"] and variants.is_dir():
                                shutil.copytree(variants,target.parent/"parametric",ignore=shutil.ignore_patterns(".working-*"))
                for mid in data["models"]:
                    self.copy_assets(self.output(mid),staged/"outputs"/mid)
                    original=self.live.directory((self.pid,mid))
                    target=staged/"parametric_models"/mid
                    if original.is_dir():
                        target.mkdir(parents=True)
                        for name in ("draft.json","current.json"):
                            if (original/name).is_file(): shutil.copy2(original/name,target/name)
                        revision=self.live.revision((self.pid,mid))
                        if revision: shutil.copytree(revision,target/revision.name)
                for key,obj in data["imported"].items():
                    for field in ("path","dxf"):
                        if not obj.get(field):continue
                        source=Path(obj[field])
                        if not source.is_file():continue
                        relative=Path("drawings")/key/field/source.name
                        dest=staged/relative;dest.parent.mkdir(parents=True,exist_ok=True)
                        shutil.copyfile(source,dest)
                        obj[field]=str(folder/relative)
                staged.replace(folder)
        self.projects[pid]=data
        self.select_project(pid)
        self.status.set("已创建项目 "+name)
        return pid

    @staticmethod
    def copy_assets(source,target):
        names=("frame.step","mesh.json","parameters.json","validation.json")
        if not all((source/f).is_file() for f in names):
            return False
        target.parent.mkdir(parents=True,exist_ok=True)
        with tempfile.TemporaryDirectory(dir=target.parent) as temp:
            stage=Path(temp)/"model";stage.mkdir()
            for f in names: shutil.copy2(source/f,stage/f)
            for optional in ("parametric.FCStd","detail_audit.json"):
                if (source/optional).is_file():
                    shutil.copy2(source/optional,stage/optional)
            if target.exists(): return False
            stage.replace(target)
        return True

    def visible_models(self):
        if self.pid=="default": return list(self.models)
        return [mid for mid in self.state.get("models",[]) if mid in self.models]

    def pick_models(self):
        if self.pid=="default":
            self.prompt_project(False)
            if self.pid=="default": return
        choices=[k for k in self.models if k not in self.visible_models()]
        if not choices:
            self.status.set("当前项目已包含全部预设车型。");return
        dlg=tk.Toplevel(self.window);dlg.title("添加车型");dlg.transient(self.window)
        box=tk.Listbox(dlg,selectmode="extended",font=(FONT,10),width=52,height=12)
        for mid in choices: box.insert("end",self.models[mid].get("name",mid))
        box.pack(fill="both",expand=True,padx=10,pady=10);box.selection_set(0)
        def add():
            mids=[choices[i] for i in box.curselection()]
            if not mids:return
            dlg.destroy();self.add_models(mids)
        button(dlg,"添加选中车型",add,True).pack(anchor="e",padx=10,pady=(0,10))
        dlg.grab_set()

    def add_models(self,mids):
        self.include_models(self.pid,mids)
        self.load_catalog(mids[0]);self.persist()
        for mid in mids:self.ensure_outputs(mid,self.pid)

    def include_models(self,pid,mids):
        if pid=="default":return
        members=self.projects[pid].setdefault("models",[])
        for mid in mids:
            if mid not in members: members.append(mid)

    def ensure_outputs(self,mid,pid):
        output=self.output(mid,pid)
        values=self.params_for(mid,pid)
        if all((output/f).is_file() for f in ("frame.step","mesh.json","parameters.json","validation.json")) and read(output/"parameters.json",{})==values:
            return
        original=self.output(mid,"default")
        if pid!="default" and ("default",mid) not in self.jobs and read(original/"parameters.json",{})==values:
            if self.copy_assets(original,output):
                if self.pid==pid and self.active==mid:self.refresh_model()
                return
        self.begin_build(mid,pid)

    def load_catalog(self, select=None):
        for row in self.tree.get_children():
            self.tree.delete(row)
        self.models.clear(); self.assets.clear(); self.matches.clear(); self.unknown.clear()
        self.source_state.clear()
        fingerprints=read(self.root/"drawing_fingerprints.json",{})
        for path in sorted((self.root/"models").glob("*/model.json")):
            spec=read(path,{})
            mid=path.parent.name
            self.models[mid]=spec
            paths=self.source_paths(spec)
            frozen=set()
            known=spec.get("source_sha256") or spec.get("sha256")
            if isinstance(known,str):
                frozen.add(known.lower())
            for family,formats in fingerprints.items():
                if mid==family or any(p.stem.startswith(family) for p in paths):
                    for hashes in formats.values():
                        frozen.update(hashes)
            for h in frozen:
                self.matches.setdefault(h,set()).add(mid)
            changed=[]
            for p in paths:
                fingerprint=digest(p)
                if frozen and fingerprint not in frozen:
                    changed.append(p.name)
            chosen=[(h,Path(obj["path"])) for h,obj in self.state["imported"].items()
                    if obj.get("mode")!="new_drawing" and (h in frozen or mid in obj.get("models",[])) and Path(obj["path"]).is_file()]
            confirmed=[p for h,p in chosen if digest(p)==h]
            self.assets[mid]=list(dict.fromkeys(confirmed+paths))
            if changed:
                self.source_state[mid]="源文件内容已变化；当前模型与原图预览对应已校准版本。"
            if self.pid=="default" or mid in self.state.get("models",[]):
                self.tree.insert("", "end",iid=mid,text=str(spec.get("name") or mid))
        for key,obj in self.state["imported"].items():
            if obj.get("mode")!="new_drawing" and (key in self.matches or obj.get("models")):
                continue
            self.unknown["drawing_"+key]=obj
        if self.unknown:
            self.tree.insert("","end",iid="@unbound",text="独立新图",open=True)
            for uid,obj in self.unknown.items():
                self.tree.insert("@unbound","end",iid=uid,text=Path(obj["path"]).name)
        visible=self.visible_models()
        first_ready=next((m for m in visible if (self.output(m)/"mesh.json").is_file()),None)
        target=select or self.state.get("active") or first_ready or next(iter(visible),None)
        if not target or not self.tree.exists(target):
            target=next(iter(visible),next(iter(self.unknown),None))
        if target:
            self.tree.selection_set(target); self.tree.see(target)
            self.on_model()
        else:
            self.active=None
            self.refresh_model()

    def _relocate_workspace_paths(self):
        """Remap stored workbench_state paths automatically if the project folder was moved/renamed."""
        marker = "workbench_state"
        changed = False
        conn = self.store.get("connection")
        if isinstance(conn, dict):
            ref = conn.get("reference_dir")
            if isinstance(ref, str) and ref and not Path(ref).is_dir() and (self.root / "harness").is_dir():
                conn["reference_dir"] = str(self.root)
                changed = True
        for proj in self.projects.values():
            if not isinstance(proj, dict):
                continue
            for obj in (proj.get("imported") or {}).values():
                if not isinstance(obj, dict):
                    continue
                for key in ("path", "dxf"):
                    val = obj.get(key)
                    if not isinstance(val, str) or not val or Path(val).is_file():
                        continue
                    norm = val.replace("/", "\\")
                    idx = norm.lower().find("\\" + marker + "\\")
                    if idx >= 0:
                        candidate = self.home / norm[idx + len(marker) + 2:]
                        if candidate.is_file():
                            obj[key] = str(candidate)
                            changed = True
        if changed:
            try:
                write(self.home / "workspace.json", self.store)
            except OSError:
                pass

    def _safe_rmtree_in_home(self, path):
        try:
            resolved = Path(path).resolve()
            home_resolved = self.home.resolve()
            if home_resolved in resolved.parents and resolved.exists():
                shutil.rmtree(resolved, ignore_errors=True)
        except OSError:
            pass

    def _visible_tree_iids(self):
        out = []
        def walk(parent=""):
            for iid in self.tree.get_children(parent):
                out.append(iid)
                if self.tree.item(iid, "open"):
                    walk(iid)
        walk()
        return out

    def _tree_drag_start(self, event):
        iid = self.tree.identify_row(event.y)
        self._tree_drag_anchor = iid if iid and iid != "@unbound" else None

    def _tree_drag_motion(self, event):
        if not self._tree_drag_anchor:
            return
        cur = self.tree.identify_row(event.y)
        if not cur or cur == "@unbound":
            return
        order = self._visible_tree_iids()
        if self._tree_drag_anchor not in order or cur not in order:
            return
        i0, i1 = order.index(self._tree_drag_anchor), order.index(cur)
        lo, hi = (i0, i1) if i0 <= i1 else (i1, i0)
        span = [iid for iid in order[lo:hi + 1] if iid != "@unbound"]
        if span:
            self.tree.selection_set(span)

    def _confirm_delete(self, title, message):
        if self.store.get("skip_delete_confirm"):
            return True
        dlg = tk.Toplevel(self.window)
        dlg.title(title)
        dlg.configure(bg=PAPER)
        dlg.resizable(False, False)
        dlg.transient(self.window)
        result = {"ok": False}
        skip_var = tk.BooleanVar(value=False)
        tk.Label(dlg, text=message, bg=PAPER, fg=INK, font=(FONT, 10), justify="left",
                 wraplength=380, padx=18, pady=14).pack(fill="x")
        ttk.Checkbutton(dlg, text="已知风险，以后无须再提醒", variable=skip_var).pack(anchor="w", padx=18, pady=(0, 10))
        row = tk.Frame(dlg, bg=PAPER)
        row.pack(fill="x", padx=16, pady=(0, 14))
        def on_ok():
            result["ok"] = True
            if skip_var.get():
                self.store["skip_delete_confirm"] = True
                self.persist()
            dlg.destroy()
        def on_cancel():
            dlg.destroy()
        button(row, "确定删除", on_ok, True).pack(side="right")
        button(row, "取消", on_cancel).pack(side="right", padx=(0, 8))
        dlg.protocol("WM_DELETE_WINDOW", on_cancel)
        dlg.bind("<Escape>", lambda _: on_cancel())
        dlg.update_idletasks()
        x = self.window.winfo_rootx() + (self.window.winfo_width() - dlg.winfo_width()) // 2
        y = self.window.winfo_rooty() + (self.window.winfo_height() - dlg.winfo_height()) // 2
        dlg.geometry(f"+{max(0, x)}+{max(0, y)}")
        dlg.grab_set()
        self.window.wait_window(dlg)
        return result["ok"]

    def on_tree_right_click(self, event):
        iid = self.tree.identify_row(event.y)
        if not iid or iid == "@unbound":
            return
        selected = list(self.tree.selection())
        if iid not in selected:
            self.tree.selection_set(iid)
            self.tree.focus(iid)
            selected = [iid]
        import_targets = [x for x in selected if x in self.unknown]
        model_targets = [x for x in selected if x in self.models and self.pid != "default"]
        menu = tk.Menu(self.window, tearoff=0, font=(FONT, 9))
        if import_targets:
            lbl = f"删除选中的 {len(import_targets)} 个导入图纸" if len(import_targets) > 1 else "删除导入的图纸"
            menu.add_command(label=lbl, command=lambda ts=import_targets: self.delete_imported_drawings(ts))
        if model_targets:
            lbl = f"从当前项目移除选中的 {len(model_targets)} 个车型" if len(model_targets) > 1 else "从当前项目移除车型"
            menu.add_command(label=lbl, command=lambda ts=model_targets: self.remove_project_models(ts))
        if not import_targets and not model_targets:
            return
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def delete_selected_drawings(self):
        targets = [x for x in self.tree.selection() if x in self.unknown]
        if targets:
            self.delete_imported_drawings(targets)

    def delete_imported_drawings(self, uids):
        targets = [uid for uid in uids if uid in self.unknown]
        if not targets:
            return
        running = []
        for task in getattr(self._task_manager, "active", {}).values():
            if task.key[0] == self.pid and task.key[1] in targets:
                running.append(task.key[1])
        if running:
            messagebox.showwarning("删除图纸", "所选图纸中有正在运行的建模任务，请先点击停止后再删除。", parent=self.window)
            return
        names = [Path(self.unknown[uid].get("path", uid)).name for uid in targets]
        if len(names) == 1:
            msg = f"确定删除导入的图纸「{names[0]}」及其所有会话和已生成模型吗？\n此操作不可恢复。"
        else:
            preview = "、".join(names[:4]) + (f" 等共 {len(names)} 项" if len(names) > 4 else f"（共 {len(names)} 项）")
            msg = f"确定批量删除以下导入图纸及其所有会话和已生成模型吗？\n{preview}\n此操作不可恢复。"
        if not self._confirm_delete("确认删除", msg):
            return
        for uid in targets:
            raw_key = uid.removeprefix("drawing_")
            chats = self.state.get("chats", {}).pop(uid, [])
            for chat in chats:
                cid = chat.get("id")
                if cid:
                    self._safe_rmtree_in_home(self.chat_output(self.pid, cid).parent)
            self.state.get("imported", {}).pop(raw_key, None)
            self.state.get("last_chat", {}).pop(uid, None)
            self.state.get("logs", {}).pop(uid, None)
            self._safe_rmtree_in_home(self.home / "drawings" / raw_key)
            if self.active == uid:
                self.active = None
                self.mesh_stamp = None
        self._dim_cache.clear()
        self.persist()
        self.load_catalog()
        self.status.set(f"已删除 {len(targets)} 个导入图纸")

    def remove_project_models(self, mids):
        if self.pid == "default":
            return
        models = self.state.get("models", [])
        targets = [m for m in mids if m in models]
        if not targets:
            return
        msg = (f"确定从当前项目移除车型「{self.models[targets[0]].get('name', targets[0])}」吗？"
               if len(targets) == 1 else f"确定从当前项目批量移除选中的 {len(targets)} 个车型吗？")
        if not self._confirm_delete("移除车型", msg):
            return
        for mid in targets:
            models.remove(mid)
            if self.active == mid:
                self.active = None
                self.mesh_stamp = None
        self.persist()
        self.load_catalog()

    def on_chat_right_click(self, event):
        idx = self.convos.nearest(event.y)
        chats = self.chats()
        if idx < 0 or idx >= len(chats):
            return
        self.convos.selection_clear(0, "end")
        self.convos.selection_set(idx)
        self.on_chat()
        menu = tk.Menu(self.window, tearoff=0, font=(FONT, 9))
        menu.add_command(label="删除此会话", command=lambda i=idx: self.delete_chat_at(i))
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def delete_chat_at(self, idx):
        chats = self.chats()
        if idx < 0 or idx >= len(chats):
            return
        chat = chats[idx]
        cid = chat.get("id")
        for task in getattr(self._task_manager, "active", {}).values():
            if task.key == (self.pid, self.active, cid):
                messagebox.showwarning("删除会话", "该会话当前正在运行任务，请先停止后再删除。", parent=self.window)
                return
        title = chat.get("title") or "建模会话"
        if not self._confirm_delete("确认删除", f"确定删除会话「{title}」及其对应的模型文件吗？"):
            return
        chats.pop(idx)
        if cid:
            self._safe_rmtree_in_home(self.chat_output(self.pid, cid).parent)
        if not chats:
            chats.append(self.blank_chat())
        next_idx = min(idx, len(chats) - 1)
        self.state["last_chat"][self.active] = chats[next_idx]["id"]
        self.mesh_stamp = None
        self.persist()
        self.refresh_chats(next_idx)

    def on_model(self, _event=None):
        selection=self.tree.selection()
        if not selection or selection[0] == "@unbound":
            return
        mid=selection[0]
        if self.active != mid and self.edit is not None:
            self.finish_edit(False)
        self.active=mid
        self.state["active"]=mid
        self.refresh_model()
        self.refresh_chats()

    def output(self, mid=None,pid=None):
        pid=pid or self.pid
        parent=self.root if pid=="default" else self.project_home(pid)
        return parent/"outputs"/(mid or self.active)

    def params_for(self,mid,pid=None):
        pid=pid or self.pid
        drafts=self.projects[pid].setdefault("drafts",{})
        if mid not in drafts:
            raw=self.models[mid].get("parameters",{})
            default=read(self.output(mid,pid)/"parameters.json",{})
            if "parameters" in default:
                default=default["parameters"]
            drafts[mid]={k:default.get(k,v) for k,v in raw.items()}
        return drafts[mid]

    def refresh_model(self):
        self.projection_sheet=None
        self.projection_btn.pack_forget()
        mid=self.active
        spec=self.models.get(mid,{})
        obj=self.unknown.get(mid,{})
        name=spec.get("name") or (Path(obj["path"]).name if obj else "车型工作区")
        self.heading.configure(text=name)
        paths=self.assets.get(mid,[])
        self.subhead.configure(text=(paths[0].name if paths else
            ("从当前原图独立建模" if obj else str(spec.get("source",""))))
            +("    ·    "+self.source_state[mid] if mid in self.source_state else ""),
            fg="#9e4a32" if mid in self.source_state else DIM)
        for w,enabled in ((self.build_btn, bool(spec) and (self.pid,mid) not in self.jobs),
                          (self.export_btn, bool(spec) and (self.pid,mid) not in self.jobs and (self.output(mid)/"frame.step").is_file()),
                          (self.open_btn,bool(paths or obj))):
            w.state(["!disabled" if enabled else "disabled"])
        self.params.delete(*self.params.get_children())
        self.param_hint.configure(text="此处显示本次构造尺寸。可通过会话改型，或打开 FreeCAD 模型编辑。" if obj
                                  else "双击数值可修改，完成后点击“按参数重建”。")
        self.reset_btn.state(["!disabled" if spec else "disabled"])
        self.new_readout_stamp=None
        notes=spec.get("notes",[])
        notes=notes if isinstance(notes,list) else [notes]
        evidence=spec.get("evidence",{})
        labels=dict(PARAMETER_NAMES,**spec.get("parameter_labels",{}))
        for k,v in (self.params_for(mid).items() if spec else []):
            meta=spec.get("parameter_meta",{}).get(k,{})
            if not isinstance(meta,dict):
                meta={"evidence":meta}
            unit=evidence.get("unit",evidence.get("units","")) if isinstance(evidence,dict) else ""
            inferred=isinstance(evidence,dict) and k in evidence.get("assumed_parameters",[])
            self.params.insert("", "end", iid=k,
                values=(meta.get("label",labels.get(k,k)),v,meta.get("unit",unit),
                        meta.get("evidence","建模推定" if inferred else "见图纸依据")))
        if isinstance(evidence,dict) and evidence:
            notes=[*notes,"原图索引"]
            for k,v in evidence.items():
                if k=="assumed_parameters" and isinstance(v,list):
                    v="、".join(labels.get(i,i) for i in v)
                elif isinstance(v,dict):
                    v="\n"+"\n".join(f"    {sk}   {sv if isinstance(sv,str) else json.dumps(sv,ensure_ascii=False)}" for sk,sv in v.items())
                elif isinstance(v,list):
                    v="、".join(str(t) for t in v)
                notes.append(EVIDENCE_NAMES.get(k,k)+"   "+str(v))
        if obj:
            notes=[obj.get("status","图纸待建立参数化模型"),obj["path"]]
            if obj.get("dxf"): notes.append("解码 DXF\n"+obj["dxf"])
        if mid in self.source_state:
            notes=[self.source_state[mid],*notes]
        self.set_text(self.notes_box,"\n\n".join(str(x) for x in notes if x) or "暂无图纸依据")
        self.set_text(self.log_box,"\n".join(self.logs.get(mid,[])) or "本次打开后尚无执行记录")
        if not obj:
            self.show_mesh(self.output(mid)/"mesh.json" if spec else None,mid)
        sheets={}
        if spec:
            choices=[self.root/"models"/mid/"drawing.png",self.output(mid)/"drawing.png"]
            if isinstance(spec.get("drawing"),str):
                choices.insert(0,self.root/spec["drawing"])
            drawing=next((p for p in choices if p.is_file()),None)
            if drawing:
                sheets["原图"]=drawing
            folder=self.root/"models"/mid
            for p in sorted(folder.glob("drawing-*.png")):
                sheets["原图分幅 "+p.stem.split("-")[-1]]=p
            overlay=folder/"overlay.png"
            if overlay.is_file():
                sheets["原始模型与原图侧视叠合"]=overlay
        if obj:
            self.refresh_source_sheets(obj)
        else:
            self.preview_key=None
            self.set_sheets(sheets)
        self.sync_live_tab()

    def set_sheets(self, sheets, notice=""):
        overlay_stamp=self.projection_sheet[1] if SHEET_TITLE in sheets and self.projection_sheet else None
        if (getattr(self,"sheets",None)!=sheets or getattr(self,"sheet_notice",None)!=notice
                or getattr(self,"sheet_overlay_stamp",None)!=overlay_stamp):
            old=self.sheet.get()
            retain=bool(old in sheets and getattr(self,"sheets",{}).get(old)==sheets[old])
            self.sheets, self.sheet_notice = sheets, notice
            self.sheet_overlay_stamp=overlay_stamp
            self.sheet["values"]=list(sheets)
            if retain: self.sheet.set(old)
            elif sheets: self.sheet.current(0)
            else: self.sheet.set("")
            self.show_sheet()
        self.dxf_btn.state(["!disabled" if self.decoded_path() else "disabled"])

    def on_drawing_tab(self, _event=None):
        if self.tabs.select()==str(self.drawing_page) and self.active in self.unknown:
            if self.preview_key in self.preview_results and self.preview_results[self.preview_key][2]:
                self.preview_results.pop(self.preview_key)
            self.refresh_source_sheets(self.unknown[self.active])

    def refresh_source_sheets(self, obj):
        path=Path(obj["path"])
        try:
            stat=path.stat()
        except OSError as exc:
            self.preview_key=None
            self.set_sheets({},f"原图读取失败：{exc}")
            return
        key=(self.pid,self.active,str(path),stat.st_size,stat.st_mtime_ns,obj.get("source_sha256"))
        self.preview_key=key
        overlay={SHEET_TITLE:self.projection_sheet[0]} if self.projection_sheet else {}
        if key in self.preview_results:
            sheets,_,notice=self.preview_results[key]
            self.set_sheets({**sheets,**overlay},notice)
            return
        self.set_sheets(overlay,"正在读取原图、标注和图纸布局…")
        if key in self.preview_tasks or self.tabs.select()!=str(self.drawing_page):
            return
        self.preview_tasks.add(key)
        cache=self.project_home()/"drawing_previews"
        def render():
            with self.preview_lock:
                if self.preview_key!=key:
                    self.events.put(("drawing_preview",key,None))
                    return
                try:
                    from frame_sheet_preview import prepare_preview
                    sheets,decoded=prepare_preview(path,cache,key[-1])
                    result=(sheets,decoded,"")
                except Exception as exc:
                    result=({},None,f"原图预览生成失败：{exc}")
            self.events.put(("drawing_preview",key,result))
        threading.Thread(target=render,daemon=True).start()

    def show_sheet(self):
        path=self.sheets.get(self.sheet.get())
        if self.sheet.get()==SHEET_TITLE:
            folder=self.current_result()
            if (not self.projection_sheet or not folder or not path or
                    path not in (folder/OVERLAY_FILENAME,folder/"agent_audits"/(self.projection_sheet[1]+".png"))):
                self.drawing.set_image(None,"回投图与当前已核验模型的会话不一致。")
                return
            self.drawing.set_image(path,expected_sha256=self.projection_sheet[1])
            return
        self.drawing.set_image(path,self.sheet_notice)

    def open_projection(self):
        if self.active not in self.unknown or not self.projection_sheet:
            return
        self.tabs.select(self.drawing_page)
        self.refresh_source_sheets(self.unknown[self.active])
        if SHEET_TITLE in self.sheets:
            self.sheet.set(SHEET_TITLE)
            self.show_sheet()

    def generate_projection(self):
        if self.request is not None or self.active not in self.unknown:
            return
        chat=self.selected_chat()
        if not chat or chat.get("drawing_agent") not in ("deepseek","kimi"):
            return
        folder=self.current_result()
        if not folder:
            return
        asset=self.unknown[self.active]
        source=Path(asset["path"])
        identity=dict(chat["new_verified_identity"])
        options={key:copy.deepcopy(asset[key]) for key in ("confirmed_drawing_units","confirmed_dimensions") if asset.get(key)}
        stop=threading.Event()
        key=(self.pid,self.active,chat["id"])
        self.new_readout_stamp=None
        def recheck():
            try:
                from frame_agent_tools import recheck_projection
                recheck_projection(source,folder,identity,stop=stop,**options)
                error=None
            except Exception as exc:
                error=str(exc)
            self.events.put(("projection_done",task.event_key,error))
        task=self.enqueue_task(key,recheck,label=source.name,kind='projection',stop=stop)
        self.launch_tasks();self.on_chat()

    @staticmethod
    def set_text(box, text):
        box.configure(state="normal"); box.delete("1.0","end")
        box.insert("end",public_text(text)); box.configure(state="disabled")

    def stop_step_playback(self):
        self._step_playing=False
        if self._step_after is not None:
            try:
                self.window.after_cancel(self._step_after)
            except tk.TclError:
                pass
            self._step_after=None
        if hasattr(self,"step_play_btn"):
            self.step_play_btn.configure(text="▶ 播放过程")

    def _set_step_controls_state(self, enabled):
        state=("!disabled",) if enabled else ("disabled",)
        for widget in (self.step_play_btn,self.step_prev_btn,self.step_next_btn,self.step_scale):
            widget.state(state)

    def load_build_steps(self, mesh_path, mesh_data):
        self.stop_step_playback()
        self._step_live=False
        steps_data=None
        if mesh_path is not None:
            steps_file=Path(mesh_path).with_name("build_steps.json")
            if steps_file.is_file():
                try:
                    raw=read(steps_file,None)
                    if isinstance(raw,dict) and raw.get("steps") and raw.get("meshes"):
                        steps_data=raw
                except (OSError,ValueError):
                    steps_data=None
        if steps_data is None and mesh_data:
            steps_data=_synthesize_build_steps(mesh_data)
        self._steps_data=steps_data
        steps=(steps_data or {}).get("steps") or []
        if not steps:
            self._step_index=0
            self._step_slider_lock=True
            self.step_scale.configure(from_=1,to=1)
            self.step_scale.set(1)
            self._step_slider_lock=False
            self.step_count_lbl.configure(text="步骤 0/0")
            self.step_caption.configure(text="暂无建模过程记录")
            self._set_step_controls_state(False)
            return
        total=len(steps)
        self._step_index=total-1
        self._step_slider_lock=True
        self.step_scale.configure(from_=1,to=max(1,total))
        self.step_scale.set(total)
        self._step_slider_lock=False
        last=steps[-1]
        self.step_count_lbl.configure(text=f"步骤 {total}/{total}")
        detail=last.get("detail") or ""
        title=last.get("title") or "建模完成"
        self.step_caption.configure(text=f"已完成全部 {total} 步 · 最后一步：{title}"+(f"（{detail}）" if detail and detail!=title else ""))
        self._set_step_controls_state(total>1)

    def apply_build_step(self, index, *, preserve_camera=True, highlight=True):
        steps=(self._steps_data or {}).get("steps") or []
        if not steps:
            return
        total=len(steps)
        idx=max(0,min(total-1,int(index)))
        self._step_index=idx
        payload,step=_step_mesh_payload(self._steps_data,idx)
        if not payload or not step:
            return
        try:
            self.viewer.load(payload,"",preserve_camera=preserve_camera)
        except (OSError,KeyError,ValueError):
            return
        active=step.get("active_part") or ""
        if highlight and active and active in self.viewer.names and idx < total-1:
            self.viewer.selected=self.viewer.names.index(active)
        elif highlight and active and active in self.viewer.names and self._step_playing:
            self.viewer.selected=self.viewer.names.index(active)
        else:
            self.viewer.selected=-1
        self.viewer.schedule()
        self.part["values"]=["全部部件"]+self.viewer.names
        self.part.current(0)
        self._step_slider_lock=True
        self.step_scale.set(idx+1)
        self._step_slider_lock=False
        self.step_count_lbl.configure(text=f"步骤 {idx+1}/{total}")
        title=step.get("title") or "建模步骤"
        detail=step.get("detail") or ""
        prefix="▶ 正在演示" if self._step_playing else "建模工序"
        self.step_caption.configure(text=f"{prefix} · 第 {idx+1} 步：{title}"+(f" — {detail}" if detail and detail!=title else ""))
        self.view_info.configure(text=f"当前显示 {len(self.viewer.names)} 个部件（第 {idx+1}/{total} 步）    ·    左键旋转  ·  滚轮缩放  ·  右键平移")

    def toggle_step_play(self):
        steps=(self._steps_data or {}).get("steps") or []
        if len(steps)<=1:
            return
        if self._step_playing:
            self.stop_step_playback()
            self.apply_build_step(self._step_index,preserve_camera=True,highlight=True)
            return
        self._step_playing=True
        self.step_play_btn.configure(text="⏸ 暂停")
        start=0 if self._step_index>=len(steps)-1 else self._step_index+1
        self.apply_build_step(start,preserve_camera=bool(self.viewer.names),highlight=True)
        self._schedule_step_tick()

    def _schedule_step_tick(self):
        if not self._step_playing or self.closed:
            return
        speed_map={"0.5x":1300,"1x":750,"2x":380}
        delay=speed_map.get(self.step_speed.get(),750)
        self._step_after=self.window.after(delay,self._step_tick)

    def _step_tick(self):
        self._step_after=None
        if not self._step_playing or self.closed:
            return
        steps=(self._steps_data or {}).get("steps") or []
        if self._step_index+1>=len(steps):
            self.stop_step_playback()
            self.apply_build_step(len(steps)-1,preserve_camera=True,highlight=False)
            return
        self.apply_build_step(self._step_index+1,preserve_camera=True,highlight=True)
        self._schedule_step_tick()

    def step_prev(self):
        if not self._steps_data:
            return
        self.stop_step_playback()
        self.apply_build_step(self._step_index-1,preserve_camera=True,highlight=True)

    def step_next(self):
        if not self._steps_data:
            return
        self.stop_step_playback()
        self.apply_build_step(self._step_index+1,preserve_camera=True,highlight=True)

    def on_step_scale(self, value):
        if self._step_slider_lock or not self._steps_data:
            return
        idx=int(round(float(value)))-1
        if idx==self._step_index:
            return
        self.stop_step_playback()
        self.apply_build_step(idx,preserve_camera=True,highlight=True)

    def _resolve_dxf_for_dimensions(self):
        if self.active in self.unknown:
            asset=self.unknown[self.active]
            for key in ("dxf","path"):
                raw=asset.get(key)
                if raw and str(raw).lower().endswith(".dxf") and Path(raw).is_file():
                    return Path(raw)
        decoded=self.decoded_path()
        if decoded and Path(decoded).is_file():
            return Path(decoded)
        return None

    def refresh_dimensions(self):
        show=bool(self.dim_toggle_var.get())
        self.viewer.set_show_dimensions(show)
        if not show:
            if self.viewer.names:
                self.view_info.configure(text=f"{len(self.viewer.names)} 个部件    ·    左键旋转  ·  滚轮缩放  ·  右键平移")
            return
        mesh_path=self._current_mesh_path
        mesh_data=self._current_mesh_data
        if not mesh_data:
            self.viewer.set_dimensions([])
            return
        cache_key=(str(mesh_path), self.mesh_stamp, self.active)
        dims=self._dim_cache.get(cache_key)
        if dims is None:
            from frame_dimensions_3d import extract_dimensions
            folder=Path(mesh_path).parent if mesh_path else None
            validation=read(folder/"validation.json",None) if folder else None
            params=read(folder/"parameters.json",None) if folder else None
            if params is None and self.active in self.models:
                params=self.params_for(self.active)
            dxf_path=self._resolve_dxf_for_dimensions()
            try:
                dims=extract_dimensions(mesh_data,validation=validation,params=params,dxf_path=dxf_path)
            except Exception:
                dims=[]
            if len(self._dim_cache)>=16:
                self._dim_cache.clear()
            self._dim_cache[cache_key]=dims
        self.viewer.set_dimensions(dims)
        self.viewer.set_show_dimensions(True)
        n_match=sum(1 for d in dims if d.get("status")=="match")
        n_mis=sum(1 for d in dims if d.get("status")=="mismatch")
        n_unc=sum(1 for d in dims if d.get("status")=="uncertain")
        self.view_info.configure(
            text=f"{len(self.viewer.names)} 个部件 · 实测标注 {len(dims)} 项（蓝一致 {n_match} / 红超差 {n_mis} / 黄未注待核 {n_unc}） · 左键旋转 · 滚轮缩放 · 右键平移"
        )

    def toggle_dimensions(self):
        self.refresh_dimensions()

    def show_mesh(self,mesh,identity):
        stamp=(str(mesh),mesh.stat().st_mtime_ns) if mesh and mesh.is_file() else (identity,None)
        if self.mesh_stamp==stamp and not self._step_live: return
        mesh_data=None
        try:
            mesh_data=read(mesh,None) if mesh else None
            self.viewer.load(mesh_data,"本会话尚无三维结果")
        except (OSError,KeyError,ValueError):
            mesh_data=None
            self.viewer.load(None,"无法读取三维网格")
        self.mesh_stamp=stamp
        self._current_mesh_path=mesh
        self._current_mesh_data=mesh_data
        self.load_build_steps(mesh,mesh_data)
        self.part["values"]=["全部部件"]+self.viewer.names
        self.part.current(0)
        self.view_info.configure(text=f"{len(self.viewer.names)} 个部件    ·    左键旋转  ·  滚轮缩放  ·  右键平移")
        self.refresh_dimensions()

    def part_change(self, _event=None):
        self.viewer.selected=self.part.current()-1
        self.viewer.schedule()

    def log(self,mid,text,pid=None):
        pid=pid or self.pid
        line=time.strftime("%H:%M:%S")+"    "+text
        self.projects[pid].setdefault("logs",{}).setdefault(mid,[]).append(line)
        if mid==self.active and pid==self.pid:
            self.set_text(self.log_box,"\n".join(self.logs[mid]))
            self.status.set(text.splitlines()[0][:140])

    def edit_param(self,event):
        if self.active not in self.models: return
        if self.edit is not None:
            self.finish_edit(True)
        row=self.params.identify_row(event.y) if event.keysym!="Return" else self.params.focus()
        if not row:
            return
        box=self.params.bbox(row,"value")
        if not box:
            return
        entry=ttk.Entry(self.params)
        entry.insert(0,self.params.set(row,"value"));entry.select_range(0,"end")
        entry.place(x=box[0],y=box[1],width=box[2],height=box[3]);entry.focus_set()
        self.edit=(self.active,row,entry)
        entry.bind("<Return>",lambda _:self.finish_edit(True))
        entry.bind("<Escape>",lambda _:self.finish_edit(False))
        entry.bind("<FocusOut>",lambda _:self.finish_edit(True))

    def finish_edit(self,save):
        if self.edit is None:
            return True
        mid,row,entry=self.edit
        self.edit=None
        value=entry.get().strip()
        entry.destroy()
        if save:
            try:
                number=float(value)
                if not math.isfinite(number):
                    raise ValueError()
            except ValueError:
                messagebox.showerror("参数无效","请输入有限数值。",parent=self.window)
                return False
            self.params_for(mid)[row]=number
            if self.params.exists(row):
                self.params.set(row,"value",number)
            self.status.set("参数已修改，点击“按参数重建”更新三维模型。")
        return True

    def reset_values(self):
        if self.active in self.models:
            self.finish_edit(False)
            self.drafts[self.active]=dict(self.models[self.active].get("parameters",{}))
            self.refresh_model()
            self.status.set("已载入图纸初始参数，重建后更新模型。")

    def build(self):
        mid=self.active
        if mid not in self.models or (self.pid,mid) in self.jobs or not self.finish_edit(True):
            return
        self.begin_build(mid)

    def begin_build(self,mid,pid=None):
        pid=pid or self.pid
        job=(pid,mid)
        if job in self.jobs:
            return
        if not (self.root/"build.py").is_file():
            self.log(mid,"未找到 build.py",pid)
            return
        values=dict(self.params_for(mid,pid))
        output=self.output(mid,pid)
        self.jobs.add(job)
        self.log(mid,"开始按当前参数重建三维模型",pid)
        if self.active==mid and pid==self.pid: self.refresh_model()
        self.persist()
        def run():
            tmp=self.home/"jobs"/(uuid.uuid4().hex+".json")
            try:
                write(tmp,values)
                args=[sys.executable,str(self.root/"build.py"),"--model",mid,"--params",str(tmp)]
                if pid!="default": args.extend(["--output-dir",str(output)])
                p=subprocess.run(args,
                    cwd=self.root,env=dict(os.environ,PYTHONIOENCODING="utf-8"),capture_output=True,
                    creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
                result_text=(p.stdout+p.stderr).decode("utf-8",errors="replace")
                ok=p.returncode==0 and all((output/f).is_file() for f in ("frame.step","mesh.json"))
                self.events.put(("build",job,(ok,result_text)))
            except Exception as exc:
                self.events.put(("build",job,(False,str(exc))))
            finally:
                tmp.unlink(missing_ok=True)
        threading.Thread(target=run,daemon=True).start()

    def export(self):
        if self.active in self.unknown:
            if self.tabs.select()==str(self.live.page):
                self.live.page._export()
                return
            folder=self.current_result()
            if not folder: return
            filename=Path(self.unknown[self.active]["path"]).stem+".step"
        elif self.active in self.models:
            folder=self.output();filename=self.active+".step"
        else: return
        source=folder/"frame.step"
        dest=filedialog.asksaveasfilename(title="导出当前已生成的 STEP",initialfile=filename,
                defaultextension=".step",filetypes=[("STEP 三维实体","*.step *.stp")])
        if dest and source.resolve()!=Path(dest).resolve():
            try:
                shutil.copyfile(source,dest); self.log(self.active,"已导出 "+dest)
            except OSError as error:
                messagebox.showerror("导出失败",str(error),parent=self.window)

    def open_source(self):
        paths=self.assets.get(self.active,[])
        if not paths and self.active in self.unknown:
            paths=[Path(self.unknown[self.active]["path"])]
        if paths:
            try: os.startfile(paths[0])
            except OSError as error: messagebox.showerror("打开图纸",str(error),parent=self.window)

    def decoded_path(self):
        item=self.unknown.get(self.active,{})
        if self.preview_key and self.preview_key[:2]==(self.pid,self.active):
            preview=self.preview_results.get(self.preview_key)
            if preview and preview[1] and preview[1].is_file(): return preview[1]
        if item.get("dxf"):
            path=Path(item["dxf"])
            if path.is_file(): return path
        for src in self.assets.get(self.active,[]):
            candidate=src if src.suffix.lower()==".dxf" else self.root/"work"/"dxf"/(src.stem+".dxf")
            if candidate.is_file(): return candidate
        return None

    def open_dxf(self):
        path=self.decoded_path()
        if path:
            try: os.startfile(path)
            except OSError as error: messagebox.showerror("打开 DXF",str(error),parent=self.window)

    def import_files(self,as_new=True):
        names=filedialog.askopenfilenames(title="选择首次建模的二维工程图" if as_new else "按已有车型匹配图纸",
                initialdir=str(self.root/"example"),
                filetypes=[("CAD 图纸","*.dwg *.dxf"),("DWG","*.dwg"),("DXF","*.dxf")])
        if not names: return
        self.status.set("正在导入独立新图…" if as_new else "正在匹配已核对的车型…")
        pid=self.pid
        matches={} if as_new else dict(self.matches)
        home=self.project_home(pid)
        def run():
            results=[]
            for name in names:
                path=Path(name)
                try:
                    sha=digest(path)
                    mids=[] if as_new else sorted(matches.get(sha,[]))
                    if not as_new and not mids and path.suffix.lower()==".dxf":
                        from dwg_import import dxf_geometry_fingerprint
                        mids=sorted(matches.get(dxf_geometry_fingerprint(path),[]))
                    key="new_"+uuid.uuid4().hex if as_new else sha
                    obj={"path":str(path),"source_sha256":sha}
                    if as_new or pid!="default":
                        archived=home/"drawings"/key/"path"/path.name
                        archived.parent.mkdir(parents=True,exist_ok=True)
                        if not archived.is_file():
                            with tempfile.TemporaryDirectory(dir=archived.parent) as temp:
                                tmp=Path(temp)/"import";shutil.copyfile(path,tmp)
                                if digest(tmp)!=sha:raise OSError("读取期间图纸已改变，请重新导入。")
                                tmp.replace(archived)
                        obj["path"]=str(archived)
                        path=archived
                    if mids: obj["models"]=mids
                    if not mids:
                        obj.update(mode="new_drawing",status="点击「在线读图建模」开始；「本机从新图建模」用于自动工具对照。")
                        if path.suffix.lower()==".dxf":
                            obj["dxf"]=str(path)
                        elif not as_new:
                            # Preserve the conventional importer's separately openable DXF.
                            from dwg_import import convert_drawing
                            target=home/"drawings"/key/"dxf"/"drawing.dxf"
                            try:
                                if not target.is_file(): convert_drawing(path,target)
                                obj["dxf"]=str(target)
                            except (OSError,RuntimeError,ValueError) as exc:
                                obj["status"]+="\nDXF 解码结果："+str(exc)
                    results.append((key,obj,mids))
                except (OSError,ValueError) as exc:
                    self.events.put(("notice","",f"{path.name} 读取失败：{exc}"))
            self.events.put(("import",pid,results))
        threading.Thread(target=run,daemon=True).start()

    def on_import(self,results,pid=None):
        if not results: return
        pid=pid or self.pid
        targets=[]
        pending=0
        first=None
        for key,obj,mids in results:
            self.projects[pid]["imported"][key]=obj
            if mids:
                targets.extend(m for m in mids if m not in targets)
                first=first or mids[0]
            else:
                pending+=1
                first=first or "drawing_"+key
                if self.pid==pid:
                    uid="drawing_"+key
                    self.unknown[uid]=obj
                    if not self.tree.exists("@unbound"):
                        self.tree.insert("","end",iid="@unbound",text="独立新图",open=True)
                    if not self.tree.exists(uid):
                        self.tree.insert("@unbound","end",iid=uid,text=Path(obj["path"]).name)
        self.include_models(pid,targets)
        self.persist()
        if self.pid==pid:
            if targets: self.load_catalog(first)
            elif first:
                self.tree.selection_set(first);self.tree.see(first);self.on_model()
        for mid in targets:self.ensure_outputs(mid,pid)
        self.status.set(f"{self.projects[pid]['name']}  ·  已匹配 {len(targets)} 个现有车型，已导入 {pending} 份独立新图。")

    def persist(self):
        write(self.home/"workspace.json",self.store)

    def restore_verified_chats(self):
        # An older window may have saved its workspace index after a build in a second window.
        for path in (self.project_home()/"frame_chats").glob("*/verified_chat.json"):
            try:
                record=read(path,{})
                mid,chat=record['drawing'],record['chat']
                asset=self.state['imported'].get(mid.removeprefix('drawing_'),{})
                identity=chat['new_verified_identity']
                if (asset.get('mode')!='new_drawing' or not asset.get('source_sha256') or
                    asset['source_sha256']!=identity['source_sha256'] or chat['id']!=path.parent.name or
                    chat.get('new_build_identity')!=identity or not chat.get('has_model')):
                    continue
                chats=self.state['chats'].setdefault(mid,[])
                old=next((c for c in chats if c['id']==chat['id']),None)
                if old is not None:
                    history=old['messages']
                    if len(history)>=len(chat['messages']) or chat['messages'][:len(history)]!=history:
                        continue
                folder=path.parent/'model'
                if self.online_file_identity(read(folder/'validation.json',{}),folder,asset['source_sha256'])!=identity:
                    continue
                if old is None: chats.append(chat)
                else: old.update(chat)
            except (OSError,ValueError,KeyError,TypeError):
                continue

    @property
    def engine(self):
        return self.config.get("engine", "deepseek")

    def select_engine(self, engine):
        self.config["engine"] = engine
        self.route.current(int(engine == "kimi"))
        self.connection_status()

    def switch_route(self, _event=None):
        if self.request:
            self.route.current(int(self.engine == "kimi"))
            return
        target = ("deepseek", "kimi")[self.route.current()]
        self.select_engine(target)
        chat = self.selected_chat()
        if chat:
            # Native sessions and their CAD receipts belong to one provider.
            for index, candidate in reversed(list(enumerate(self.chats()))):
                engine = self.chat_engine(candidate)
                if candidate is not chat and engine == target:
                    self.refresh_chats(index)
                    break
            else:
                if chat.get("messages") or self.pending_images():
                    self.new_chat()
        if self.selected_chat() and not self.selected_chat()["messages"]:
            self.selected_chat()["engine"] = target
        self.persist()

    def pending_images(self):
        chat = self.selected_chat()
        return self.image_drafts.get(chat["id"], []) if chat else []

    def add_images(self, sources):
        chat = self.selected_chat()
        if not chat:
            return
        draft = self.image_drafts.setdefault(chat["id"], [])
        try:
            for source, name in sources:
                image = save_image(self.home, source, name)
                if image not in draft:
                    draft.append(image)
        except (ValueError, OSError, Image.DecompressionBombError) as exc:
            messagebox.showerror("添加图片", public_text(exc), parent=self.window)
        self.refresh_images()

    def pick_images(self):
        files = filedialog.askopenfilenames(parent=self.window, title="添加图片",
            filetypes=[("图片", "*.png *.jpg *.jpeg *.webp")])
        self.add_images((path, Path(path).name) for path in files)

    def paste_image(self, _event):
        try:
            image = ImageGrab.grabclipboard()
        except OSError:
            return
        if isinstance(image, Image.Image):
            self.add_images([(image, "剪贴板截图.png")])
            return "break"
        if isinstance(image, list):
            paths = [Path(p) for p in image if Path(p).suffix.lower() in (".jpg",".jpeg",".png",".webp")]
            if paths:
                self.add_images((p,p.name) for p in paths)
                return "break"

    def refresh_images(self):
        images = self.pending_images()
        stamp = tuple((img["file"], img["name"]) for img in images)
        if getattr(self, "attachment_view_key", None) == stamp:
            return
        self.attachment_view_key = stamp
        for child in self.attachment_list.winfo_children():
            child.destroy()
        if not images:
            return
        names = [f"{i}/{len(images)}  {public_text(img['name'])}" for i,img in enumerate(images,1)]
        picker = ttk.Combobox(self.attachment_list, state="readonly", values=names, width=12)
        picker.current(len(images)-1)
        picker.pack(side="left",fill="x",expand=True)
        button(self.attachment_list,"预览",lambda:self.preview_image(images[picker.current()])).pack(side="left")
        button(self.attachment_list,"移除",lambda:self.remove_image(images[picker.current()])).pack(side="left")

    def remove_image(self, image):
        self.pending_images().remove(image)
        self.refresh_images()

    def preview_image(self, image):
        try:
            with Image.open(image_payload(self.home,image)["path"]) as original:
                original.thumbnail((840,580))
                photo = ImageTk.PhotoImage(original)
        except (ValueError, OSError) as exc:
            messagebox.showerror("查看图片",public_text(exc),parent=self.window)
            return
        win = tk.Toplevel(self.window)
        win.title(public_text(image["name"]))
        view = tk.Label(win,image=photo)
        view.image = photo
        view.pack()

    def connection_status(self):
        status=connection_status(self.config,self.session_keys.get(self.engine,""))
        self.conn.configure(text=status["label"],fg=BLUE if status["ready"] else "#9e4a32",
                            wraplength=350,justify="left")
        return status

    def settings(self):
        win=tk.Toplevel(self.window); win.title("项目助手 · 连接设置")
        win.transient(self.window);win.configure(bg=PAPER);win.resizable(False,False)
        body=tk.Frame(win,padx=18,pady=15,bg=PAPER);body.pack()
        reference=tk.StringVar(value=self.config.get("reference_dir") or str(ROOT))
        selected_engine=self.engine
        secret=tk.StringVar(value=self.session_keys.get(selected_engine,""))
        label(body,self.route.get()+" · 连接设置",12,True).pack(anchor="w")
        label(body,"工作台运行目录",9,color=DIM).pack(anchor="w",pady=(8,3))
        row=tk.Frame(body,bg=PAPER);row.pack(fill="x")
        ttk.Entry(row,textvariable=reference,width=48).pack(side="left",fill="x",expand=True)
        def pick():
            path=filedialog.askdirectory(parent=win,title="选择工作台运行目录")
            if path: reference.set(path)
        button(row,"浏览",pick).pack(side="left")
        label(body,"临时访问密钥（仅用于当前线路）",9,color=DIM).pack(anchor="w",pady=(10,3))
        ttk.Entry(body,textvariable=secret,show="•").pack(fill="x")
        detail=label(body,"",9,color=DIM,wraplength=380,justify="left")
        detail.pack(anchor="w",pady=(10,0))
        def check():
            current=dict(self.config,reference_dir=reference.get().strip())
            status=connection_status(current,secret.get().strip())
            detail.configure(text=public_text(status["detail"]),fg=DIM if status["ready"] else "#9e4a32")
        probe_stop=threading.Event()
        probe_timer=None
        def close_probe(event):
            if event.widget==win:
                probe_stop.set()
                if probe_timer: win.after_cancel(probe_timer)
        win.bind("<Destroy>",close_probe,add="+")
        def probe():
            nonlocal probe_timer
            options=dict(self.config,reference_dir=reference.get().strip())
            token=secret.get().strip()
            result=queue.Queue()
            online.state(["disabled"])
            detail.configure(text="正在请求测试回复…",fg=DIM)
            def run():
                try: result.put((True,test_connection(options,token,probe_stop)))
                except Exception as exc: result.put((False,str(exc)))
            def poll():
                nonlocal probe_timer
                probe_timer=None
                try: ok,info=result.get_nowait()
                except queue.Empty:
                    probe_timer=win.after(120,poll)
                    return
                detail.configure(text=public_text(info),fg=BLUE if ok else "#9e4a32")
                online.state(["!disabled"])
            threading.Thread(target=run,daemon=True).start()
            probe_timer=win.after(120,poll)
        def apply():
            self.config["reference_dir"]=reference.get().strip()
            self.session_keys[selected_engine]=secret.get().strip();self.persist();self.connection_status();win.destroy()
        row=tk.Frame(body,bg=PAPER);row.pack(fill="x",pady=(12,0))
        button(row,"检查本机配置",check).pack(side="left")
        online=button(row,"测试在线连接",probe)
        online.pack(side="left",padx=6)
        button(row,"保存设置",apply,True).pack(side="right")
        check()
        win.grab_set()

    def chats(self):
        return self.state["chats"].setdefault(self.active or "@assistant",[])

    def chat_engine(self, chat):
        if chat.get("drawing_agent") == "local":
            return None
        return chat.get("engine") or chat.get("drawing_agent") or ("deepseek" if chat["messages"] else self.engine)

    def blank_chat(self):
        return {"id":uuid.uuid4().hex,"title":"建模会话","messages":[],"engine":self.engine}

    def new_chat(self):
        self.chats().append(self.blank_chat())
        self.refresh_chats(len(self.chats())-1);self.persist()

    def refresh_chats(self,index=None):
        chats=self.chats()
        if not chats:
            chats.append(self.blank_chat())
        self.convos.delete(0,"end")
        for i,chat in enumerate(chats):
            self.convos.insert("end",f"{i+1}   {public_text(chat['title'])}")
        selected=self.state.setdefault("last_chat",{}).get(self.active or "@assistant",0) if index is None else index
        if chats:
            selected=min(max(0,selected),len(chats)-1)
            self.convos.selection_set(selected);self.convos.see(selected)
        self.on_chat()

    def selected_chat(self):
        idx=self.convos.curselection()
        if idx and idx[0]<len(self.chats()):
            return self.chats()[idx[0]]
        return None

    def on_chat(self,_event=None):
        chat=self.selected_chat()
        composer_key=(self.pid,self.active or '@assistant',chat['id']) if chat else None
        if composer_key!=self.composer_key:
            if self.composer_key is not None:
                self.input_drafts[self.composer_key]=self.input.get('1.0','end-1c')
            self.input.delete('1.0','end')
            self.input.insert('1.0',self.input_drafts.get(composer_key,''))
            self.composer_key=composer_key
        self.chat_text.configure(state="normal");self.chat_text.delete("1.0","end")
        if chat:
            self.state.setdefault("last_chat",{})[self.active or "@assistant"]=self.convos.curselection()[0]
        if not chat or not chat["messages"]:
            if self.active in self.models:
                hint="例如：按当前图纸生成参数化模型并核验 STEP，把图纸尺寸和推定尺寸分别列出。"
            elif self.active:
                hint="例如：从这张新图识别车架，生成三维实体并核验 STEP。列出图上有依据的尺寸和需要推定的部分。"
            else:
                hint="可以添加图片，或粘贴截图后向项目助手提问。"
            self.chat_text.insert("end",hint,"note")
        for msg in chat["messages"] if chat else []:
            author={"user":"你","assistant":"项目助手","error":"请求状态","tool":"车架工具","local":"本机自动工具对照"}.get(msg["role"],"记录")
            self.chat_text.insert("end",author+"\n","who")
            self.chat_text.insert("end",public_text(msg["content"])+"\n",{"error":"fail","tool":"note"}.get(msg["role"],()))
            for image in msg.get("images", []):
                tag="photo_"+image["file"]
                self.chat_text.insert("end","图片 · "+public_text(image["name"])+"\n",tag)
                self.chat_text.tag_configure(tag,foreground=BLUE,underline=True)
                self.chat_text.tag_bind(tag,"<Button-1>",lambda _,img=image:self.preview_image(img))
        self.chat_text.configure(state="disabled");self.chat_text.see("end")
        if chat:
            engine = self.chat_engine(chat)
            if engine and engine != self.engine:
                self.select_engine(engine)
        self.route.configure(state="disabled" if self.request else "readonly")
        self.refresh_images()
        active_request=chat and self.request and self.request[:3]==(self.pid,self.active or "@assistant",chat["id"])
        context=("当前车型  ·  "+self.active) if self.active in self.models else (
            "当前图纸  ·  "+Path(self.unknown[self.active]["path"]).name if self.active in self.unknown else "")
        feedback=(chat.get("last_new_error") or chat.get("last_new_notice")) if chat else None
        self.chat_info.configure(text=public_text(self.request_status if active_request else (feedback or context)))
        self.stop_btn.state(["!disabled" if active_request and not self.request[-1].is_set() else "disabled"])
        self.send_btn.state(["!disabled" if chat and not self.request else "disabled"])
        self.refresh_task_view()
        if self.active in self.unknown:
            resume=self.recoverable_plan(chat)
            self.deepseek_build_btn.configure(text="继续上次建模" if resume else "在线读图建模")
            if resume and not active_request:
                self.chat_info.configure(text="重启前已保存当前图纸的方案，可以继续建模并回读 STEP。")
            result=self.current_result() if chat and chat.get("has_model") else None
            self.show_mesh(result/"mesh.json" if result else None,chat["id"] if chat else self.active)
            self.show_new_evidence(result,chat)
            if self.tabs.select()==str(self.drawing_page):
                self.refresh_source_sheets(self.unknown[self.active])
            if result:
                self.view_info.configure(text=f"STEP 已回读  ·  {len(self.viewer.names)} 个模型部件  ·  {self.result_label(chat)}  ·  {self.new_coverage_caption}")
            if self.tabs.select()==str(self.live.page):
                if result:
                    self.live.select_drawing(self.pid,self.active,chat["id"],result,
                                             Path(self.unknown[self.active]["path"]).name)
                else:
                    self.live.select(None,None,None,{})
            self.build_btn.state(["!disabled" if chat and self.request is None else "disabled"])
            self.deepseek_build_btn.state(["!disabled" if chat and self.request is None else "disabled"])
            self.export_btn.state(["!disabled" if result else "disabled"])
        fresh=self.active in self.unknown
        self.preview_result_btn.configure(text="预览结果" if fresh else "查看建模结果",width=7 if fresh else -1)
        self.result_dir_btn.configure(text="结果目录" if fresh else "打开结果目录",width=7 if fresh else -1)
        self.parametric_result_btn.configure(width=7)
        if fresh and result:
            self.parametric_result_btn.pack(side="left",padx=(0,5),pady=(0,6))
        else:
            self.parametric_result_btn.pack_forget()
        for btn in (self.preview_result_btn,self.result_dir_btn):
            if chat and chat.get("has_model") and (self.active not in self.unknown or result):
                btn.pack(side="left",padx=(0,5),pady=(0,6))
            else:
                btn.pack_forget()

    @staticmethod
    def result_label(chat):
        label = {"deepseek":"在线读图方案","kimi":"在线读图方案","local":"本机自动工具对照"}.get(
            chat.get("drawing_agent"),"历史建模结果（未记录方案来源）")
        quality = chat.get("workflow_summary") or {}
        if (quality and chat.get("has_model") and chat.get("drawing_agent") in ("deepseek","kimi")
                and quality.get("identity")==chat.get("new_verified_identity")==chat.get("new_build_identity")):
            return label + " · " + quality["caption"]
        return label

    @staticmethod
    def source_coverage_caption(coverage):
        if not coverage:
            return "未记录原图证据核对结果"
        if coverage["outstanding"]:
            return f"原图仍有 {coverage['outstanding']} 项待核对"
        if coverage["status"]=="reviewed":
            return "已审阅本次扫描提取的原图证据"
        return "原图证据扫描范围不全"

    def show_new_evidence(self,folder,chat):
        chat_id=chat["id"] if chat else self.active
        file=folder/"validation.json" if folder else None
        error=(chat.get("last_new_error") or chat.get("last_new_notice")) if chat else None
        if (not folder and not self.request and chat and chat.get("has_model")
                and chat.get("drawing_agent") in ("deepseek","kimi")):
            error="当前文件缺少一致的构建和核验回执，请在会话中重新核验模型。"
        audit_path=folder/"detail_audit.json" if folder else None
        sidecar=folder/"projection_review.json" if folder else None
        overlay=folder/OVERLAY_FILENAME if folder else None
        stamp=(chat_id,file.stat().st_mtime_ns if file and file.is_file() else None,
               audit_path.stat().st_mtime_ns if audit_path and audit_path.is_file() else None,
               sidecar.stat().st_mtime_ns if sidecar and sidecar.is_file() else None,
               overlay.stat().st_mtime_ns if overlay and overlay.is_file() else None,self.request is not None,error)
        if self.new_readout_stamp==stamp: return
        self.new_readout_stamp=stamp
        self.projection_sheet=None
        self.projection_btn.pack_forget()
        self.new_coverage_caption="未记录原图证据核对结果"
        self.params.delete(*self.params.get_children())
        notes=[self.unknown[self.active]["path"]]
        if file and file.is_file():
            try:
                report=read(file,{})
                plan=report.get("drawing_plan",{})
                sections=plan.get("sections",{})
                notes.append("方案来源  ·  "+self.result_label(chat))
                if chat.get("drawing_agent") in ("deepseek","kimi"):
                    decision=plan.get("model_decision",{})
                    audit=read(audit_path,{})
                    identity={"source_sha256":plan.get("source_sha256"),"plan_sha256":decision.get("plan_sha256"),
                              "step_sha256":report.get("independent_step_check",{}).get("step_sha256")}
                    projection,self.projection_sheet=bound_projection(folder,identity,audit)
                    if projection:
                        notes.append(projection_caption(projection))
                    if self.projection_sheet:
                        self.projection_btn.configure(text="查看原图与 STEP 回投",command=self.open_projection)
                    else:
                        self.projection_btn.configure(text="生成回投检查",command=self.generate_projection)
                    self.projection_btn.state(["disabled" if self.request else "!disabled"])
                    self.projection_btn.pack(anchor="w",before=self.notes_box.master,padx=8,pady=5)
                    if audit_path.is_file():
                        if (audit.get("source_sha256")==plan.get("source_sha256") and
                            audit.get("plan_sha256")==decision.get("plan_sha256") and
                            audit.get("step_sha256")==report.get("independent_step_check",{}).get("step_sha256")):
                            coverage=audit.get("source_coverage")
                            if coverage:
                                self.new_coverage_caption=self.source_coverage_caption(coverage)
                                states={"unreviewed":"未经审阅","partial":"仅部分有据","deferred":"定位或形状待定",
                                        "omitted":"本次未建","geometry_linked":"已关联实测几何",
                                        "classified_context":"判为背景或重复投影","context":"参考资料"}
                                totals="，".join(f"{label} {count} 项" for key,label in states.items()
                                                if (count:=coverage["counts"].get(key,0)))
                                evidence=[self.new_coverage_caption,totals]
                                if coverage.get("complete_scan") is False:
                                    evidence.append("图纸中有本次扫描无法读取的内容。")
                                open_items=[row for row in coverage.get("items",[]) if row.get("outstanding")]
                                for row in open_items[:40]:
                                    evidence.append(f"• {row['label']}（{row['id']}）　{states.get(row['status'],row['status'])}　"
                                                    +" ".join(str(row[k]) for k in ("reason","finding") if row.get(k)))
                                if len(open_items)>40:
                                    evidence.append(f"另有 {len(open_items)-40} 项，完整清单见结果目录 detail_audit.json。")
                                notes.append("原图证据与三维模型\n"+"\n".join(filter(None,evidence)))
                            else:
                                notes.append("这份结果只记录了下列几何检查。原图证据覆盖情况需重新核验。")
                            review=audit.get("method_review",{})
                            topics={"tube_section":"原图管截面","turned_mount":"阶梯安装件","radial_hole":"径向孔","formed_plate":"板件成形"}
                            choices={"in_plan":"已纳入方案","deferred":"暂缓","needs_review":"待判读"}
                            decisions=[]
                            for item in review.get("items",[]):
                                topic=topics.get(item["topic"],item["topic"])
                                choice=choices.get(item["status"],item["status"])
                                decisions.append(" · ".join(filter(None,[topic,item.get("part"),choice,item.get("reason"),item.get("review_hint")])))
                            for topic,reason in review.get("unassessed",{}).items():
                                decisions.append(f"{topics.get(topic,topic)} · 本次未能判读 · {reason}")
                            if decisions:
                                notes.append("对原图候选的取舍\n"+"\n".join(decisions))
                            labels={"matched":"符合","missing":"未检出","mismatch":"不符","unresolved":"待核对"}
                            rows=[]
                            for check in audit.get("checks",[]):
                                title=check.get('label') or check['id']
                                state=labels.get(check['status'],check['status'])
                                row=f"• {title}　{state}"
                                detail=check.get('reason') or check.get('action')
                                if detail: row+=f"　{detail}"
                                handles=check.get('handles') or []
                                if handles:
                                    suffix=f" 等 {len(handles)} 个" if len(handles)>3 else ""
                                    row+="　[图元 "+", ".join(map(str,handles[:3]))+suffix+"]"
                                rows.append(row)
                            notes.append("原图与导出 STEP 的细节对照\n"+"\n".join(rows))
                    notes.append("管件连接判断\n"+decision["topology_reasoning"])
                    unknowns=decision.get("unknowns",[])
                    notes.append("模型列出的待确认项\n"+("\n".join("• "+u for u in unknowns) or "模型未列出待确认项。"))
                for key,value in read(folder/"parameters.json",{}).items():
                    entry=sections.get("evidence",{}).get(key,{})
                    source=entry.get("source_text") or entry.get("method") or "见图纸依据"
                    if key in plan.get("user_overrides",{}): source="会话指定改型"
                    ids=", ".join(str(x) for x in entry.get("handles",[]))
                    if ids: source+=f"  [{ids}]"
                    name={"head_id":"头管内径","bb_id":"五通内径","seat_ream_dia":"座管铰孔直径",
                          "seat_ream_depth":"座管铰孔深度"}.get(key,PARAMETER_NAMES.get(key,key))
                    self.params.insert("","end",iid=key,values=(name,value,"mm",source))
                notes += [*plan.get("side",{}).get("assumptions",[]),*sections.get("assumptions",[]),
                          *plan.get("unresolved_fittings",[]),
                          *report.get("construction_notes",[]),"完整尺寸、图元依据和独立实测见结果目录中的 validation.json。"]
            except (OSError,ValueError,KeyError) as exc:
                notes.append("读取本会话的建模依据失败："+str(exc))
        elif error: notes.append(error)
        else: notes.append("点击「在线读图建模」或在会话中输入请求。「本机从新图建模」会单独生成自动工具对照。")
        self.set_text(self.notes_box,public_text("\n\n".join(str(x) for x in notes if x)))

    def keyboard_send(self,_):
        self.send()
        return "break"

    def chat_output(self,pid,token):
        # Chat UUIDs are unique within the workspace. Keeping the binding path
        # short also leaves room for DSH's own session tree on Windows.
        return self.project_home(pid)/"frame_chats"/token/"model"

    def current_result(self):
        chat=self.selected_chat()
        if not chat or not chat.get("has_model"):
            return None
        if (self.active in self.unknown and self.request
                and not self.projection_request and self.request[:3]==(self.pid,self.active or "@assistant",chat["id"])):
            return None
        path=self.chat_output(self.pid,chat["id"])
        if not self.result_ready(path): return None
        if chat.get("drawing_agent") in ("deepseek","kimi"):
            expected=chat.get("new_verified_identity")
            if not expected or expected!=chat.get("new_build_identity"): return None
            try:
                report=read(path/"validation.json",{})
                source=Path(self.unknown[self.active]["path"])
                if self.online_file_identity(report,path,digest(source))!=expected: return None
            except (KeyError,ValueError,OSError,TypeError):
                return None
        return path

    def result_ready(self,path):
        try:
            if recover_pending(path) is None:
                self.status.set("正在保存本会话的模型，完成后即可打开。")
                return False
        except (OSError,ValueError) as exc:
            messagebox.showerror("恢复建模结果",str(exc),parent=self.window)
            return False
        return True

    def open_result_directory(self):
        folder=self.current_result()
        if folder:
            try: os.startfile(folder)
            except OSError as exc: messagebox.showerror("打开结果目录",str(exc),parent=self.window)

    def preview_result(self):
        folder=self.current_result()
        if not folder: return
        try:
            mesh=read(folder/"mesh.json",None)
            if not mesh: raise ValueError("未找到本会话的三维网格。")
        except (OSError,ValueError) as exc:
            messagebox.showerror("建模结果",str(exc),parent=self.window)
            return
        win=tk.Toplevel(self.window)
        win.title(self.heading.cget("text")+" · 会话建模结果")
        win.geometry("860x620")
        bar=tk.Frame(win,bg=PAPER);bar.pack(fill="x")
        title=self.result_label(self.selected_chat()) if self.active in self.unknown else "最近一次成功建模"
        label(bar,title,11,True).pack(side="left",padx=12,pady=8)
        def open_file(name):
            if not self.result_ready(folder): return
            try:
                if name=="parametric.FCStd":
                    from freecad_parametric_cli import open_document
                    open_document(folder/name)
                else: os.startfile(folder/name)
            except (OSError,ValueError) as exc: messagebox.showerror("打开文件",str(exc),parent=win)
        button(bar,"打开 STEP",lambda:open_file("frame.step")).pack(side="right",padx=6)
        button(bar,"打开 FreeCAD 模型",lambda:open_file("parametric.FCStd")).pack(side="right")
        view=FrameView(win)
        view.pack(fill="both",expand=True)
        view.load(mesh)

    def local_new_model(self):
        if self.active in self.unknown:
            self.send(local=True)

    def deepseek_new_model(self):
        if self.active in self.unknown:
            self.send(standard=True)

    def recoverable_plan(self,chat):
        if not chat or self.request is not None or self.active not in self.unknown:
            return None
        return interrupted_plan(chat,self.chat_output(self.pid,chat["id"]),
                                self.unknown[self.active].get("source_sha256"),self.boot_time)

    @staticmethod
    def online_file_identity(report,folder,source_hash):
        plan=report["drawing_plan"]
        check=report["independent_step_check"]
        decision=plan["model_decision"]
        plan_sha=decision["plan_sha256"]
        if (not check.get("valid") or plan["mode"]!="new_drawing" or plan["source_sha256"]!=source_hash
                or decision.get("source_sha256")!=source_hash or decision.get("provenance")!="model_submitted"
                or not isinstance(plan_sha,str) or len(plan_sha)!=64 or any(c not in "0123456789abcdef" for c in plan_sha)):
            raise ValueError("模型的原图或建模方案标识与会话不一致。")
        step_sha=digest(folder/"frame.step")
        if check["step_sha256"]!=step_sha:
            raise ValueError("当前 STEP 与核验记录不一致。")
        return {"source_sha256":source_hash,"plan_sha256":plan_sha,"step_sha256":step_sha}

    @staticmethod
    def check_new_receipt(result,folder,source_hash,local):
        report=read(folder/"validation.json",{})
        plan=report.get("drawing_plan",{})
        verified=report.get("independent_step_check",{})
        if (not result.get("ok") or not result.get("verified",{}).get("valid") or not verified.get("valid")
                or plan.get("source_sha256")!=source_hash or plan.get("mode")!="new_drawing"):
            raise ValueError("缺少当前图纸的独立 STEP 核验记录。")
        if not all((folder/name).is_file() for name in ("frame.step","mesh.json","parameters.json","parametric.FCStd")):
            raise ValueError("当前会话的模型文件不完整。")
        if local and digest(folder/"frame.step")!=verified.get("step_sha256"):
            raise ValueError("当前 STEP 与核验记录不一致。")
        decision=plan.get("model_decision",{})
        submitted=decision.get("provenance")=="model_submitted"
        if local and submitted:
            raise ValueError("本机对照的结果来源不符。")
        if not local and (not submitted or not isinstance(decision.get("topology_reasoning"),str)
                          or not decision["topology_reasoning"].strip()
                          or not isinstance(decision.get("unknowns"),list)
                          or not all(isinstance(s,str) for s in decision["unknowns"])):
            raise ValueError("当前模型缺少 助手提交的连接判断与待确认项。")
        if not local:
            identity=Workbench.online_file_identity(report,folder,source_hash)
            if (result.get("provenance")!="model_submitted" or result.get("source_sha256")!=identity["source_sha256"]
                    or result.get("plan_sha256")!=identity["plan_sha256"]
                    or result["verified"].get("step_sha256")!=identity["step_sha256"]):
                raise ValueError("工具回执中的原图、建模方案或 STEP 标识与实际文件不一致。")
            return identity

    def send(self,local=False,standard=False):
        chat=self.selected_chat()
        resume=self.recoverable_plan(chat) if standard and not local else None
        images=list(self.pending_images()) if not local else []
        user=("使用本机自动工具生成对照模型并核验 STEP。" if local else
              "继续上次中断的建模。打开这张原图在本会话保存的当前方案，复查图元、未决候选和上次实测，按图修订，生成可编辑模型并重新打开最终 STEP 核验。" if resume else
              NEW_DRAWING_PROMPT if standard else self.input.get("1.0","end-1c").strip())
        if not user and images: user="请分析随消息附上的图片。"
        if not user or not chat or self.request is not None: return
        if not self.finish_edit(True): return
        mid=self.active or "@assistant";pid=self.pid
        known=mid in self.models
        fresh=mid in self.unknown
        draft_id=chat["id"]
        if local and known: return
        if fresh:
            agent="local" if local else self.engine
            used=chat["messages"] or chat.get("frame_harness_session") or chat.get("has_model")
            if used and (chat.get("drawing_agent")!=agent or (standard and not resume)):
                self.new_chat()
                chat=self.selected_chat()
            chat.update(drawing_mode="new_drawing",drawing_agent=agent)
            workflow=drawing_workflow_for_chat(chat,standard=standard)
            if workflow:
                chat["detail_workflow"]=workflow
        if not local:
            chat["engine"]=self.engine
            status=self.connection_status()
            if not status["ready"]:
                if not fresh:
                    self.settings();return
                reason="在线请求失败。"+(status.get("detail") or status.get("label") or "请检查连接设置。")
                chat["messages"].extend([{"role":"user","content":user},{"role":"error","content":reason}])
                chat.setdefault("has_model",False)
                chat["last_new_error"]=reason
                if len(chat["messages"])==2: chat["title"]="在线 · "+user[:15]
                self.refresh_chats(self.convos.curselection()[0]);self.persist()
                return
        token=chat["id"];stop=threading.Event()
        sources=self.assets.get(mid,[]) if known else [Path(self.unknown[mid]["path"])] if fresh else []
        source=next((p for p in sources if p.is_file()),None)
        if source is None and (fresh or known):
            messagebox.showinfo("当前图纸","未找到源图纸，请重新导入对应的 DWG 或 DXF。",parent=self.window)
            return
        result_dir=self.chat_output(pid,token)
        if not self.result_ready(result_dir): return
        context={"source":str(source) if source else None,"model_id":mid if known else None,"output_dir":str(result_dir)}
        if images:
            try: context["images"]=[image_payload(self.home,img) for img in images]
            except ValueError as exc:
                messagebox.showerror("图片",str(exc),parent=self.window);return
        editor_params={}
        if known:
            baseline=self.output(mid,pid)
            if self.tabs.select()==str(self.live.page):
                editor_params=dict(self.live.page.parameters)
                baseline=self.live.revision((pid,mid)) or baseline
            else:
                editor_params=dict(self.params_for(mid))
            params=dict(editor_params)
            if chat.get("has_model") and "editor_params" in chat:
                previous=read(result_dir/"parameters.json",{})
                for name,value in editor_params.items():
                    if chat["editor_params"].get(name)==value and name in previous:
                        params[name]=previous[name]
            context.update(parameters=params,baseline_dir=baseline,decoded=self.decoded_path())
        elif fresh:
            context["mode"]="new_drawing"
            if workflow:
                context["detail_workflow"]=workflow
        source_hash=self.unknown[mid].get("source_sha256") if fresh else None
        if fresh:
            from frame_units import confirmation_from_messages
            actual_sha=digest(source)
            if source_hash and source_hash!=actual_sha:
                messagebox.showerror("当前图纸","原图内容已变化，请重新导入后建模。",parent=self.window)
                return
            asset=self.unknown[mid]
            from frame_confirmed_dimensions import bound_dimensions, explicit_dimensions
            sizes=bound_dimensions(asset.get("confirmed_dimensions"),actual_sha)
            sizes.update(explicit_dimensions(user))
            if sizes:
                asset["confirmed_dimensions"]={"source_sha256":actual_sha,"values_mm":sizes}
                context["confirmed_dimensions"]=asset["confirmed_dimensions"]
            confirmed=confirmation_from_messages([{"role":"user","content":user}],actual_sha)
            if not confirmed:
                stored=asset.get("confirmed_drawing_units") or {}
                if stored.get("source_sha256")==actual_sha:
                    confirmed=stored
                elif source_hash==actual_sha:
                    for prior in [chat,*reversed(self.state["chats"].get(mid,[]))]:
                        confirmed=confirmation_from_messages(prior.get("messages",[]),actual_sha)
                        if confirmed:
                            break
            if confirmed:
                asset["confirmed_drawing_units"]=confirmed
                context["confirmed_drawing_units"]=confirmed
        directory=result_dir.parent
        binding=chat.get("frame_harness_session")
        history=[m for m in chat["messages"] if m["role"] in ("assistant","user")]
        prompt=("当前项目："+self.state["name"]+"\n" if known else "从当前原图独立识别车架。\n" if fresh else "项目助手会话。\n")
        if source: prompt+="选中图纸："+source.name+"\n"
        if history and not binding:
            prompt+="本会话此前的消息\n"+json.dumps(history[-24:],ensure_ascii=False)+"\n"
        if context.get("confirmed_drawing_units"):
            unit=context["confirmed_drawing_units"]["unit"]
            prompt+=f"该原图的全图单位已由用户明确确认为 {unit}，工作台已把确认交给测量工具。沿用此确认继续原建模任务。\n"
        if context.get("confirmed_dimensions"):
            prompt+="本图用户指定尺寸（mm）："+json.dumps(sizes,ensure_ascii=False)+"。请省略这些字段的图元引用，工具会单列用户来源。\n"
        prompt+="用户请求\n"+user
        message={"role":"user","content":user}
        if images:
            message["images"]=images
            self.image_drafts.pop(draft_id,None)
        chat["messages"].append(message)
        if len(chat["messages"])==1:
            prefix="" if known else "本机对照 · " if local else "在线 · "
            chat["title"]=prefix+user[:15]
        chat.pop("last_new_error",None)
        chat.pop("last_new_notice",None)
        index=self.convos.curselection()[0]
        if not local and not standard: self.input.delete("1.0","end")
        settings,key=dict(self.config),self.session_keys.get(self.engine,"")
        receipts={}
        previous_build=chat.get("new_build_identity")
        previous_verified=chat.get("has_model") and chat.get("new_verified_identity")
        def post(kind,payload):
            if fresh and kind in ("workflow","built","verified"):
                remember_receipt(receipts,kind,payload)
                if kind!="workflow":
                    return
            if kind=="built":
                payload=(payload,editor_params)
            self.events.put((kind,task.event_key,payload))
        def run():
            try:
                if local:
                    from frame_new_tools import run_new_drawing
                    answer=run_new_drawing(context,post,stop)
                else:
                    answer=harness_turn(prompt,directory,binding,settings,key,post,stop,context=context)
                if fresh:
                    actual_source=digest(source)
                    if source_hash and actual_source!=source_hash: raise ValueError("导入后的原图已发生变化。")
                    build=receipts.get("built")
                    verify=receipts.get("verified")
                    if build is not None:
                        identity=self.check_new_receipt(build,result_dir,actual_source,local)
                        if not local:
                            post("new_build_identity",identity)
                    else:
                        identity=previous_build
                    if local:
                        if build is None: raise ValueError("本机工具未返回构建回执。")
                        if not stop.is_set(): self.events.put(("built",task.event_key,(build,editor_params)))
                    elif verify is not None:
                        checked=self.check_new_receipt(verify,result_dir,actual_source,False)
                        if not identity or checked!=identity:
                            raise ValueError("本会话缺少与本次核验对应的构建回执。")
                        if not stop.is_set():
                            post("new_verified_identity",checked)
                            self.events.put(("built",task.event_key,(verify,editor_params)))
                    elif build is not None:
                        post("model_notice","已收到构建回执，等待助手重新打开 STEP 核验同一方案。")
                    elif standard or not previous_verified:
                        post("model_notice","本轮未生成可预览或导出的已核验模型。可以在本会话继续向助手提问。")
                    else:
                        post("model_notice","本轮没有新的模型回执。当前预览为上次核验的模型。")
                post("reply",("local" if local else "assistant",answer))
            except Exception as exc:
                msg=str(exc)
                if key: msg=msg.replace(key,"[已隐藏]")
                if fresh: msg=("本机对照建模失败。" if local else "在线请求失败。")+msg
                post("reply",("error",msg))
        task=Workbench.enqueue_task(self,(pid,mid,token),run,
                                    label=source.name if source else chat['title'],stop=stop)
        self.refresh_chats(index);self.persist()
        Workbench.launch_tasks(self)

    def stop(self):
        key=self.current_task_key()
        if key:self.stop_task(key)

    def stop_task(self,key):
        task=self._task_manager.cancel(key)
        if task is None:return
        if task.state=='cancelled':
            pid,mid,token=task.key
            chat=next((c for c in self.projects[pid]['chats'].get(mid,[]) if c['id']==token),None)
            if chat:chat['messages'].append({'role':'error','content':'已取消排队，未启动建模。'})
            self.persist();self.launch_tasks()
        self.refresh_task_view();self.on_chat()

    def handle(self,kind,where,payload):
        if kind=="projection_done":
            task=self._task_manager.event_task(where)
            if task is None:return
            visible=self.current_task_key()==task.key
            stopped=task.stop.is_set()
            detail='本地回投检查已停止。' if stopped else '回投检查失败：'+payload if payload else '已完成原图回投检查。'
            self._task_manager.finish(where,'cancelled' if stopped else 'failed' if payload else 'finished',detail)
            self.launch_tasks()
            if visible:
                self.new_readout_stamp=None;self.on_chat();self.status.set(detail)
                if not stopped and not payload and self.projection_sheet:self.open_projection()
            return
        if kind=="drawing_preview":
            self.preview_tasks.discard(where)
            if payload is not None:
                self.preview_results[where]=payload
            if self.preview_key==where and where[:2]==(self.pid,self.active):
                self.refresh_source_sheets(self.unknown[self.active])
            return
        if kind=="import":
            self.on_import(payload,where);return
        if kind=="notice":
            self.status.set(payload);return
        if kind=="build":
            pid,mid=where; self.jobs.discard(where)
            ok,detail=payload
            self.log(mid,("已生成 STEP 和三维网格" if ok else "重建失败")+"\n"+detail.strip()[-2500:],pid)
            self.persist()
            if mid==self.active and pid==self.pid: self.refresh_model()
            return
        task=self._task_manager.event_task(where)
        if task is None:return
        pid,mid,token=task.key
        chat=next((c for c in self.projects[pid]["chats"].get(mid,[]) if c["id"]==token),None)
        if not chat:return
        if kind in ('task_crash','task_finished'):
            chat['messages'].append({'role':'error','content':'任务意外结束，未收到完成回执。可在本会话继续。'})
            self._task_manager.finish(where,'cancelled' if task.stop.is_set() else 'failed','未收到完成回执')
            self.persist();self.launch_tasks()
            if self.current_task_key()==task.key:self.on_chat()
            return
        if kind=="bind":
            chat["frame_harness_session"]=payload;self.persist();return
        if kind=="new_build_identity":
            chat.update(new_build_identity=payload,has_model=False)
            chat.pop("new_verified_identity",None)
            chat.pop("workflow_summary",None)
            self.persist();return
        if kind=="new_verified_identity":
            chat["new_verified_identity"]=payload
            self.persist();return
        if kind=="workflow":
            counts=payload.get("counts",{})
            task.status=(f"正在核对图纸 · 已审 {counts.get('reviewed_sources',0)}/{counts.get('required_sources',0)} 条图证"
                         f" · 待判 {counts.get('pending',0)} 项")
            if self.current_task_key()==task.key and not task.stop.is_set():
                self.chat_info.configure(text=public_text(task.status))
            self.refresh_task_view()
            return
        if kind=="progress":
            task.status=str(payload)
            if self.current_task_key()==task.key and not task.stop.is_set():
                self.chat_info.configure(text=public_text(task.status))
            self.refresh_task_view()
            return
        if kind=="build_step":
            step=payload.get("step") or {}
            title=step.get("title") or "正在建模"
            detail=step.get("detail") or ""
            idx=step.get("index",0)
            task.status=f"实时建模 · 第 {idx} 步：{title}"
            if self.current_task_key()==task.key and not task.stop.is_set():
                self.stop_step_playback()
                self._step_live=True
                try:
                    self.viewer.load(payload,"",preserve_camera=bool(self.viewer.names))
                    active=step.get("active_part") or ""
                    self.viewer.selected=self.viewer.names.index(active) if active in self.viewer.names else -1
                    self.viewer.schedule()
                    self.part["values"]=["全部部件"]+self.viewer.names
                    self.part.current(0)
                    self.step_count_lbl.configure(text=f"实时 · 步骤 {idx}")
                    self.step_caption.configure(text=f"⚡ 实时建模中 · 第 {idx} 步：{title}"+(f" — {detail}" if detail and detail!=title else ""))
                    self.view_info.configure(text=f"实时构建中（已生成 {len(self.viewer.names)} 个部件）    ·    左键旋转  ·  滚轮缩放  ·  右键平移")
                except (OSError,KeyError,ValueError):
                    pass
                self.chat_info.configure(text=public_text(task.status))
            self.refresh_task_view()
            return
        if kind=="activity":
            chat["messages"].append({"role":"tool","content":str(payload)})
            task.status=str(payload)
        elif kind=="model_notice":
            chat["last_new_notice"]=payload
            chat["messages"].append({"role":"tool","content":payload})
        elif kind=="built":
            result,editor_params=payload
            if result.get("ok") is False: return
            chat.update(has_model=True,editor_params=editor_params)
            checked=result.get("verified",{})
            message="已生成 STEP、可编辑 FreeCAD 模型和核验报告。"
            workflow = result.get("workflow") or {}
            identity = chat.get("new_verified_identity")
            if (workflow.get("stage")=="verified" and identity
                    and workflow.get("source_sha256")==identity.get("source_sha256")
                    and workflow.get("plan_sha256")==identity.get("plan_sha256")
                    and checked.get("step_sha256")==identity.get("step_sha256")):
                counts = workflow["counts"]
                title = "已回读，仍有待核项" if workflow["status"]=="partial" else "已回读本次可核项目"
                caption = f"{title} · 图证已审 {counts['reviewed_sources']}/{counts['required_sources']}"
                if workflow.get("unreviewed_assumptions"):
                    caption += f" · {len(workflow['unreviewed_assumptions'])} 项近似待审"
                if checked.get("connected") is False:
                    caption += f" · 装配未连通（{len(checked.get('connected_sets',[]))} 组）"
                chat["workflow_summary"] = {"identity":dict(identity), "caption":caption}
                message += "\n" + caption + "。"
            if checked.get("valid"):
                measurements=[]
                for item in checked.get("parameter_checks",[]):
                    field=item.get("field")
                    if field in ("head_length","头管长度"): label="头管长度"
                    elif field in ("rear_spacing","dropout_spacing","dropout_gap","后叉开档"): label="后叉净开档"
                    else: continue
                    measurements.append(f'{label} {item["measured"]:g} mm')
                message+=f'\nSTEP 独立回读得到 {checked["solid_count"]} 个有效实体。'+"，".join(measurements)
            if result.get("detail_audit") is not None:
                message+="\n"+self.source_coverage_caption(result["detail_audit"].get("source_coverage"))+"。"
                outline=result["detail_audit"].get("measured_outline")
                if outline:
                    message+=f"\n后叉片原图与 STEP 回投通过，外轮廓 {outline['outer_edges']} 段、内环 {outline['inner_loops']} 个。"+str(outline.get("finding") or "")
            chat["messages"].append({"role":"tool","content":message})
        elif kind=="reply":
            role,content=payload
            if task.stop.is_set(): role,content="error","本次请求已停止。"
            if role=="error" and chat.get("drawing_agent"):
                chat.setdefault("has_model",False)
                chat["last_new_error"]=content
            chat["messages"].append({"role":role,"content":content})
            if (role=="assistant" and chat.get("drawing_agent") in ("deepseek","kimi") and chat.get("has_model")
                    and chat.get("new_verified_identity") and chat.get("new_verified_identity")==chat.get("new_build_identity")):
                try:
                    write(self.chat_output(pid,token).parent/"verified_chat.json",{"drawing":mid,"chat":chat})
                except OSError as exc:
                    self.log(mid,"未能保存此会话的独立索引："+str(exc),pid)
            self._task_manager.finish(where,'cancelled' if task.stop.is_set() else 'failed' if role=='error' else 'finished',
                                      '已停止' if task.stop.is_set() else '请求失败' if role=='error' else '已完成，请查看该会话结果')
            self.launch_tasks()
        else: return
        self.persist()
        self.refresh_task_view()
        if self.current_task_key()==task.key:
            self.on_chat()

    def pump(self):
        try:
            while True: self.handle(*self.events.get_nowait())
        except queue.Empty: pass
        finally:
            if not self.closed: self.window.after(75,self.pump)

    def close(self):
        if self.closing:return
        self.closing=True
        self.stop_step_playback()
        self._task_manager.cancel_all()
        self.live.close()
        self.window.withdraw()
        if self.task_window is not None and self.task_window.winfo_exists():self.task_window.withdraw()
        deadline=time.monotonic()+5
        def finish():
            # Let each worker cancel its own Harness/CAD child before Python exits.
            if self._task_manager.active and time.monotonic()<deadline:
                self.window.after(80,finish);return
            self.closed=True;self.persist();self.window.destroy()
        finish()


if __name__=="__main__":
    from frame_view import enable_native_dpi
    enable_native_dpi()
    root=tk.Tk()
    app=Workbench(root)
    root.mainloop()
