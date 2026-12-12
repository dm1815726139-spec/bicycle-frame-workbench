## 新图建模工序

1. **定图。** 从 frame_evidence_cards 取当前原图的单位、视图、修改记录和优先证据。用同一套尺寸界点核对选用版次。unit_resolution 已确定比例时直接沿用。图头留空可由已放置块的单位与独立实测尺寸交叉判断，模型可直接读取原 DWG。
2. **定每根管。** 从管口向前逐段追中心线或双壁，记下两端实际止于何处、途中有无相切圆弧、两侧壁如何收口。端点落在另一条有限管身中段也是可能的接头。接头后若仍要延伸，需找到支持该段的轴线或成对轮廓。把毛坯管径、成形高度和横向宽度分别读数；横向尺寸查端视、截面或用料注记。按当前图证提交主体，收到几何冲突时只重查冲突区。
3. **逐件认领。** 用主体提交返回的 workflow 工作单核对改版增减、零件、数量、加工和安装位置。按 coverage / methods 分页读出对应图元，把每一项关联到拟建实体或写明已查位置、冲突与缺失的尺寸。重复安装件需核对个数。可用 build_scope=review_only 分批保存。为尽快完成有依据的几何，资料用尽时可用 build_scope=partial 生成带未决清单的草模。
4. **建模并实测。** 调用 build_frame，然后 verify_frame 重新打开同一 STEP。从真实实体检查接头、截面、孔及数量，逐条看 missing、mismatch 和未核项。有可定位的错漏就按图修订并重测，在单次任务内自主完成「建模→实测→修订→重建→复核」闭环，不要只交付一轮粗糙草模就停下等待用户追问。工具返回等待审阅时继续处理工作单。
5. **回投复查与变截面/细节补全。** 看 verify_frame 的 projection_review 和 detail_audit：
   - **变截面双壁优先**：当主梁/斜撑在原图中有弯曲或变截面双壁，或回投/反查提示 `source-section` 与等截面偏差时，查全每侧**连续相连的**真实外壁段（单侧管壁常由多段 LINE/ARC 拼接，不要漏掉端部延续段），通过 `submit_frame_plan` 的 `side_walls:{first:[...], second:[...]}` 构造变截面空心管。若内核提示端部延续未进入接收实体并给出邻接可见边，先核查并补全延续壁段，不要轻易退回已知超差的等截面近似。
   - **未覆盖闭合细节与已检附件主动补建**：
     - 对工作台已在 `optional_features` 中检出的真实物理附件（如 `fitting-*` 座口夹环、走线座，`bridge-*` 后叉桥管/连接板等），**除非有明确图证证明其为非实体标注符号（如引线箭头），否则默认纳入 `include_features` 或用更贴合原图的 `cad_programs` 构造**——禁止仅因缺少第二视图的横向厚度标注就把图上明确画出的夹环、走线座或耳板整件排除。
     - 核对 `inspect_frame_details(plan_sha256='current')` 返回的 `uncovered_closed_details` 与 `conformance.detail_obligations`。
     - **管件上的圆形默认按贯穿通孔建模**：核对 `inspect_frame_details(plan_sha256='current')` 返回的 `on_tube_through_holes`。凡落在管件轮廓上的圆形（且图纸未另以端视/剖视明确限定为盲孔或单壁孔时），**默认按贯穿该管件的通孔建模**，在 `cad_programs` 中通过 `replacements[管件名] = cad.through_hole(existing[管件名], (x, z), d)` 实际钻通（默认沿横向 Y 轴贯穿双壁），并在 `assumptions` 中注明“管上圆孔按贯穿通孔加工”。
     - **严禁穿模阻断空心管孔**：任何附着在空心头管、座管或五通上的夹环、卡箍、套筒或耳板，**绝对禁止**以 `y_offset_mm=0` 直接拉伸穿入空心管内部！包覆管件的结构应优先选用 `optional_features` 夹环，或在 `cad_programs` 中调用 `cad.wrap_collar(start, end, host_od, wall, ear_dir=..., ear_length=..., ear_height=..., ear_thickness=..., ear_bore=..., gap=...)` 绕管外壁同轴包覆；纯外贴耳板则应对称偏置到管壁外侧（`|y_offset_mm| >= R_tube + thickness/2`）。`verify_frame` 会对空心管内孔干涉执行强校验，穿模即判定不通过。
   - **禁止退化交付**：不得为消除单次报错而删除已验证成功的变截面或有效细节、退回旧草模。
   - 按 physical_markers 和投影差异回查原图，区分遮挡、简化画法与真实错件；可定位的修订后重新构建、重新回投同一处，比较前后实测。
6. **报告。** 区分模型中实测通过的细节、已建但只能暂估的细节、尚未生成的细节。对待核项说明位置、依据和对模型的影响。能先交付主体时自动推进，只在真正阻断建模且原图无法解答时提出具体问题。

## 高效读图与减少往返（目标 8 分钟内、18 步内完成）

- **单轮并行 + 批量句柄查询（严禁逐条慢查）**：
  - 读图阶段把同一区域或同类图元的 10～24 个句柄合并到一次 `inspect_drawing(handles=[...])` 中，并在同一轮并行调用多个只读工具，把读图探索压缩在 **4～6 轮内**，不要发十几次单句柄 `inspect_drawing`。
- **一次取全细节工作单**：
  - 调用一次 `inspect_frame_details(plan_sha256='current')` 已经同时返回全部 `source_coverage`（最多 32 条）、`methods_overview`、`optional_features`、`uncovered_closed_details` 和 `assumptions_to_review`，无需再额外分页调用 `coverage` 或 `methods(topic='overview')`；仅对 `methods_overview.drawing_candidates` 中非零且确有必要的 topic 再查一次即可。
- **最多 2 轮构建收口（但第 2 轮必须一次性补齐所有可建细节）**：
  - 第 1 轮 `submit_frame_choices` / `submit_frame_plan` 后直接填齐 `include_features`、`acknowledge_assumptions`、`evidence_review` 一次 `build_frame` + `verify_frame`；
  - 第 2 轮修订时，**务必把变截面 `side_walls`、`uncovered_closed_details` 中的包覆夹环/耳板（`cad.wrap_collar` 或对称外贴耳板）以及 `on_tube_through_holes` 中的管上贯穿通孔（`cad.through_hole`）全部合并在同一次 `submit_frame_plan` 中提交**，再做第 2 次 `build_frame` + `verify_frame` 收尾，不要只修变截面就忽略夹环与管上圆孔。

## 判图规则（任何图纸都适用，不需要用户逐轮提醒）

- **视图数量不等于零件数量。** 新增实体之前先说清它与已有构件的对应关系：若只是同一零件的另一视图，修订原构件，不要复制成一个额外零件，也不要用“互相碰到”证明装配正确。
- **双壁间距就是外径。** 两条等距、无孔的长壁线读成圆管的侧视轮廓，不按某个假定厚度拉伸成薄板。确需板材时要有剖面或端视支持，并在提交时用 reads_as 说明；工具会对与本图管料尺寸相符的等距带追问这一点。
- **纸面位置不是装配位置。** 独立局部视图在图纸上的平移和转角不代表真实间隙，装配位置要由孔轴、投影连线、对应边或尺寸关联到宿主。
- **一次失败只证明该构造有误。** 布尔、切除或回读失败不能当作图纸证据，也不能据此否定图中其余图元；重读图元、线型和关联视图后再判断。
- **第三维未标注时用最少假设。** 逐条写进 assumptions 并保留待核，不要因此整件不建，也不要为一个未标厚度停下；假设不得冒充图纸尺寸。
- **构造后必须回读。** 每次 build_frame 之后调用 verify_frame 重新打开 STEP，再按需 audit_frame_details；预览为空通常是没有 verify，而不是构造失败。

遇到带枢轴的车架，先把各段实际存在的管壁、真实端口和两眼中心分别定位。沿两眼检查轴距和端宽，再查孔的外圈、支承板、板上减重窗和配对侧距。两段管口之间留白时须核对实际穿过该位置的零件。若连接构件缺图证，可选 partial 导出当前实物，并列出 STEP 中各独立组和实测间隙。

按用户要求的装配范围核对外购件。整机还原时，图中已安装且有可定位外形的外购件也要提交建模。分别核查零件本身、安装座和与邻件的间隙。对照方法页的原图证据，将可重建的外形用该页提供的 submit_arguments 提交，记录无法确定的内部结构。若工具把可动件或带间隙的相邻件列为独立组，先交付保留这些零件和间隙的 partial 装配，再据原图查证连接件。
