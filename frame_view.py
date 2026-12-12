"""Native-resolution VTK/OpenGL viewport for the frame workbench.

The Win32 child only paints. Its Tk parent receives mouse input through
Tk's own event loop, including mouse capture while dragging.
"""
import math
import os
import sys
import tkinter as tk

import numpy as np

try:
    import vtkmodules.vtkRenderingOpenGL2
    from vtkmodules.util.numpy_support import numpy_to_vtk, numpy_to_vtkIdTypeArray, vtk_to_numpy
    from vtkmodules.vtkCommonCore import vtkPoints, vtkIdTypeArray
    from vtkmodules.vtkCommonDataModel import vtkCellArray, vtkLine, vtkPolyData
    from vtkmodules.vtkFiltersCore import vtkPolyDataNormals, vtkTriangleMeshPointNormals
    from vtkmodules.vtkRenderingAnnotation import vtkAxesActor
    from vtkmodules.vtkRenderingCore import (vtkActor, vtkBillboardTextActor3D, vtkLightKit,
                                              vtkPolyDataMapper, vtkRenderer, vtkRenderWindow)
    import vtkmodules.vtkRenderingFreeType
    _import_error = ""
except (ImportError, OSError) as error:
    _import_error = str(error)


def _cad_font_file():
    for candidate in (r"C:\Windows\Fonts\msyh.ttc", r"C:\Windows\Fonts\simhei.ttf", r"C:\Windows\Fonts\arial.ttf"):
        if os.path.isfile(candidate):
            return candidate
    return ""


_ORIENTATIONS = {"轴测": (.40,.27), "侧视": (0.,0.), "俯视": (0.,math.pi/2), "正视": (math.pi/2,0.)}
_PALETTE = [(.18,.43,.55), (.22,.49,.59), (.18,.40,.53), (.25,.50,.56)]
_NEUTRAL = (.36,.44,.48)


def enable_native_dpi():
    """Request physical-pixel Tk and WGL surfaces before creating the first Tk window."""
    if sys.platform != "win32":
        return
    import ctypes
    user32 = ctypes.windll.user32
    try:
        # Per-monitor V2 also re-scales native input coordinates on mixed-DPI desktops.
        user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except AttributeError:
        user32.SetProcessDPIAware()


def _color(name, index):
    name = name.lower()
    if any(word in name for word in ("shock","spring","coil","避震","减震","弹簧")):
        return (.78,.40,.18)
    if any(word in name for word in ("drop","brake","clamp","bridge","尾片","刹车","夹","桥")):
        return _NEUTRAL
    return _PALETTE[index % len(_PALETTE)]


class FrameView(tk.Frame):
    def __init__(self, parent):
        super().__init__(parent, width=260, height=170, bg="#edf2f5", highlightthickness=0)
        self.names = []
        self.selected = -1
        self._applied_selection = None
        self._parts = []
        self._name_indices = {}
        self._dim_data = []
        self._dim_actors = []
        self.show_dimensions = False
        self._font_file = _cad_font_file()
        self.message = "选择车型后可查看三维模型"
        self._status = tk.Label(self, bg="#edf2f5", fg="#526a7a", justify="center",
                                wraplength=360, font=("Microsoft YaHei UI",10))
        self._native = tk.Frame(self, bg="#edf2f5", borderwidth=0, highlightthickness=0)
        self._native.place(relx=0,rely=0,relwidth=1,relheight=1)
        self.render_window = self.renderer = None
        self._marker = self._light = None
        self._job = None
        self._ready = self._closing = False
        self._bounds = None
        self._focus = np.zeros(3)
        self._yaw,self._pitch = _ORIENTATIONS["轴测"]
        self._scale = None
        self._distance = 1.
        self._mouse = None
        self._fit_requested = False
        self._auto_fit = True
        self._previous_size = (0,0)
        self._backend_error = _import_error
        for button, mode in ((1, "rotate"), (2, "pan"), (3, "pan")):
            self._native.bind(f"<ButtonPress-{button}>",
                              lambda event, m=mode: self._start_mouse(m, event))
            self._native.bind(f"<ButtonRelease-{button}>", self._end_mouse)
        self._native.bind("<Motion>", self._move_mouse)
        self._native.bind("<Double-Button-1>", self._reset_mouse)
        self._native.bind("<MouseWheel>", self._wheel)
        self._native.bind("<Unmap>", self._end_mouse)
        self.bind("<Map>", lambda _: self.schedule())
        self._native.bind("<Configure>", lambda _: self.schedule())
        self.bind("<Destroy>", self._destroyed, add="+")
        self._set_status()

    def _set_status(self):
        if self._backend_error:
            msg = "三维视图未能启动。请使用包含 VTK / OpenGL 的 FreeCAD 运行环境。\n" + self._backend_error
        elif not self._parts:
            msg = self.message
        else:
            self._status.place_forget()
            return
        self._status.configure(text=msg)
        self._status.place(relx=.5,rely=.5,anchor="center")
        self._status.lift()

    def _initialize(self):
        rw = vtkRenderWindow()
        self.render_window = rw
        rw.SetMultiSamples(4)
        rw.SetNumberOfLayers(2)
        rw.SetWindowName("Frame Workbench Viewport")
        self.renderer = vtkRenderer()
        self.renderer.SetBackground(.90,.935,.956)
        self.renderer.SetBackground2(.977,.983,.985)
        self.renderer.GradientBackgroundOn()
        # Keep window multisampling. FXAA with MSAA can black out the main layer on Windows.
        self.renderer.SetUseFXAA(False)
        self.renderer.AutomaticLightCreationOff()
        rw.AddRenderer(self.renderer)
        self._light = vtkLightKit()
        self._light.SetKeyLightIntensity(.78)
        self._light.SetKeyToFillRatio(2.6)
        self._light.AddLightsToRenderer(self.renderer)
        self.renderer.GetActiveCamera().ParallelProjectionOn()
        self._marker = vtkRenderer()
        self._marker.SetLayer(1)
        self._marker.InteractiveOff()
        self._marker.SetViewport(0.,0.,.12,.16)
        self._marker.SetActiveCamera(self.renderer.GetActiveCamera().NewInstance())
        axis = vtkAxesActor()
        axis.SetTotalLength(1.,1.,1.)
        axis.SetShaftTypeToCylinder()
        for caption in (axis.GetXAxisCaptionActor2D(),axis.GetYAxisCaptionActor2D(),axis.GetZAxisCaptionActor2D()):
            text = caption.GetCaptionTextProperty()
            text.SetColor(.19,.27,.32)
            text.ShadowOff()
            text.ItalicOff()
        self._marker.AddActor(axis)
        rw.AddRenderer(self._marker)
        w,h = self._native.winfo_width(),self._native.winfo_height()
        if sys.platform != "win32":
            raise RuntimeError("当前桌面嵌入版需要 Windows。")
        rw.SetParentInfo(str(self._native.winfo_id()))
        rw.SetPosition(0,0)
        rw.SetSize(w,h)
        for item in self._parts:
            self.renderer.AddActor(item["actor"])
        for actor in self._dim_actors:
            self.renderer.AddActor(actor)
            actor.SetVisibility(bool(self.show_dimensions))
        rw.Initialize()
        self._route_input_to_host()
        if not rw.SupportsOpenGL():
            raise RuntimeError(rw.GetOpenGLSupportMessage() or "当前显卡驱动无法创建 OpenGL 渲染上下文")
        # Windows composites the viewport. Do not block the Tk thread on every display refresh.
        rw.MakeCurrent()
        rw.SetSwapControl(0)
        self._previous_size = (w,h)
        self._ready = True
        self._fit_requested = self._scale is None

    def _route_input_to_host(self):
        # A disabled Win32 child still paints, and Windows routes its mouse
        # input to the enabled parent. Never call Tk from a VTK WndProc.
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.GetWindow.argtypes = (wintypes.HWND, wintypes.UINT)
        user32.GetWindow.restype = wintypes.HWND
        user32.EnableWindow.argtypes = (wintypes.HWND, wintypes.BOOL)
        user32.IsWindowEnabled.argtypes = (wintypes.HWND,)
        child = user32.GetWindow(self._native.winfo_id(), 5)  # GW_CHILD, the sole WGL surface.
        if not child:
            raise RuntimeError("无法连接三维视口的鼠标输入。")
        user32.EnableWindow(child, False)
        if user32.IsWindowEnabled(child):
            raise RuntimeError("无法将三维视口的鼠标输入交给工作台。")

    def _start_mouse(self, mode, event):
        self._mouse = (mode, (event.x, event.y))

    def _reset_mouse(self, event):
        self.set_view("轴测")
        self._start_mouse("rotate", event)

    def _end_mouse(self, *_):
        self._mouse = None

    def _move_mouse(self, event):
        if self._mouse is None or self._bounds is None:
            return
        mode,old = self._mouse
        self._auto_fit = False
        pos = (event.x, event.y)
        dx,dy = pos[0]-old[0],old[1]-pos[1]
        self._mouse = mode,pos
        if mode == "rotate":
            self._yaw -= dx*.008
            self._pitch = max(-math.pi/2,min(math.pi/2,self._pitch-dy*.008))
        elif self._scale is not None:
            right,up,_ = self._axes()
            self._focus -= (dx*right+dy*up)*(2*self._scale/max(1,self.render_window.GetSize()[1]))
        self.schedule()

    def _wheel(self, event):
        if event.delta:
            self._zoom((1 / 1.14) ** (event.delta / 120))

    def _zoom(self, factor):
        if self._scale is None or self._bounds is None:
            return
        self._auto_fit = False
        diameter = self._distance/3
        self._scale = min(diameter*10,max(diameter*.002,self._scale*factor))
        self.schedule()

    def _axes(self):
        c,s = math.cos(self._yaw),math.sin(self._yaw)
        cp,sp = math.cos(self._pitch),math.sin(self._pitch)
        return np.array((c,s,0.)),np.array((-s*sp,c*sp,cp)),np.array((s*cp,-c*cp,sp))

    def _fit(self):
        if self._bounds is None:
            return
        right,up,_ = self._axes()
        lo,hi = self._bounds
        self._focus = (lo+hi)/2.
        span = hi-lo
        w,h = self.render_window.GetSize()
        self._distance = max(5.,float(np.linalg.norm(span))*3)
        self._scale = max(float(np.abs(right)@span)*h/max(w,1),float(np.abs(up)@span),1.)*.54
        self._fit_requested = False

    def _set_camera(self):
        if self._bounds is None:
            return
        if self._fit_requested or self._scale is None:
            self._fit()
        _,up,eye = self._axes()
        camera = self.renderer.GetActiveCamera()
        camera.SetPosition(*(self._focus+eye*self._distance))
        camera.SetFocalPoint(*self._focus)
        camera.SetViewUp(*up)
        camera.SetParallelScale(self._scale)
        self.renderer.ResetCameraClippingRange()
        cam2=self._marker.GetActiveCamera()
        cam2.SetPosition(*(eye*4))
        cam2.SetFocalPoint(0,0,0)
        cam2.SetViewUp(*up)
        cam2.ParallelProjectionOn()
        cam2.SetParallelScale(1.35)
        self._marker.ResetCameraClippingRange()

    def _clear_dim_actors(self):
        if self.renderer:
            for actor in self._dim_actors:
                self.renderer.RemoveActor(actor)
        self._dim_actors = []

    def _build_dim_actors(self):
        self._clear_dim_actors()
        if self._backend_error or not self._dim_data:
            return
        from collections import defaultdict
        by_color = defaultdict(list)
        text_actors = []

        def add_arrow(seg_list, tip, back_dir, perp_dir, size=7.5, width=2.5):
            p = np.asarray(tip, dtype=float)
            b = np.asarray(back_dir, dtype=float)
            n = np.asarray(perp_dir, dtype=float)
            base = p + b * size
            seg_list.append((p, base + n * width))
            seg_list.append((p, base - n * width))

        try:
            dpi_scale = max(1.0, float(self.winfo_fpixels("1i")) / 96.0)
        except Exception:
            dpi_scale = 1.0
        font_px = max(18, min(30, int(round(18 * dpi_scale))))

        for item in self._dim_data:
            col = tuple(item.get("color") or (0.11, 0.36, 0.66))
            segs = by_color[col]
            kind = item.get("kind")
            if kind == "linear":
                p1 = np.asarray(item["p1"], dtype=float)
                p2 = np.asarray(item["p2"], dtype=float)
                q1 = np.asarray(item["q1"], dtype=float)
                q2 = np.asarray(item["q2"], dtype=float)
                # Extension lines with slight CAD gap & overshoot
                for a, b in ((p1, q1), (p2, q2)):
                    v = b - a
                    L = float(np.linalg.norm(v))
                    if L > 2.0:
                        u = v / L
                        segs.append((a + u * min(2.0, L * 0.15), b + u * 3.0))
                # Dimension line + arrowheads
                dv = q2 - q1
                dL = float(np.linalg.norm(dv))
                if dL > 1e-3:
                    segs.append((q1, q2))
                    u = dv / dL
                    # Perpendicular in XZ plane (or Z if dimension is along Y)
                    if abs(u[1]) > 0.7:
                        perp = np.array([0.0, 0.0, 1.0])
                    else:
                        perp = np.array([-u[2], 0.0, u[0]])
                    n_len = float(np.linalg.norm(perp))
                    if n_len > 1e-6:
                        perp = perp / n_len
                        arr = min(8.0, max(3.2, dL * 0.18))
                        add_arrow(segs, q1, u, perp, size=arr, width=arr * 0.34)
                        add_arrow(segs, q2, -u, perp, size=arr, width=arr * 0.34)
            elif kind == "leader":
                p1 = np.asarray(item["p1"], dtype=float)
                tp = np.asarray(item["text_pos"], dtype=float)
                dv = tp - p1
                dL = float(np.linalg.norm(dv))
                if dL > 1e-3:
                    segs.append((p1, tp))
                    u = dv / dL
                    ref = np.array([0.0, 0.0, 1.0]) if abs(u[2]) < 0.85 else np.array([1.0, 0.0, 0.0])
                    perp = np.cross(u, ref)
                    n_len = float(np.linalg.norm(perp))
                    if n_len > 1e-6:
                        perp = perp / n_len
                        arr = min(7.5, max(3.0, dL * 0.24))
                        add_arrow(segs, p1, u, perp, size=arr, width=arr * 0.34)

            label_text = str(item.get("text") or "").strip()
            tpos = item.get("text_pos")
            if label_text and tpos:
                ta = vtkBillboardTextActor3D()
                ta.SetInput(label_text)
                ta.SetPosition(float(tpos[0]), float(tpos[1]), float(tpos[2]))
                tp = ta.GetTextProperty()
                if self._font_file:
                    tp.SetFontFamily(4)  # VTK_FONT_FILE
                    tp.SetFontFile(self._font_file)
                tp.SetFontSize(font_px)
                tp.SetBold(True)
                tp.SetColor(*col)
                tp.SetJustificationToCentered()
                tp.SetVerticalJustificationToCentered()
                tp.SetBackgroundColor(0.985, 0.992, 1.0)
                tp.SetBackgroundOpacity(0.88)
                tp.FrameOn()
                tp.SetFrameColor(*col)
                tp.SetFrameWidth(1)
                ta.SetVisibility(bool(self.show_dimensions))
                text_actors.append(ta)

        line_actors = []
        for col, segs in by_color.items():
            if not segs:
                continue
            pts = vtkPoints()
            lines = vtkCellArray()
            for a, b in segs:
                i0 = pts.InsertNextPoint(float(a[0]), float(a[1]), float(a[2]))
                i1 = pts.InsertNextPoint(float(b[0]), float(b[1]), float(b[2]))
                ln = vtkLine()
                ln.GetPointIds().SetId(0, i0)
                ln.GetPointIds().SetId(1, i1)
                lines.InsertNextCell(ln)
            poly = vtkPolyData()
            poly.SetPoints(pts)
            poly.SetLines(lines)
            mapper = vtkPolyDataMapper()
            mapper.SetInputData(poly)
            actor = vtkActor()
            actor.SetMapper(mapper)
            prop = actor.GetProperty()
            prop.SetColor(*col)
            prop.SetLineWidth(2.2)
            prop.SetLighting(False)
            actor.SetVisibility(bool(self.show_dimensions))
            line_actors.append(actor)

        self._dim_actors = line_actors + text_actors
        if self.renderer:
            for actor in self._dim_actors:
                self.renderer.AddActor(actor)

    def set_dimensions(self, dimensions):
        self._dim_data = list(dimensions or ())
        if self.show_dimensions:
            self._build_dim_actors()
        else:
            self._clear_dim_actors()
        self.schedule()

    def set_show_dimensions(self, visible):
        flag = bool(visible)
        self.show_dimensions = flag
        if flag and not self._dim_actors and self._dim_data:
            self._build_dim_actors()
        for actor in self._dim_actors:
            actor.SetVisibility(flag)
        self.schedule()

    def set_view(self, orientation):
        self._yaw,self._pitch = _ORIENTATIONS[orientation]
        self._fit_requested = True
        self._auto_fit = True
        self.schedule()

    def load(self, data, message="", preserve_camera=False):
        prepared=[]
        self.message=message
        for i,part in enumerate((data or {}).get("parts",())):
            name=str(part.get("name","部件"))
            v=np.array(part["vertices"],dtype=np.float32,order="C",copy=True)
            f=np.ascontiguousarray(part["faces"],dtype=np.int64)
            if not (v.ndim==2 and v.shape[1]==3 and f.ndim==2 and f.shape[1]==3):
                raise ValueError("三维网格格式无效")
            if not len(v) or not len(f) or not np.isfinite(v).all() or f.min()<0 or f.max()>=len(v):
                raise ValueError("三维网格坐标或面索引无效")
            if not self._backend_error:
                prepared.append(self._actor(name,i,v,f))
        if self.renderer:
            for part in self._parts:
                self.renderer.RemoveActor(part["actor"])
            for part in prepared:
                self.renderer.AddActor(part["actor"])
        self._parts=prepared
        self.names=[p["name"] for p in prepared]
        self._name_indices={n:i for i,n in enumerate(self.names)}
        self.selected=-1
        self._applied_selection=None
        if prepared:
            self._bounds=(np.min([p["coords"].min(axis=0) for p in prepared],axis=0),
                          np.max([p["coords"].max(axis=0) for p in prepared],axis=0))
        else:
            self._bounds=None
        if not preserve_camera or self._scale is None:
            self._yaw,self._pitch=_ORIENTATIONS["轴测"]
            self._fit_requested=True
            self._auto_fit=True
        self._set_status()
        self.schedule()

    def _actor(self,name,index,vertices,faces):
        points=vtkPoints()
        points.SetData(numpy_to_vtk(vertices,deep=False))
        cells=vtkCellArray()
        id_type=np.int64 if vtkIdTypeArray().GetDataTypeSize()==8 else np.int32
        offsets=np.arange(0,3*len(faces)+1,3,dtype=id_type)
        indices=np.ascontiguousarray(faces.reshape(-1),dtype=id_type)
        cells.SetData(numpy_to_vtkIdTypeArray(offsets,deep=True),numpy_to_vtkIdTypeArray(indices,deep=True))
        poly=vtkPolyData()
        poly.SetPoints(points)
        poly.SetPolys(cells)
        # Split sharp edges and resolve winding only when topology changes.
        # Preserve source point indices so a slider can update duplicated edge vertices.
        ref=numpy_to_vtkIdTypeArray(np.arange(len(vertices),dtype=id_type),deep=True)
        ref.SetName("FrameSourceIndex")
        poly.GetPointData().AddArray(ref)
        normals=vtkPolyDataNormals()
        normals.SetInputData(poly)
        normals.ComputePointNormalsOn()
        normals.ComputeCellNormalsOff()
        normals.SplittingOn()
        normals.SetFeatureAngle(43.)
        normals.ConsistencyOn()
        normals.Update()
        split=vtkPolyData()
        split.DeepCopy(normals.GetOutput())
        point_map=vtk_to_numpy(split.GetPointData().GetArray("FrameSourceIndex")).copy()
        split.GetPointData().RemoveArray("FrameSourceIndex")
        split.GetPointData().SetNormals(None)
        fast_normals=vtkTriangleMeshPointNormals()
        fast_normals.SetInputData(split)
        mapper=vtkPolyDataMapper()
        mapper.SetInputConnection(fast_normals.GetOutputPort())
        mapper.ScalarVisibilityOff()
        actor=vtkActor()
        actor.SetMapper(mapper)
        material=actor.GetProperty()
        material.SetInterpolationToPhong()
        material.SetAmbient(.14)
        material.SetDiffuse(.77)
        material.SetSpecular(.26)
        material.SetSpecularPower(32)
        base=_color(name,index)
        material.SetColor(*base)
        return {"name":name,"actor":actor,"coords":vertices,"points":split.GetPoints(),"poly":split,
                "split_coords":vtk_to_numpy(split.GetPoints().GetData()),"point_map":point_map,"color":base}

    def update_points(self, points):
        if self._backend_error:
            return
        if isinstance(points,dict):
            seq=[(self._parts[self._name_indices[k]],v) for k,v in points.items()]
        else:
            if len(points)!=len(self._parts):
                raise ValueError("变形预览的部件数量与网格不一致")
            seq=zip(self._parts,points)
        checked=[]
        for part,value in seq:
            arr=np.asarray(value,dtype=np.float32)
            if arr.shape!=part["coords"].shape or not np.isfinite(arr).all():
                raise ValueError("变形预览的顶点数量或坐标无效")
            if not np.array_equal(part["coords"],arr):
                checked.append((part,arr))
        for part,arr in checked:
            np.copyto(part["coords"],arr,casting="unsafe")
            np.take(arr,part["point_map"],axis=0,out=part["split_coords"])
            part["points"].GetData().Modified()
            part["points"].Modified()
            part["poly"].Modified()
        if checked:
            self._bounds=(np.min([p["coords"].min(axis=0) for p in self._parts],axis=0),
                          np.max([p["coords"].max(axis=0) for p in self._parts],axis=0))
        self.schedule()

    def schedule(self):
        if not self._closing and self._job is None:
            self._job=self.after(1,self.draw)

    def draw(self):
        if self._job is not None:
            self.after_cancel(self._job)
            self._job=None
        if self._closing or self._backend_error or not self.winfo_ismapped():
            return
        w,h=self._native.winfo_width(),self._native.winfo_height()
        if w<4 or h<4:
            return
        try:
            if not self._ready:
                if not self._parts:
                    return
                self._initialize()
            if (w,h)!=self._previous_size:
                self.render_window.SetSize(w,h)
                self._previous_size=(w,h)
                if self._auto_fit:
                    self._fit_requested=True
            if self._applied_selection!=self.selected:
                for i,p in enumerate(self._parts):
                    col=p["color"] if self.selected<0 else ((.90,.47,.16) if i==self.selected else (.54,.65,.70))
                    p["actor"].GetProperty().SetColor(*col)
                self._applied_selection=self.selected
            self._marker.SetDraw(bool(self._parts))
            self._set_camera()
            self.render_window.Render()
        except (RuntimeError,OSError,ValueError) as error:
            self._backend_error=str(error)
            self._release()
            self._set_status()

    def _release(self):
        if self.render_window:
            self.render_window.Finalize()
        self.render_window=self.renderer=self._marker=None
        self._mouse = None
        self._ready=False

    def _close(self):
        if self._closing:
            return
        self._closing=True
        if self._job is not None:
            self.after_cancel(self._job)
            self._job=None
        self._release()

    def destroy(self):
        # Release WGL while the hosting Tk child HWND is still alive.
        self._close()
        super().destroy()

    def _destroyed(self,event):
        if event.widget is self:
            self._close()


