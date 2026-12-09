"""公开 10 条 + B001 + 缺口/适用性典型规则的裁决。"""
from __future__ import annotations

import re
from datetime import date
from pathlib import Path

from . import compare as C
from . import outcome as O
from .evidence import union_box
from .helpers import (
    add_field_evidence,
    all_fields,
    carrier_of,
    doc_pages,
    ev_from_pages,
    field_readings,
    first_value,
    has_readable,
    meta,
    pack_pages,
    page_texts,
)


# ---------- B001 ----------

def load_b001_threshold(version: str, rule_dir: Path, artifacts=None):
    """优先从冻结产物 rules/B001_*/sop|policy 读阈值，其次官方规则 JSON。"""
    import json, re as _re
    art = Path(artifacts) if artifacts else None
    if art is not None:
        sop_p = art / "rules" / f"B001_{version}" / "sop.json"
        pol_p = art / "rules" / f"B001_{version}" / "policy.json"
        text = ""
        if sop_p.is_file():
            sop = json.loads(sop_p.read_text(encoding="utf-8"))
            text = sop.get("rule_quote") or ""
        if pol_p.is_file():
            pol = json.loads(pol_p.read_text(encoding="utf-8"))
            sop_thr = ((pol.get("sop") or {}).get("carrier_rule") or {}).get("threshold_mm")
            thr_raw = pol.get("carrier_threshold_mm") if pol.get("carrier_threshold_mm") is not None else sop_thr
            if thr_raw is not None:
                thr = int(thr_raw)
                if not text:
                    text = "\n".join(pol.get("source_quotes") or [])
                i = text.find("2. ")
                if i >= 0:
                    nl = text.find(chr(10), i)
                    quote = text[i:nl] if nl > i else text[i:i + 160]
                else:
                    quote = text[:160]
                return thr, quote, pol_p
            if not text:
                text = "\n".join(pol.get("source_quotes") or [])
        m = _re.search(r"包装最长边不小于\s*(\d+)\s*毫米时", text)
        if m:
            i = text.find("2. ")
            if i >= 0:
                nl = text.find(chr(10), i)
                quote = text[i:nl] if nl > i else m.group(0)
            else:
                quote = m.group(0)
            return int(m.group(1)), quote, sop_p if sop_p.is_file() else pol_p
    if not rule_dir:
        raise FileNotFoundError(f"未在产物中找到 B001_{version} 且未提供 rule_dir")
    p = Path(rule_dir) / f"基础规则B001_{version}.json"
    rule = json.loads(p.read_text(encoding="utf-8"))
    text = rule["rule_text"]
    m = _re.search(r"包装最长边不小于\s*(\d+)\s*毫米时，标签应印制或粘贴在外包装上", text)
    if not m:
        raise ValueError("B001 threshold missing in " + version)
    i = text.find("2. ")
    if i >= 0:
        nl = text.find(chr(10), i)
        quote = text[i:nl] if nl > i else m.group(0)
    else:
        quote = m.group(0)
    return int(m.group(1)), quote, p


def b001_applicability(task, ctx=None):
    m = meta(task)
    app_cfg = (((ctx or {}).get("rule_policy") or {}).get("sop") or {}).get("applicability") or {}
    req_list = app_cfg.get("required_all_of") or [
        {"field": "market", "op": "eq", "value": "Q"},
        {"field": "category", "op": "eq", "value": "桌面灯"},
        {"field": "power_mode", "op": "eq", "value": "可充电"},
    ]
    short_circuit = app_cfg.get("short_circuit_on_false", True)
    missing = [c["field"] for c in req_list if m.get(c["field"]) in (None, "")]
    wrong = [c["field"] for c in req_list if m.get(c["field"]) not in (None, "") and m.get(c["field"]) != c["value"]]
    if wrong and short_circuit:
        return "not_applicable", "申报 " + ", ".join(wrong) + " 明确不在 B001 范围"
    if missing:
        return "unknown", "缺少适用条件 " + ", ".join(missing)
    return "applicable", "市场 Q、类别 桌面灯、供电方式 可充电"


def handle_b001(task, pages, ctx):
    evidence = []
    app, app_reason = b001_applicability(task, ctx)
    if app == "not_applicable":
        evidence.append(ev_from_pages(pages, "适用条件：" + app_reason))
        return O.na(app_reason, evidence)
    if app == "unknown":
        evidence.append(ev_from_pages(pages, app_reason))
        return O.unk_app(app_reason, evidence)

    threshold = ctx["b001_threshold"]
    m = meta(task)
    size = m.get("package_longest_edge_mm")
    declared = m.get("declared_model")
    review = C.parse_date(task.get("review_date"))

    # collect label panels
    label_panels = []
    docs = []
    for pg in pages:
        outer = [pn for pn in pg.get("panels") or [] if pn.get("anchor_outer_package")]
        for pn in pg.get("panels") or []:
            fields = pn.get("fields") or {}
            for k, f in fields.items():
                fact = f["line"] if f.get("value") is not None else (k + "：值被遮挡或未读出")
                bbox = union_box(f["bbox"], f["cover"]) if f.get("cover") else f["bbox"]
                evidence.append(ev_from_pages([pg], fact, bbox, pg["material_id"], pg["page_index"]))
            if not fields:
                continue
            if pg.get("role") == "certificate_pages":
                docs.append({"page": pg, "panel": pn})
            elif pg.get("role") in ("package_photos", "tag_photos"):
                carrier, basis = carrier_of(pg, pn)
                label_panels.append({"page": pg, "panel": pn, "carrier": carrier, "basis": basis})

    # find model+number on same panel
    chosen = None
    for lp in label_panels:
        fields = lp["panel"]["fields"]
        model = fields.get("型号") or fields.get("主型号")
        num = fields.get("材料编号")
        if model or num:
            chosen = lp
            # prefer panel with both
            if model and num:
                chosen = lp
                break
    if chosen is None:
        # any panel?
        if not label_panels:
            return O.amb("包装标签字段不可确认", evidence)
        chosen = label_panels[0]

    fields = chosen["panel"]["fields"]
    model_e = fields.get("型号") or fields.get("主型号")
    num_e = fields.get("材料编号")

    if model_e is None:
        return O.bad("包装标签没有型号字段", evidence)
    if model_e.get("value") is None:
        return O.amb("不能用申报型号补图像中不可读的事实", evidence)
    if declared and not C.models_equal(model_e["value"], declared):
        return O.bad("包装型号与申报型号不一致", evidence)

    if num_e is None:
        return O.bad("包装标签没有材料编号字段", evidence)
    if num_e.get("value") is None:
        return O.amb("材料编号不可读", evidence)
    pol_sop = ((ctx.get("rule_policy") or {}).get("sop") or {})
    mat_pat = (((pol_sop.get("normalization") or {}).get("material_number") or {}).get("pattern"))
    if mat_pat:
        num_norm = C.nfkc(num_e["value"]).strip()
        num_ok = bool(re.fullmatch(mat_pat, num_norm))
    else:
        num_ok = C.material_number_ok(num_e["value"])
    if not num_ok:
        return O.bad("材料编号格式不符（须 QLAB- 后接 6 位数字）", evidence)

    # same label: both required fields on chosen panel
    same_req = pol_sop.get("same_label_required_fields") or ["型号", "材料编号"]
    has_model = bool(fields.get("型号") or fields.get("主型号"))
    has_other = all(fields.get(k) for k in same_req if k != "型号")
    if has_model and has_other:
        pass
    else:
        return O.bad("型号与材料编号不在同一标签", evidence)

    # carrier vs size
    carrier = chosen["carrier"]
    if size is None:
        return O.amb("未申报包装最长边，无法判断载体要求", evidence)
    try:
        size_v = float(size)
    except (TypeError, ValueError):
        return O.amb("包装最长边申报值不可用", evidence)

    if size_v >= threshold:
        if carrier != "package":
            return O.bad(
                f"包装最长边 {size_v:g} mm 不小于 {threshold} mm，标签应在外包装上，但观察到载体为附签/分离",
                evidence,
            )
    else:
        # small package: tag with link OK, package OK
        if carrier == "separate_no_link":
            return O.bad("小包装附签未观察到与外包装的连接", evidence)

    # certificate checks
    if not docs:
        return O.bad("缺少关联证明文件", evidence)
    doc_fields = {}
    for d in docs:
        doc_fields.update(d["panel"]["fields"])
    mid = doc_fields.get("材料编号")
    cov = doc_fields.get("覆盖型号")
    d0 = doc_fields.get("有效起始日")
    d1 = doc_fields.get("有效截止日")
    if mid is None or mid.get("value") is None:
        return O.amb("证明文件材料编号不可确认", evidence) if mid else O.bad("证明文件缺少材料编号", evidence)
    if mid["value"] != num_e["value"]:
        return O.bad("包装与文件编号不同", evidence)
    if cov is None or cov.get("value") is None:
        return O.amb("证明覆盖型号不可确认", evidence) if cov else O.bad("证明文件缺少覆盖型号", evidence)
    if declared and not C.models_equal(cov["value"], declared) and declared not in (cov["value"] or ""):
        # allow list containing model
        if not C.models_equal(cov["value"], model_e["value"]):
            return O.bad("证明覆盖型号未包含申报型号", evidence)
    start = C.parse_date(d0["value"]) if d0 and d0.get("value") else None
    end = C.parse_date(d1["value"]) if d1 and d1.get("value") else None
    if d0 and d0.get("value") and start is None:
        return O.bad("有效起始日不是合法公历日期", evidence)
    if d1 and d1.get("value") and end is None:
        return O.bad("有效截止日不是合法公历日期", evidence)
    if start and end and start > end:
        return O.bad("证明有效期起止无序", evidence)
    if review and start and end:
        if not (start <= review <= end):
            return O.bad("审核日不在证明有效期内", evidence)
    elif review and (not start or not end):
        return O.amb("证明有效期不可完整确认", evidence)

    return O.ok("全部适用要求满足", evidence)


# ---------- R005 occlusion_supplement ----------

def handle_occlusion_supplement(task, pages, ctx):
    evidence = []
    target = C.nfkc(meta(task).get("target_field") or "")
    if not target:
        return O.amb("任务缺少目标字段", evidence)
    pack = pack_pages(pages)
    add_field_evidence(evidence, pack, [target, "型号", "主型号", "材料编号", "序列号"])
    readings = field_readings(pack, [target])
    if not pack:
        return O.amb("缺少包装主视图", evidence)

    obscured = next((r for r in readings if r[3].get("cover") or r[3].get("value") is None), None)
    if obscured is not None:
        primary = obscured[0]
    else:
        primary = next((p for p in pack if p.get("face") == "front"), pack[0])

    main = [r for r in readings if r[0] is primary]
    if main and any(r[3].get("value") and not r[3].get("cover") for r in main):
        return O.ok("主视图目标字段可读，无需补图", evidence)

    if not main and not (primary.get("covers") or []) and has_readable(pack, [target]):
        clear = [r for r in readings if r[3].get("value") and not r[3].get("cover")]
        if clear:
            return O.ok("主视图目标没有被遮挡", evidence)

    covered = [r for r in main if r[3].get("cover") or r[3].get("value") is None]
    if len(pack) <= 1:
        if covered or ((primary.get("covers") or []) and main):
            return O.bad("目标有可见遮挡，且未提供补图", evidence)
        return O.amb("主图目标字段及遮挡状态无法确认", evidence)

    anchor_names = ["型号", "主型号"] if target == "材料编号" else ["材料编号", "序列号"]
    anchor_val = None
    for pg, pn, k, entry in field_readings([primary], anchor_names):
        if entry.get("value"):
            anchor_val = entry["value"]
            break
    related = []
    for pg in pack:
        if pg is primary:
            continue
        supp_anchor = None
        for _, _, k, entry in field_readings([pg], anchor_names):
            if entry.get("value"):
                supp_anchor = entry["value"]
                break
        tgt_ok = any(e.get("value") and not e.get("cover") for _, _, _, e in field_readings([pg], [target]))
        if anchor_val is None or supp_anchor is None:
            related.append(None)
        else:
            related.append(bool(anchor_val == supp_anchor and tgt_ok))

    if any(x is False for x in related):
        return O.bad("补图明确属于其他标签", evidence)
    if any(x is True for x in related):
        return O.ok("同一字段得到补充", evidence)
    return O.amb("无法确认补图身份", evidence)



# ---------- R010 primary_model ----------

def handle_primary_model(task, pages, ctx):
    evidence = []
    declared = meta(task).get("declared_model")
    pack = pack_pages(pages)
    add_field_evidence(evidence, pack, ["主型号", "兼容型号", "型号"])
    primary = field_readings(pack, ["主型号"])
    compat = field_readings(pack, ["兼容型号"])
    if not primary and not compat:
        # maybe only 型号
        only = field_readings(pack, ["型号"])
        if only and only[0][3].get("value"):
            if declared and C.models_equal(only[0][3]["value"], declared):
                return O.ok("申报值与主型号比较，兼容型号不替代主型号", evidence)
            if declared:
                return O.bad("申报值与主型号不一致", evidence)
        return O.amb("主型号不可确认", evidence)
    # if primary readable
    for pg, pn, k, entry in primary:
        if entry.get("value"):
            if declared and C.models_equal(entry["value"], declared):
                return O.ok("匹配的是主型号", evidence)
            if declared:
                return O.bad("申报值与主型号不一致", evidence)
        if entry.get("value") is None:
            # unreadable primary — compat must not fill
            return O.amb("兼容型号不补全主型号", evidence)
    # no primary field but compat has declared
    for pg, pn, k, entry in compat:
        if entry.get("value") and declared and C.models_equal(entry["value"], declared):
            return O.bad("申报值仅在兼容字段", evidence)
    return O.amb("主型号不可确认", evidence)


# ---------- R014 batch_format ----------

def handle_batch_format(task, pages, ctx):
    evidence = []
    pack = pack_pages(pages)
    add_field_evidence(evidence, pack, ["批次号"])
    readings = field_readings(pack, ["批次号"])
    if not readings:
        return O.amb("批次号字段不可确认", evidence) if not page_texts(pack) else O.bad("缺少批次号", evidence)
    for pg, pn, k, entry in readings:
        if entry.get("value") is None:
            return O.amb("目标不可读", evidence)
        if C.batch_format_ok(entry["value"]):
            return O.ok("批次须有真实 YYYYMMDD 日期和恰好三位流水号", evidence)
        return O.bad("批次须有真实 YYYYMMDD 日期和恰好三位流水号", evidence)
    return O.amb("批次号字段不可确认", evidence)


# ---------- R021 same_label ----------

def handle_same_label(task, pages, ctx):
    evidence = []
    pack = pack_pages(pages)
    add_field_evidence(evidence, pack, ["型号", "主型号", "材料编号"])
    ids = field_readings(pack, ["型号", "主型号"])
    nums = field_readings(pack, ["材料编号"])

    # same real panel
    for pg, pn, k, entry in ids:
        if entry.get("cover") or pn.get("synthetic"):
            continue
        for pg2, pn2, k2, e2 in nums:
            if pg2 is pg and pn2 is pn and not e2.get("cover") and not pn2.get("synthetic"):
                return O.ok("型号和材料编号位于同一可辨认标签边界内", evidence)

    # distinct real panels
    for pg, pn, k, entry in ids:
        if pn.get("synthetic"):
            continue
        for pg2, pn2, k2, e2 in nums:
            if pg2 is pg and (not pn2.get("synthetic")) and pn2 is not pn:
                return O.bad("两个字段有独立边界", evidence)

    # only synthetic / no reliable border
    if ids and nums:
        return O.amb("无法确认是否同一标签", evidence)

    raw = page_texts(pack)
    maybe_model = any(("EDU" in C.nfkc(x) or "型号" in C.nfkc(x) or C.nfkc(x).startswith("型")) for x in raw)
    if ids and not nums and page_texts(pack):
        return O.bad("完整标签明确没有材料编号", evidence)
    if nums and not ids:
        if maybe_model:
            return O.amb("无法确认是否同一标签", evidence)
        if page_texts(pack):
            return O.bad("完整标签明确没有型号", evidence)
    return O.amb("两个字段没有可确认的同标签关系", evidence)



# ---------- R026 triangle_dot ----------

def _point_in_triangle_box(mark_box, tri_box):
    # approximate: y between top/bottom and x within tapered width
    left, top, right, bottom = tri_box
    y = (mark_box[1] + mark_box[3]) / 2
    x = (mark_box[0] + mark_box[2]) / 2
    if not (top < y < bottom):
        return False
    half = (y - top) / max(bottom - top, 1e-6) * (right - left) / 2
    mid = (left + right) / 2
    return abs(x - mid) < half + 0.01


def handle_triangle_dot(task, pages, ctx):
    evidence = []
    pack = pack_pages(pages)
    if not pack:
        return O.amb("缺少包装图", evidence)
    # use first pack page marks
    tris, dots = [], []
    for pg in pack:
        for t in pg.get("triangles") or []:
            tris.append((pg, t))
            evidence.append(ev_from_pages([pg], "检测到三角形边框", t["box"], pg["material_id"], pg["page_index"]))
        for d in pg.get("dots") or []:
            dots.append((pg, d))
            evidence.append(ev_from_pages([pg], "检测到实心点", d["box"], pg["material_id"], pg["page_index"]))
    if not tris:
        return O.bad("缺少闭合三角形边框", evidence) if page_texts(pack) else O.amb("三角点结构无法确认", evidence)
    # pick largest triangle
    pg, triangle = max(tris, key=lambda x: x[1]["area"])
    inside = [(p, d) for p, d in dots if p is pg and _point_in_triangle_box(d["box"], triangle["box"])]
    if len(inside) == 1:
        return O.ok("闭合三角内必须恰好有一个实心点", evidence)
    if len(inside) == 0 and dots:
        return O.bad("点必须在框内", evidence)
    if len(inside) == 0:
        return O.bad("缺少实心点", evidence)
    return O.bad("框内不是一个点", evidence)


# ---------- R035 language_key_sentence ----------

def handle_language_key_sentence(task, pages, ctx):
    evidence = []
    language = C.nfkc(meta(task).get("language_mode") or "")
    phrases = None
    if language == "中文":
        phrases = ["保持干燥"]
    elif language == "英文":
        phrases = ["Keep dry"]
    elif language == "双语":
        phrases = ["保持干燥", "Keep dry"]
    pack = pack_pages(pages)
    texts = page_texts(pack)
    for t in texts:
        evidence.append(ev_from_pages(pack, "OCR：" + t))
    if phrases is None:
        return O.amb("language_mode 未知", evidence)
    missing = [p for p in phrases if not C.exact_phrase_in(texts, p)]
    if not missing:
        return O.ok("按声明语言核对指定句及英文大小写", evidence)
    if texts:
        return O.bad("按声明语言核对指定句及英文大小写", evidence)
    return O.amb("关键句是否存在无法确认", evidence)


# ---------- R041 two_face_weight ----------

def handle_two_face_weight(task, pages, ctx):
    evidence = []
    pack = pack_pages(pages)
    add_field_evidence(evidence, pack, ["标称重量", "重量", "净重"])

    def read_face(face):
        vals = []
        for pg in pack:
            if pg.get("face") != face:
                continue
            for _, _, k, entry in field_readings([pg], ["标称重量", "重量", "净重"]):
                if entry.get("value") is None:
                    return "unreadable"
                g = C.measure_to_g(entry["value"])
                if g is None:
                    return "unreadable"
                vals.append(g)
        return vals[0] if vals else None

    front = read_face("front")
    back = read_face("back")
    if front == "unreadable" or back == "unreadable":
        return O.amb("另一侧不可读", evidence)
    if front is None or back is None:
        return O.amb("正背面标称重量不可完整确认", evidence)
    if front <= 0 or back <= 0:
        return O.bad("重量须大于零", evidence)
    if abs(front - back) * 100 <= max(front, back):
        return O.ok("正背面重量换算至 g，差值最多为较大值的 1%", evidence)
    return O.bad("正背面重量换算至 g，差值最多为较大值的 1%", evidence)


# ---------- R048 withdrawal ----------

def handle_withdrawal(task, pages, ctx):
    evidence = []
    docs = doc_pages(pages)
    add_field_evidence(evidence, docs, ["签发日", "签发日期", "有效起始日", "有效截止日"])
    withdraw = meta(task).get("withdrawal_date")
    day = C.parse_date(task.get("review_date"))
    issue_v, _, _, _ = first_value(docs, ["签发日", "签发日期"])
    issue = C.parse_date(issue_v) if issue_v else None
    w = C.parse_date(withdraw) if withdraw else None
    if w is None or day is None or issue is None or (w is not None and issue is not None and w < issue):
        return O.amb("撤回日或签发日未知，或撤回日早于签发日", evidence)
    if day >= w:
        return O.bad("审核日当天或之后已撤回", evidence)
    start_v, _, _, _ = first_value(docs, ["有效起始日"])
    end_v, _, _, _ = first_value(docs, ["有效截止日"])
    start, end = C.parse_date(start_v), C.parse_date(end_v)
    if start and end and start <= day <= end:
        return O.ok("早于撤回日仍须通过有效期检查", evidence)
    if start is None or end is None:
        return O.amb("有效期不可确认", evidence)
    return O.bad("不在有效期内", evidence)


# ---------- R050 component_pairs ----------

def handle_component_pairs(task, pages, ctx):
    evidence = []
    declared = meta(task).get("declared_components") or []
    docs = doc_pages(pages)
    if not declared or not docs:
        return O.amb("缺少组件申报或证明表", evidence)
    expected = {item["component_id"]: C.norm_model(item["model"]) for item in declared}
    # list form: "a → EDU-753"
    pairs = []
    unread = False
    for pg in docs:
        for line in pg.get("ocr_lines") or []:
            t = C.nfkc(line["text"])
            m = re.match(r"^([A-Za-z0-9_]+)\s*(?:→|➔|->|>|:|-)\s*([A-Za-z0-9_-]+)$", t)
            if m:
                pairs.append((m.group(1), C.norm_model(m.group(2)), line["bbox"], pg))
                evidence.append(ev_from_pages([pg], "OCR：" + t, line["bbox"], pg["material_id"], pg["page_index"]))
            # matrix legend cells may appear as "有记录"/"无记录" — handled below via shapes if needed
            if "不可读" in t or t in ("斜纹",):
                unread = True
        # covered cells as unreadable markers near grid
        if pg.get("covers"):
            # if we have covers and expected more pairs than found, may be partial matrix
            pass

    if pairs:
        contradiction = any(cid in expected and expected[cid] != model for cid, model, _, _ in pairs)
        # also: pair present that mismatches
        for cid, model, _, _ in pairs:
            if cid in expected and expected[cid] != model:
                contradiction = True
        ids_found = {cid for cid, _, _, _ in pairs}
        if contradiction:
            return O.bad("按组件 ID 逐项核对证明表的型号关联", evidence)
        if ids_found == set(expected) and len(pairs) == len(expected):
            return O.ok("两项ID及型号对应", evidence)
        # missing component with clear page
        if ids_found < set(expected) and page_texts(docs):
            # if some covers suggest unreadable missing cells
            if any(pg.get("covers") for pg in docs) and not contradiction:
                return O.amb("不能补全组件", evidence)
            return O.bad("组件缺失或不完整", evidence)
        if unread or any(pg.get("covers") for pg in docs):
            return O.amb("不能补全组件", evidence)
        return O.amb("组件对应关系不可完整确认", evidence)

    # matrix fallback: look for black dots in a grid — simplified using dark dots + OCR headers
    # If OCR got nothing pair-like but page has text headers matching component ids / models
    texts = page_texts(docs)
    evidence.append(ev_from_pages(docs, "未解析到显式组件箭头列表，尝试矩阵还原：" + " | ".join(texts[:12])))
    # Detect present/absent via dots count vs covers — conservative
    dots = []
    covers = []
    for pg in docs:
        dots.extend(pg.get("dots") or [])
        covers.extend(pg.get("covers") or [])
    # Without reliable grid parsing, if we can see component ids and models in text:
    ids_in_text = [cid for cid in expected if any(cid == C.nfkc(t) or C.nfkc(t).startswith(cid + " ") for t in texts)]
    models_in_text = [m for m in {item["model"] for item in declared} if any(C.models_equal(m, t) or C.norm_model(m) in C.norm_model(t) for t in texts)]
    joined = " ".join(texts)
    cell_like = 0
    for pg in docs:
        for pn in pg.get("panels") or []:
            if pn.get("synthetic"):
                continue
            b = pn["box"]
            w, hh = b[2] - b[0], b[3] - b[1]
            if 0.15 < w < 0.35 and 0.12 < hh < 0.30:
                cell_like += 1
    if ("矩阵" in joined) or ("黑点" in joined) or cell_like >= 6 or (dots and cell_like >= 4):
        return _matrix_pairs(task, docs, expected, evidence)
    if not pairs and page_texts(docs):
        return O.bad("按组件 ID 逐项核对证明表的型号关联", evidence)
    return O.amb("组件对应关系不可完整确认", evidence)


def _matrix_pairs(task, docs, expected, evidence):
    """用 detect_matrix_cells（动态 abs_path）还原矩阵，禁止硬编码公开集路径。"""
    from .matrix_cells import detect_matrix_cells, lookup_cell, _nfkc
    pg = docs[0]
    img_path = pg.get("abs_path") or pg.get("image_path")
    if not img_path:
        evidence.append(ev_from_pages([pg], "矩阵源图绝对路径缺失，无法取证", None, pg["material_id"], pg["page_index"]))
        return O.amb("矩阵关系不可完整确认", evidence)

    rows = list(expected.keys())
    cols = list({v for v in expected.values()})
    for item in (meta(task).get("declared_components") or []):
        if item.get("component_id"):
            rows.append(item["component_id"])
        if item.get("model"):
            cols.append(item["model"])
    try:
        detected = detect_matrix_cells(pg, img_path, extra_rows=rows, extra_cols=cols)
    except FileNotFoundError as e:
        evidence.append(ev_from_pages([pg], f"矩阵读图失败：{e}", None, pg["material_id"], pg["page_index"]))
        return O.amb("矩阵关系不可完整确认", evidence)

    if not detected.get("cells"):
        evidence.append(ev_from_pages([pg], "矩阵行列或单元格不足，无法可靠还原", None, pg["material_id"], pg["page_index"]))
        return O.amb("矩阵关系不可完整确认", evidence)

    contradiction = False
    unread = False
    matched = {}
    for (rid, cid), cell in sorted(detected["cells"].items(), key=lambda x: (str(x[0][0]), str(x[0][1]))):
        st = cell["status"]
        evidence.append(ev_from_pages([pg], "矩阵 %s×%s=%s" % (rid, cid, st), cell["bbox"], pg["material_id"], pg["page_index"]))

    for cid, want_model in expected.items():
        row_cells = [(c, v) for (r, c), v in detected["cells"].items() if _nfkc(r) == _nfkc(cid)]
        for col, cell in row_cells:
            if cell["status"] == "unreadable":
                unread = True
            if cell["status"] == "present":
                if C.models_equal(col, want_model) or C.norm_model(col) == C.norm_model(want_model):
                    matched[cid] = col
                else:
                    contradiction = True
        cell = lookup_cell(detected, cid, want_model)
        if cell is None:
            for col, cell2 in row_cells:
                if C.models_equal(col, want_model) or C.norm_model(col) == C.norm_model(want_model):
                    cell = cell2
                    break
        if cell is not None:
            if cell["status"] == "present":
                matched[cid] = want_model
            elif cell["status"] == "unreadable":
                unread = True

    if contradiction:
        return O.bad("用 OCR 行列标题和图例还原矩阵，明确错配优先于其他未知", evidence)
    if set(expected) <= set(matched) and not unread:
        return O.ok("两项ID及型号对应", evidence)
    if unread and not contradiction:
        return O.amb("不能补全组件", evidence)
    if set(expected) - set(matched):
        joined = " ".join(page_texts([pg]))
        if ("斜纹" in joined or "不可读" in joined) and not contradiction:
            return O.amb("不能补全组件", evidence)
        return O.bad("组件缺失或不完整", evidence)
    return O.ok("两项ID及型号对应", evidence)




# ---------- R060 small_unknown ----------

def handle_small_unknown(task, pages, ctx):
    evidence = []
    m = meta(task)
    scenario = m.get("scenario") or {}
    if scenario.get("is_practice_box") is False:
        return O.na("申报不是练习盒，本条不适用", [ev_from_pages(pages, "scenario.is_practice_box=false")])
    # if missing practice box flag entirely — still applicable per public samples (they set true)
    pack = pack_pages(pages)
    add_field_evidence(evidence, pack, ["型号", "主型号"])
    targets = []
    for pg, pn, k, entry in field_readings(pack, ["型号", "主型号"]):
        carrier, basis = carrier_of(pg, pn)
        targets.append((pg, pn, k, entry, carrier, basis))
        evidence.append(ev_from_pages([pg], f"载体判断：{carrier}（{basis}）", entry.get("bbox"), pg["material_id"], pg["page_index"]))

    on_package = [t for t in targets if t[4] == "package" and t[3].get("value")]
    if on_package:
        return O.ok("不依赖较小定义：外包装上可见型号", evidence)
    on_tag = [t for t in targets if t[4] == "tag" and t[3].get("value")]
    if on_tag:
        return O.amb("不能猜较小的阈值", evidence, reason_code="rule_gap_undefined_threshold")
    # unreadable on package path
    unread_pkg = [t for t in targets if t[4] == "package" and t[3].get("value") is None]
    if unread_pkg:
        return O.amb("包装路径未知", evidence)
    if targets and all(t[3].get("value") is None for t in targets):
        return O.amb("包装路径未知", evidence)
    if page_texts(pack):
        return O.bad("任一允许位置均没有型号", evidence)
    return O.amb("型号位置不可确认", evidence)


# ---------- R059 blue_conflict ----------

def handle_blue_conflict(task, pages, ctx):
    evidence = []
    m = meta(task)
    scenario = m.get("scenario") or {}
    if scenario.get("is_practice_box") is False:
        return O.na("申报不是练习盒，本条不适用", [ev_from_pages(pages, "非练习盒")])
    color = C.nfkc(str(m.get("color_mode") or m.get("declared_color") or m.get("pack_color") or ""))
    pack = pack_pages(pages)
    circles = []
    for pg in pack:
        for c in pg.get("circles") or []:
            circles.append((pg, c))
            evidence.append(ev_from_pages([pg], "检测到空心圆", c["box"], pg["material_id"], pg["page_index"]))
    is_blue = color in ("蓝", "蓝色", "蓝版", "blue")
    is_not_blue = color in ("黄", "黄色", "黄版", "白", "白色", "yellow", "white") or (color and not is_blue)
    # 不依赖缺口的分支：明确非蓝色练习盒 → 只执行「须有空心圆」
    if is_not_blue and not is_blue:
        if circles:
            return O.ok("非蓝色练习盒：正面空心圆要求满足", evidence)
        if page_texts(pack):
            return O.bad("非蓝色练习盒正面缺少空心圆", evidence)
        return O.amb("空心圆是否存在无法确认", evidence)
    # 蓝色或颜色未知：同级冲突缺口
    if is_blue or not color:
        return O.amb(
            "同级条款冲突且未指定优先级：既要求练习盒正面有空心圆，又要求蓝色练习盒正面不得有空心圆；不硬补例外",
            evidence,
            reason_code="rule_gap_peer_conflict",
        )
    return O.amb("颜色与空心圆冲突条款无法消解", evidence)


# ---------- R055 / R056 scope ----------

def handle_charger_scope(task, pages, ctx):
    evidence = []
    m = meta(task)
    category = C.nfkc(m.get("category") or "")
    power = C.nfkc(m.get("power_mode") or "")
    if (category and category != "桌面灯") or (power and power != "可充电"):
        if category or power:
            return O.na("申报类别/供电不在本条触发范围", [ev_from_pages(pages, f"category={category}, power_mode={power}")])
    if not category or not power:
        return O.amb("类别或供电方式未知，无法确定是否适用", evidence)
    # applicable
    texts = page_texts(pack_pages(pages))
    evidence.append(ev_from_pages(pages, "检查是否含「充电前阅读说明」"))
    if C.exact_phrase_in(texts, "充电前阅读说明") or any("充电前阅读说明" in C.nfkc(t) for t in texts):
        return O.ok("适用的可充电桌面灯包装须有指定提示", evidence)
    if texts:
        return O.bad("适用的可充电桌面灯包装须有指定提示", evidence)
    return O.amb("指定提示是否存在无法确认", evidence)


def handle_quantity_scope(task, pages, ctx):
    evidence = []
    qty = meta(task).get("declared_quantity")
    try:
        q = int(qty) if qty is not None and str(qty).strip() != "" else None
    except (TypeError, ValueError):
        q = None
        if qty is not None:
            return O.amb("数量缺失或不是正整数", evidence)
    if q is None:
        return O.amb("数量缺失或不是正整数", evidence)
    if q == 1:
        return O.na("declared_quantity=1，本条不适用", [ev_from_pages(pages, "quantity=1")])
    if q < 1:
        return O.amb("数量缺失或不是正整数", evidence)
    texts = page_texts(pack_pages(pages))
    if any("内含物" in C.nfkc(t) for t in texts):
        return O.ok("多件装需提供可读内含物清单", evidence)
    if texts:
        return O.bad("多件装需提供可读内含物清单", evidence)
    return O.amb("内含物清单是否存在无法确认", evidence)

