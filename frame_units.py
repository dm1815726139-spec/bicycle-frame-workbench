"""Resolve CAD drawing units from the source drawing and a user-confirmed import."""
import math
from pathlib import Path
import re
import unicodedata


CAD_UNITS = {1:("in",25.4),2:("ft",304.8),4:("mm",1.),5:("cm",10.),6:("m",1000.)}
MM_PER_UNIT = dict(CAD_UNITS.values())
_NAMES = {"mm":r"毫米|公厘|mm|millimet(?:er|re)s?",
          "cm":r"厘米|公分|cm|centimet(?:er|re)s?",
          "m":r"米|公尺|m|met(?:er|re)s?",
          "in":r"英寸|吋|inches|inch|in", "ft":r"英尺|feet|foot|ft"}
_UNIT = "(?:"+"|".join(_NAMES.values())+r")(?![a-z])"
_NOTE = re.compile(r"(?:\bdrawing\s+units?|(?:^|[;,，。；])\s*units?)\s*(?:are|is|in|=|:)?\s*(?P<unit>"+_UNIT+r")|"
                   r"(?:\b(?:all|drawing)\s+|(?:^|[;,，。；])\s*)dimensions\s+(?:are\s+)?in\s+(?P<dimensions>"+_UNIT+r")|"
                   r"(?:图纸|图面|绘图|圖紙|圖面|繪圖|(?:^|[;,，。；])\s*)(?:尺寸|長度|长度)?"
                   r"[单單]位\s*(?:[:=]|为|為|是)?\s*(?P<cn>"+_UNIT+")",re.I)
_DECLARATION = re.compile(r"(?:按|采用|使用|改用|改为|改成|确认为|确认是|"
                          r"(?:图纸|绘图|长度|尺寸)?单位\s*(?:[=:]|为|是|用|按|设为)?|"
                          r"\b(?:use|set\s+(?:the\s+)?units?\s+to|confirmed?\s+(?:as|in))\s+)\s*("+_UNIT+")",re.I)


def _text(value):
    return unicodedata.normalize("NFKC",value).strip()


def _canonical(name):
    return next(k for k,pattern in _NAMES.items() if re.fullmatch(pattern,name,re.I))


def confirmation_from_messages(messages, source_sha256):
    """Recognize an explicit user's unit choice. A dimension or a model guess cannot set it."""
    if not isinstance(source_sha256,str) or not re.fullmatch(r"[0-9a-f]{64}",source_sha256):
        return None
    for msg in reversed(messages):
        if not isinstance(msg,dict) or msg.get("role")!="user" or not isinstance(msg.get("content"),str):
            continue
        text=_text(msg["content"]).lower()
        if re.search(r"还是|或者|\bor\b",text):
            continue
        names=[]
        for clause in re.split(r"[。;；,，\n]",text):
            clause=clause.strip()
            if re.search(r"不是|并非|别用|不用|不要|不确定|未确认|不清楚|也许|可能|是否|还是|或者|[吗么]|\b(?:not|maybe|or)\b",clause):
                continue
            if "?" in clause and not re.search(r"(?:告诉|说过|确认过|已经)[^?]{0,20}单位",clause):
                continue
            bare=re.fullmatch("("+_UNIT+r")[.!！]?",clause)
            names.extend([bare.group(1)] if bare else _DECLARATION.findall(clause))
        if names and len({_canonical(n) for n in names})==1:
            return {"unit":_canonical(names[-1]),"source_sha256":source_sha256}
    return None


def bound_unit(confirmation, source_sha256):
    if confirmation is None:
        return None
    if (not isinstance(confirmation,dict) or confirmation.get("source_sha256")!=source_sha256
            or confirmation.get("unit") not in MM_PER_UNIT):
        raise ValueError("已保存的单位与当前原图不匹配，请在当前图纸上重新设置。")
    return confirmation["unit"]


_METRIC_THREAD = re.compile(r"(?:\d+\s*[*×x-]\s*)?M\s*(\d+(?:\.\d+)?)(?:\s*[×x*]\s*\d+(?:\.\d+)?)?",re.I)
_VALUE_UNIT = re.compile(r"(?<![\w.])(?P<value>\d+(?:\.\d+)?)\s*(?P<unit>mm|cm|英寸|inch|inches|in|ft|米)(?![\w])",re.I)
_TOLERANCE_RANGE = re.compile(r"\d+(?:\.\d+)?\s*[-–~至]\s*\d+(?:\.\d+)?\s*±\s*\d")


def _placed_scale(path, rows):
    """Cross-check placed physical blocks against an independently dimensioned metric hole.

    Block base units describe definitions. INSERT scale converts them to drawing units.
    Unplaced definitions, text and anonymous dimension graphics cannot vote.
    """
    from frame_drawing_evidence import _records
    placed = {r["insert_path"][0]["handle"] for r in rows
              if r.get("insert_path") and r["type"] in ("LINE","ARC","CIRCLE","SPLINE","LWPOLYLINE")}
    if len(placed)<2:
        return {}
    units_by_block={}
    inserts=[]
    with Path(path).open("rb") as stream:
        for section,kind,rec in _records(stream,detailed=True):
            if section==b"TABLES" and kind==b"BLOCK_RECORD":
                units_by_block[rec.get(2,b"").upper()]=CAD_UNITS.get(int(rec.get(70,0)))
            elif section==b"ENTITIES" and kind==b"INSERT":
                handle=rec.get(5,b"").decode("ascii","ignore").upper()
                if handle in placed:
                    inserts.append((handle,rec))
    choices=set()
    definitions=set()
    blocks=[]
    for handle,rec in inserts:
        name=rec.get(2,b"").upper()
        declared=units_by_block.get(name)
        if not declared or name.startswith((b"*D",b"*PAPER_SPACE",b"*MODEL_SPACE")):
            continue
        sx,sy=(abs(float(rec.get(k,1))) for k in (41,42))
        if sx<=0 or not math.isclose(sx,sy,rel_tol=1e-6):
            continue
        scale=declared[1]/sx
        unit=next((u for u,f in MM_PER_UNIT.items() if math.isclose(scale,f,rel_tol=1e-5)),None)
        if not unit:
            continue
        choices.add(unit)
        definitions.add(name)
        blocks.append(dict(handle=handle,block_units=declared[0],insert_scale=sx,implied_units=unit))
    if len(definitions)<2 or len(choices)!=1:
        return {}
    unit=choices.pop()
    holes=[]
    from frame_agent_evidence import _distance
    curves=[r for r in rows if r["type"] in ("CIRCLE","ARC") and "cos_axis_xy" in r]
    for row in rows:
        if row.get("dimension_type")!="diameter":
            continue
        match=_METRIC_THREAD.fullmatch(row.get("label_override","").strip())
        diameter=row.get("measurement_in_definition")
        if not match or not diameter or diameter<=0:
            continue
        a,b,c,d=row.get("definition_transform",[1.,0.,0.,1.])[:4]
        xscale,yscale=math.hypot(a,c),math.hypot(b,d)
        if xscale<=0 or not math.isclose(xscale,yscale,rel_tol=1e-6) or abs(a*b+c*d)>1e-6*xscale*yscale:
            continue
        nominal=float(match[1])
        actual=diameter*xscale
        # Pilot, nominal and clearance diameters differ from the nominal thread.
        # Only use the diameter to distinguish widely separated scale factors.
        fits=[u for u,f in MM_PER_UNIT.items() if .70*nominal<=actual*f<=1.20*nominal]
        if not fits or fits!=[unit]:
            return {}
        scope=row.get("insert_path",[])
        tolerance=max(1e-6,.03/MM_PER_UNIT[unit])
        rim=next((curve for curve in curves if curve.get("insert_path",[])==scope
                  and all(abs(2*math.hypot(*curve[key])-actual)<=tolerance for key in ("cos_axis_xy","sin_axis_xy"))
                  and row.get("anchor_xy") and _distance(row["anchor_xy"],curve)[0]<=tolerance),None)
        if not rim:
            continue
        own=next((rec.get(2,b"").upper() for h,rec in inserts if scope and h==scope[0]["handle"]),None)
        if len(definitions-{own})>=2:
            holes.append(dict(handle=row["handle"],occurrence=row["occurrence"],nominal_mm=nominal,
                              rim_handle=rim["handle"],measured_diameter_mm=round(actual*MM_PER_UNIT[unit],6)))
    if not holes:
        return {}
    return dict(status="resolved",unit=unit,source="placed_block_units",mm_per_unit=MM_PER_UNIT[unit],
                inference="已由不同块定义的放置比例和公制螺纹直径交叉核实；沿用原图坐标。",
                distinct_definitions=len(definitions),placed_matches=len(blocks),
                block_witnesses=blocks[:6],thread_witnesses=holes[:4])


def _annotation_units(rows):
    """Resolve a unit only when a value-attached unit token and the metric tolerance table agree."""
    values={}
    for row in rows:
        if row.get("type") not in ("TEXT","MTEXT","ATTRIB","ATTDEF"):
            continue
        text=_text(re.sub(r"\\[fF][^;]*;|\\[cC]\d+;|\\[Hh][^;]*;","",row.get("text_excerpt",""))
                   .replace("\\P"," ").replace("{","").replace("}",""))
        for match in _VALUE_UNIT.finditer(text):
            name=_canonical(match.group("unit").lower())
            values.setdefault(name,[]).append({"handle":row["handle"],"value":match.group(0).strip()})
    ranges=[]
    for row in rows:
        if row.get("type") not in ("TEXT","MTEXT","ATTRIB","ATTDEF"):
            continue
        match=_TOLERANCE_RANGE.search(_text(row.get("text_excerpt","")))
        if match:
            ranges.append({"handle":row["handle"],"range":match.group(0).strip()})
    if len(values)!=1 or len(ranges)<3:
        return {}
    unit,rows_found=next(iter(values.items()))
    if unit not in ("mm","cm","m"):
        return {}
    return dict(status="resolved",unit=unit,source="drawing_value_unit",mm_per_unit=MM_PER_UNIT[unit],
                inference="注记数值自带的单位与公称尺寸公差表的量级一致；沿用原图坐标。",
                value_witnesses=rows_found[:4],tolerance_rows=ranges[:6])


def drawing_unit_info(path, confirmed_unit=None):
    from frame_agent_evidence import drawing_snapshot
    scan,rows=drawing_snapshot(path)
    code=scan.get("units_code")
    header=CAD_UNITS.get(code)
    result={"header_code":code,"header_units":scan.get("units"),"unit":None,"source":None}
    if code not in (None,0) and header is None:
        return dict(result,status="unsupported",detail=f"当前不支持原图 $INSUNITS={code}。")
    notes={}
    for row in rows:
        if row.get("type") not in ("TEXT","MTEXT","ATTRIB","ATTDEF"):
            continue
        label=row.get("text_excerpt","")
        label=re.sub(r"\\[fF][^;]*;|\\[cC]\d+;","",label).replace("\\P"," ").replace("{","").replace("}","")
        for match in _NOTE.finditer(_text(label)):
            name=match.group(match.lastgroup)
            notes.setdefault(_canonical(name),row["handle"])
    if notes:
        result["note_handles"]=notes
    sources=set(notes)
    if header:
        sources.add(header[0])
    if confirmed_unit:
        sources.add(confirmed_unit)
    if len(sources)>1:
        facts=[]
        if header:
            facts.append(f"$INSUNITS={header[0]}")
        facts.extend(f"图签 {handle}={unit}" for unit,handle in notes.items())
        if confirmed_unit:
            facts.append("用户确认="+confirmed_unit)
        return dict(result,status="conflict",detail="图纸单位有冲突："+"，".join(facts)+"。请核对文件及单位设置。")
    if not notes and header is None and scan.get("complete_scan"):
        inferred=_placed_scale(path,rows) or _annotation_units(rows)
        if inferred:
            if confirmed_unit and confirmed_unit!=inferred["unit"]:
                return dict(result,status="conflict",scale_evidence=inferred,
                            detail=f"已保存单位 {confirmed_unit} 与实际放置的图块及螺纹直径共同支持的 {inferred['unit']} 不符。请核对当前原图的单位。")
            if confirmed_unit:
                return dict(result,status="resolved",source="user_confirmed",unit=confirmed_unit,
                            mm_per_unit=MM_PER_UNIT[confirmed_unit],scale_evidence=inferred)
            return {**result,**inferred}
    if not sources:
        return dict(result,status="unconfirmed",detail="原图没有声明单位，图块与独立尺寸也不足以核实比例。只需确认该图采用 mm、cm、m、in 或 ft；工作台会直接使用原文件。")
    unit=sources.pop()
    source="$INSUNITS" if header else "user_confirmed" if confirmed_unit else "drawing_note"
    return dict(result,status="resolved",unit=unit,source=source,mm_per_unit=MM_PER_UNIT[unit])
