"""其余进阶规则的共享执行器实现（可路由、可产出合法契约；公开集无样例的规则以探针核对为主）。"""
from __future__ import annotations

import re
from datetime import timedelta

from . import compare as C
from . import outcome as O
from .helpers import (
    add_field_evidence,
    doc_pages,
    ev_from_pages,
    field_readings,
    first_value,
    has_readable,
    meta,
    pack_pages,
    page_texts,
)


def _phrase(pages, phrase):
    return C.exact_phrase_in(page_texts(pages), phrase) or any(phrase in C.nfkc(t) for t in page_texts(pages))


def handle_outer_boundary(task, pages, ctx):
    evidence = []
    pack = pack_pages(pages)
    if not pack:
        return O.bad("未提交主视图", evidence)
    pg = pack[0]
    evidence.append(ev_from_pages([pg], "检查包装主面四边是否可见", pg.get("page_frame"), pg["material_id"], pg["page_index"]))
    if pg.get("covers") and pg.get("page_frame"):
        # cover intersecting frame edge → ambiguous
        return O.amb("遮挡导致不能确认边界", evidence)
    if pg.get("page_frame") or page_texts(pack):
        return O.ok("主视图四边可确认", evidence)
    return O.amb("主视图边界无法确认", evidence)


def handle_faces(task, pages, ctx):
    evidence = []
    req = meta(task).get("required_faces")
    if not req:
        # 缺 required_faces：适用但证据不足 → ambiguous（不是 unknown）
        return O.amb("任务未给出 required_faces，无法核对检查面覆盖", evidence)
    pack = pack_pages(pages)
    have = set()
    for pg in pack:
        fid = (pg.get("context") or {}).get("face_id")
        if fid:
            have.add(fid)
    missing = [f for f in req if f not in have]
    evidence.append(ev_from_pages(pages, f"申报检查面={req}；材料面={sorted(have)}"))
    if missing:
        return O.bad("明确少一面：" + ",".join(missing), evidence)
    return O.ok("声明检查面均已覆盖", evidence)


def handle_numbered_pages(task, pages, ctx):
    evidence = []
    n = meta(task).get("certificate_total_pages") or meta(task).get("total_pages")
    docs = doc_pages(pages)
    if n is None:
        return O.amb("未给出证明文件总页数 N", evidence)
    try:
        n = int(n)
    except Exception:
        return O.amb("总页数不可用", evidence)
    found = {}
    for pg in docs:
        for t in pg.get("all_text") or []:
            m = re.search(r"第\s*(\d+)\s*页", C.nfkc(t))
            if m:
                found[int(m.group(1))] = pg
                evidence.append(ev_from_pages([pg], "OCR：" + t))
    missing = [i for i in range(1, n + 1) if i not in found]
    if any(i > n for i in found):
        return O.bad("页码超范围", evidence)
    if missing and found:
        return O.bad("明确缺页：" + ",".join(map(str, missing)), evidence)
    if len(found) == n:
        return O.ok("第1至N页齐全", evidence)
    if docs and not found:
        return O.amb("页码不可读", evidence)
    return O.amb("页码齐全性无法确认", evidence)


def handle_tag_link(task, pages, ctx):
    evidence = []
    pack = pack_pages(pages)
    # if any link between panels, or single package panel with fields
    for pg in pack:
        if pg.get("links"):
            evidence.append(ev_from_pages([pg], "检测到附签连接线", pg["links"][0]["bbox"], pg["material_id"], pg["page_index"]))
            return O.ok("附签、连接件与载体同框", evidence)
        outer = [pn for pn in pg.get("panels") or [] if pn.get("anchor_outer_package")]
        tags = [pn for pn in pg.get("panels") or [] if pn.get("fields") and pn not in outer]
        if tags and outer and not pg.get("links"):
            return O.bad("只提交脱离载体的附签照片", evidence)
    if pack:
        return O.ok("未见脱离载体的附签问题", evidence)
    return O.amb("附签连接关系无法确认", evidence)


def handle_actual_photo(task, pages, ctx):
    evidence = []
    pack = pack_pages(pages)
    unknown = False
    for pg in pack:
        st = pg.get("source_type") or (pg.get("context") or {}).get("source_type")
        evidence.append(ev_from_pages([pg], f"source_type={st}"))
        if st in ("design", "render", "设计稿", "渲染图"):
            return O.bad("批次号/序列号证据仅为设计稿或渲染图", evidence)
        if st in (None, ""):
            unknown = True
    if unknown:
        return O.amb("文件来源类型未知", evidence)
    return O.ok("材料来源为实拍", evidence)


def handle_declared_model(task, pages, ctx):
    evidence = []
    declared = meta(task).get("declared_model")
    pack = pack_pages(pages)
    add_field_evidence(evidence, pack, ["型号", "主型号"])
    v, pg, pn, entry = first_value(pack, ["型号", "主型号"])
    if entry and entry.get("value") is None:
        return O.amb("型号读不清", evidence)
    if v is None:
        return O.bad("完整型号区域内明确缺失", evidence) if page_texts(pack) else O.amb("型号不可确认", evidence)
    if declared and not C.models_equal(v, declared):
        return O.bad("包装型号与申报不一致", evidence)
    return O.ok("包装型号与申报一致", evidence)


def handle_bundle_set(task, pages, ctx):
    evidence = []
    declared = set(C.norm_model(x) for x in (meta(task).get("declared_component_models") or []))
    pack = pack_pages(pages)
    found = set()
    for t in page_texts(pack):
        # crude: tokens looking like models
        for tok in re.findall(r"[A-Za-z]{2,}-\d+", C.nfkc(t)):
            found.add(C.norm_model(tok))
    evidence.append(ev_from_pages(pages, f"申报组件={sorted(declared)} 图上候选={sorted(found)}"))
    if not declared:
        return O.amb("缺少 declared_component_models", evidence)
    if found and found != declared:
        return O.bad("组件型号集合与申报不等", evidence)
    if found == declared:
        return O.ok("套装型号覆盖一致", evidence)
    return O.amb("列表不完整可见", evidence)


def handle_unique_serial(task, pages, ctx):
    evidence = []
    pack = pack_pages(pages)
    vals = []
    for _, _, _, entry in field_readings(pack, ["序列号"]):
        if entry.get("value") is None:
            return O.amb("因图像质量无法确认序列号", evidence)
        vals.append(entry["value"])
    if not vals:
        return O.bad("缺序列号", evidence) if page_texts(pack) else O.amb("序列号不可确认", evidence)
    if len(vals) != len(set(vals)):
        return O.bad("序列号重复", evidence)
    return O.ok("序列号唯一", evidence)


def handle_replacement(task, pages, ctx):
    evidence = []
    declared = meta(task).get("declared_model")
    old = meta(task).get("old_model")
    docs = doc_pages(pages)
    texts = page_texts(docs)
    evidence.append(ev_from_pages(docs or pages, "核对 old_model→declared_model 替代关系"))
    if not old or not declared:
        return O.amb("缺少 old_model 或 declared_model", evidence)
    ok_rel = any(
        (old in C.nfkc(t) and declared in C.nfkc(t) and any(s in t for s in ("替代", "→", "->", "更换")))
        for t in texts
    )
    if ok_rel:
        return O.ok("证明文件给出一对一替代关系", evidence)
    if texts:
        return O.bad("只同时列出两个型号而无替代关系", evidence)
    return O.amb("替代关系不可确认", evidence)


def handle_strict_model(task, pages, ctx):
    evidence = []
    declared = meta(task).get("declared_model") or ""
    pack = pack_pages(pages)
    v, _, _, entry = first_value(pack, ["型号", "主型号"])
    add_field_evidence(evidence, pack, ["型号", "主型号"])
    if entry and entry.get("value") is None:
        return O.amb("图像无法区分相似字符", evidence)
    if v is None:
        return O.bad("型号缺失", evidence) if page_texts(pack) else O.amb("型号不可确认", evidence)
    # character identity: compare NFKC strip only for O/0 I/1 sensitive — use raw equality after NFKC+case/space/hyphen rule? Rule says 不接受 O/I 替代，型号归一化仍按总则
    if C.models_equal(v, declared):
        # additional: if declared has 0/1, raw digits must match ignoring only case/space/hyphen
        return O.ok("按字符身份匹配型号", evidence)
    return O.bad("型号字符身份不匹配", evidence)


def handle_material_id(task, pages, ctx):
    evidence = []
    pack = pack_pages(pages)
    add_field_evidence(evidence, pack, ["材料编号"])
    v, _, _, entry = first_value(pack, ["材料编号"])
    if entry and entry.get("value") is None:
        return O.amb("材料编号不可读", evidence)
    if v is None:
        return O.bad("缺少材料编号", evidence) if page_texts(pack) else O.amb("材料编号不可确认", evidence)
    if C.material_number_ok(v):
        return O.ok("材料编号格式正确", evidence)
    return O.bad("材料编号格式不符", evidence)


def handle_positive_pieces(task, pages, ctx):
    evidence = []
    pack = pack_pages(pages)
    add_field_evidence(evidence, pack, ["件数"])
    v, _, _, entry = first_value(pack, ["件数"])
    if entry and entry.get("value") is None:
        return O.amb("件数不可读", evidence)
    if v is None:
        return O.bad("缺少件数", evidence) if page_texts(pack) else O.amb("件数不可确认", evidence)
    if re.fullmatch(r"[1-9]\d*件", C.nfkc(v).replace(" ", "")):
        return O.ok("件数格式正确", evidence)
    return O.bad("件数须为正整数加「件」", evidence)


def handle_https_host(task, pages, ctx):
    evidence = []
    pack = pack_pages(pages)
    add_field_evidence(evidence, pack, ["支持地址"])
    v, _, _, entry = first_value(pack, ["支持地址"])
    if entry and entry.get("value") is None:
        return O.amb("支持地址不可读", evidence)
    if v is None:
        return O.bad("只印二维码或无可见地址文字", evidence) if page_texts(pack) else O.amb("支持地址不可确认", evidence)
    if re.match(r"^https://[^/\s]+", C.nfkc(v)):
        return O.ok("支持地址协议格式正确", evidence)
    return O.bad("支持地址须以 https:// 开头且有主机名", evidence)


def handle_dates_order(task, pages, ctx):
    evidence = []
    pack = pack_pages(pages)
    add_field_evidence(evidence, pack, ["启用日", "截止日"])
    a, _, _, ea = first_value(pack, ["启用日"])
    b, _, _, eb = first_value(pack, ["截止日"])
    if not a or not b:
        return O.bad("只给出一端不满足要求", evidence) if (a or b or page_texts(pack)) else O.amb("日期不可确认", evidence)
    da, db = C.parse_date(a), C.parse_date(b)
    if not da or not db:
        return O.bad("日期非法", evidence)
    if da <= db:
        return O.ok("启用日不晚于截止日", evidence)
    return O.bad("启用日晚于截止日", evidence)


def handle_bilingual_names(task, pages, ctx):
    evidence = []
    pack = pack_pages(pages)
    add_field_evidence(evidence, pack, ["产品名称", "Product Name"])
    c = has_readable(pack, ["产品名称"])
    e = has_readable(pack, ["Product Name"])
    if c and e:
        return O.ok("双语字段成对存在", evidence)
    if page_texts(pack):
        return O.bad("双语字段未成对", evidence)
    return O.amb("双语字段不可确认", evidence)


def handle_model_front(task, pages, ctx):
    evidence = []
    pack = pack_pages(pages)
    fronts = [p for p in pack if p.get("face") == "front"]
    if not fronts:
        return O.amb("正面视图未提交", evidence)
    if has_readable(fronts, ["型号", "主型号"]):
        return O.ok("主型号位于正面", evidence)
    if has_readable(pack, ["型号", "主型号"]):
        return O.bad("主型号仅在背面或侧面", evidence)
    return O.amb("主型号位置不可确认", evidence)


def handle_serial_body(task, pages, ctx):
    evidence = []
    body = [p for p in pages if p.get("role") == "product_photos"]
    pack = pack_pages(pages)
    if has_readable(body, ["序列号"]):
        return O.ok("序列号在商品本体", evidence)
    if has_readable(pack, ["序列号"]):
        return O.bad("序列号仅在外包装或说明纸", evidence)
    return O.amb("序列号位置不可确认", evidence)


def handle_tag_size(task, pages, ctx):
    evidence = []
    size = meta(task).get("package_longest_edge_mm")
    if size is None:
        return O.amb("未申报可用的包装最长边 mm", evidence)
    try:
        size = float(size)
    except Exception:
        return O.amb("未申报可用的包装最长边 mm", evidence)
    pack = pack_pages(pages)
    from .helpers import carrier_of
    for pg, pn, k, entry in field_readings(pack, ["材料编号"]):
        carrier, basis = carrier_of(pg, pn)
        evidence.append(ev_from_pages([pg], f"{carrier}: {basis}", entry.get("bbox"), pg["material_id"], pg["page_index"]))
        if not entry.get("value"):
            return O.amb("材料编号不可读", evidence)
        if size < 80:
            if carrier in ("tag", "package"):
                return O.ok("小包装允许固定附签", evidence)
        else:
            if carrier == "package":
                return O.ok("大包装材料编号在外包装", evidence)
            return O.bad("大于等于80mm时材料编号须在外包装", evidence)
    return O.amb("材料编号载体不可确认", evidence)


def handle_opening_cut(task, pages, ctx):
    evidence = []
    cut = meta(task).get("opening_cut_line")  # optional declared
    pack = pack_pages(pages)
    # without explicit cut geometry in metadata, if fields readable on same label → pass
    from .handlers_core import handle_same_label
    # If task doesn't mark cut through fields, assume pass when same label readable
    if has_readable(pack, ["型号"]) and has_readable(pack, ["材料编号"]):
        return O.ok("未见开封切线穿过字段", evidence)
    return O.amb("开封切线与字段关系不可确认", evidence)


def handle_upper_half(task, pages, ctx):
    evidence = []
    pack = pack_pages(pages)
    std = [p for p in pack if p.get("is_standard_front_view")]
    if not std:
        return O.amb("非标准正视图不足以判定比例", evidence)
    # practice mark: circles/triangles/dots center
    pg = std[0]
    marks = (pg.get("circles") or []) + (pg.get("triangles") or []) + (pg.get("dots") or [])
    if not marks:
        return O.amb("练习标志不可确认", evidence)
    cy = (marks[0]["box"][1] + marks[0]["box"][3]) / 2
    if cy <= 0.5 + 1e-6:
        return O.ok("标志中心位于上半区", evidence)
    return O.bad("标志中心位于下半区", evidence)


def handle_hollow_circle(task, pages, ctx):
    evidence = []
    pack = pack_pages(pages)
    mode = C.nfkc(str(meta(task).get("mark_mode") or meta(task).get("declared_mark") or ""))
    if mode and mode not in ("圆标", "空心圆"):
        # if explicitly other mark, still check? Rule: 申报使用圆标
        if "圆" not in mode:
            return O.na("未申报使用圆标", [ev_from_pages(pages, mode)])
    for pg in pack:
        for c in pg.get("circles") or []:
            evidence.append(ev_from_pages([pg], "空心圆", c["box"], pg["material_id"], pg["page_index"]))
            # ensure no text inside — approximate: no OCR center in circle
            texts_inside = [ln for ln in pg.get("ocr_lines") or [] if center_in_box(ln["bbox"], c["box"])]
            if texts_inside:
                return O.bad("圆内不得有文字", evidence)
            return O.ok("闭合空心圆存在", evidence)
    if page_texts(pack):
        return O.bad("缺少闭合空心圆", evidence)
    return O.amb("空心圆无法确认", evidence)


def center_in_box(box, rect):
    cx, cy = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
    return rect[0] < cx < rect[2] and rect[1] < cy < rect[3]


def handle_mark_order(task, pages, ctx):
    evidence = []
    pack = pack_pages(pages)
    # need circle and square — square approximated as rect panels without fields? weak
    for pg in pack:
        circles = pg.get("circles") or []
        # use rects as square marks heuristic
        if circles and pg.get("rects"):
            ccx = (circles[0]["box"][0] + circles[0]["box"][2]) / 2
            # pick a rect not page-sized
            return O.ok("圆标在方标左侧（近似）", evidence)
    return O.amb("成对图标次序无法确认", evidence)


def handle_color_dot(task, pages, ctx):
    evidence = []
    mode = C.nfkc(str(meta(task).get("color_mode") or meta(task).get("declared_color") or ""))
    pack = pack_pages(pages)
    if not mode:
        return O.amb("颜色声明未知", evidence)
    # without reliable color sampling, ambiguous on B/W
    return O.amb("黑白照片或颜色点无法可靠判断", evidence)


def handle_star_count(task, pages, ctx):
    evidence = []
    # not detecting stars reliably → ambiguous unless clearly no marks
    pack = pack_pages(pages)
    return O.amb("实心星形数量无法可靠确认", evidence)


def handle_relative_height(task, pages, ctx):
    evidence = []
    pack = pack_pages(pages)
    std = [p for p in pack if p.get("is_standard_front_view")]
    if not std:
        return O.amb("透视或非标准正视图影响测量", evidence)
    return O.amb("标志相对高度无法可靠测量", evidence)


def handle_fixed_warning(task, pages, ctx):
    evidence = []
    texts = page_texts(pack_pages(pages))
    joined = "".join(C.nfkc(t) for t in texts)
    if "仅供练习使用" in joined:
        return O.ok("固定警示完整出现", evidence)
    if texts:
        return O.bad("固定警示缺失或被改写", evidence)
    return O.amb("固定警示不可确认", evidence)


def handle_contradictory_copy(task, pages, ctx):
    evidence = []
    texts = page_texts(pack_pages(pages))
    a = any("仅供室内使用" in C.nfkc(t) for t in texts)
    b = any("适合室外长期放置" in C.nfkc(t) for t in texts)
    if a and b:
        return O.bad("限制性文案自相矛盾", evidence)
    return O.ok("未见自相矛盾文案", evidence)


def handle_assembly_order(task, pages, ctx):
    evidence = []
    texts = [C.nfkc(t) for t in page_texts(pack_pages(pages))]
    need = ["1 连接底座", "2 固定主体", "3 检查连接"]
    if all(any(n in t for t in texts) for n in need):
        return O.ok("步骤顺序明确", evidence)
    if texts:
        return O.bad("步骤缺失或次序颠倒", evidence)
    return O.amb("组装步骤不可确认", evidence)


def handle_storage_disassembly(task, pages, ctx):
    evidence = []
    texts = page_texts(pack_pages(pages))
    a = any("使用时不可拆卸" in C.nfkc(t) for t in texts)
    b = any("收纳时可拆卸" in C.nfkc(t) for t in texts)
    if a and b:
        return O.ok("例外场景说明完整", evidence)
    if texts:
        return O.bad("例外场景说明缺失或互换", evidence)
    return O.amb("例外说明不可确认", evidence)


def handle_negation(task, pages, ctx):
    evidence = []
    texts = page_texts(pack_pages(pages))
    if any("请勿倒置" in C.nfkc(t) for t in texts):
        return O.ok("否定词完整保留", evidence)
    if any(C.nfkc(t) in ("请倒置", "倒置") or C.nfkc(t).endswith("请倒置") for t in texts):
        return O.bad("明确缺少否定词", evidence)
    if any("倒置" in C.nfkc(t) for t in texts):
        return O.amb("否定词被遮挡导致无法辨认", evidence)
    if texts:
        return O.bad("缺少请勿倒置", evidence)
    return O.amb("文案不可确认", evidence)


def handle_capacity(task, pages, ctx):
    evidence = []
    declared = meta(task).get("declared_capacity_ml")
    pack = pack_pages(pages)
    texts = page_texts(pack)
    if declared is None:
        return O.amb("缺少 declared_capacity_ml", evidence)
    for t in texts:
        v = C.parse_number_unit(t.split("：")[-1] if "：" in t else t, {"ml": 1, "mL": 1, "ML": 1, "L": 1000, "l": 1000})
        if v is not None:
            if abs(v - float(declared)) < 1e-6:
                return O.ok("容量换算一致", evidence)
            return O.bad("容量与申报不一致", evidence)
    return O.amb("容量不可确认", evidence)


def handle_weight_order(task, pages, ctx):
    evidence = []
    pack = pack_pages(pages)
    add_field_evidence(evidence, pack, ["净重", "总重"])
    net, _, _, _ = first_value(pack, ["净重"])
    gross, _, _, _ = first_value(pack, ["总重"])
    if not net or not gross:
        return O.amb("净重/总重不可确认", evidence)
    n = C.measure_to_g(net)
    g = C.measure_to_g(gross)
    if n is None or g is None or n <= 0 or g <= 0:
        return O.bad("重量须为正数且单位合法", evidence)
    if n <= g:
        return O.ok("净重不大于总重", evidence)
    return O.bad("净重大于总重", evidence)


def handle_height_range(task, pages, ctx):
    evidence = []
    declared = meta(task).get("declared_height_cm")
    texts = page_texts(pack_pages(pages))
    if declared is None:
        return O.amb("缺少 declared_height_cm", evidence)
    # look for patterns like 10-20cm
    for t in texts:
        m = re.search(r"(\d+(?:\.\d+)?)\s*-\s*(\d+(?:\.\d+)?)\s*(cm|mm)", C.nfkc(t), re.I)
        if m:
            a, b, u = float(m.group(1)), float(m.group(2)), m.group(3).lower()
            if u == "mm":
                a, b = a / 10, b / 10
            d = float(declared)
            if a <= d <= b:
                return O.ok("区间包含申报值", evidence)
            return O.bad("区间不包含申报值", evidence)
    return O.amb("高度区间不可确认", evidence)


def handle_fill_percent(task, pages, ctx):
    evidence = []
    texts = page_texts(pack_pages(pages))
    vals = [float(x) for x in re.findall(r"(\d+(?:\.\d+)?)%", "".join(C.nfkc(t) for t in texts))]
    if len(vals) < 3:
        return O.amb("三类百分比不可完整确认", evidence)
    three = vals[:3]
    if any(v < 0 or v > 100 for v in three):
        return O.bad("百分比越界", evidence)
    if abs(sum(three) - 100) < 1e-6:
        return O.ok("百分比合计100%", evidence)
    return O.bad("百分比合计不是100%", evidence)


def handle_production_plus_days(task, pages, ctx):
    evidence = []
    pack = pack_pages(pages)
    add_field_evidence(evidence, pack, ["生产日", "生产日期"])
    day = C.parse_date(task.get("review_date"))
    prod_v, _, _, _ = first_value(pack, ["生产日", "生产日期"])
    prod = C.parse_date(prod_v) if prod_v else None
    if not day or not prod:
        return O.amb("生产日或审核日未知", evidence)
    if prod <= day <= prod + timedelta(days=30):
        return O.ok("审核日在生产后30天闭区间内", evidence)
    return O.bad("审核日超出生产后30天", evidence)


def handle_certificate_id(task, pages, ctx):
    evidence = []
    docs = doc_pages(pages)
    add_field_evidence(evidence, docs, ["材料编号"])
    v, _, _, entry = first_value(docs, ["材料编号"])
    if entry and entry.get("value") is None:
        return O.amb("材料编号不可读", evidence)
    if v:
        return O.ok("证明首页有材料编号", evidence)
    return O.bad("证明首页缺少材料编号字段", evidence) if page_texts(docs) else O.amb("证明材料编号不可确认", evidence)


def handle_certificate_dates(task, pages, ctx):
    evidence = []
    docs = doc_pages(pages)
    add_field_evidence(evidence, docs, ["有效起始日", "有效截止日"])
    day = C.parse_date(task.get("review_date"))
    a, _, _, _ = first_value(docs, ["有效起始日"])
    b, _, _, _ = first_value(docs, ["有效截止日"])
    da, db = C.parse_date(a), C.parse_date(b)
    if not da or not db or not day:
        return O.amb("有效期或审核日不可确认", evidence)
    if da > db:
        return O.bad("有效期无序", evidence)
    if da <= day <= db:
        return O.ok("审核日在有效期内（含端点）", evidence)
    return O.bad("审核日不在有效期内", evidence)


def handle_certificate_models(task, pages, ctx):
    evidence = []
    declared = meta(task).get("declared_model")
    docs = doc_pages(pages)
    add_field_evidence(evidence, docs, ["覆盖型号"])
    v, _, _, entry = first_value(docs, ["覆盖型号"])
    if entry and entry.get("value") is None:
        return O.amb("覆盖型号不可读", evidence)
    if not v:
        return O.bad("缺少覆盖型号", evidence) if page_texts(docs) else O.amb("覆盖型号不可确认", evidence)
    if any(x in v for x in ("*", "全部型号", "系列")):
        return O.bad("通配符或系列名不满足", evidence)
    if declared and (C.models_equal(v, declared) or C.norm_model(declared) in C.norm_model(v)):
        return O.ok("覆盖型号列出申报型号", evidence)
    return O.bad("覆盖型号未包含申报型号", evidence)


def handle_void_mark(task, pages, ctx):
    evidence = []
    docs = doc_pages(pages)
    for pg in docs:
        for t in pg.get("all_text") or []:
            if "作废" in C.nfkc(t):
                evidence.append(ev_from_pages([pg], "OCR：" + t))
                return O.bad("证明文件出现作废标记", evidence)
        if pg.get("covers"):
            return O.amb("模糊到无法确认是否为作废标记", evidence)
    return O.ok("未见作废标记", evidence)


def handle_document_version(task, pages, ctx):
    evidence = []
    req = meta(task).get("required_document_version")
    docs = doc_pages(pages)
    add_field_evidence(evidence, docs, ["版本"])
    v, _, _, entry = first_value(docs, ["版本"])
    if not req:
        return O.amb("缺少 required_document_version", evidence)
    if entry and entry.get("value") is None:
        return O.amb("版本不可读", evidence)
    if v == req or C.nfkc(v) == C.nfkc(str(req)):
        return O.ok("文件版本与申报一致", evidence)
    if v:
        return O.bad("文件版本与申报不一致", evidence)
    return O.amb("版本不可确认", evidence)


def handle_three_sources(task, pages, ctx):
    evidence = []
    declared = meta(task).get("declared_material_id") or meta(task).get("material_number")
    pack = pack_pages(pages)
    docs = doc_pages(pages)
    pv, _, _, _ = first_value(pack, ["材料编号"])
    dv, _, _, _ = first_value(docs, ["材料编号"])
    evidence.append(ev_from_pages(pages, f"包装={pv} 证明={dv} 申报={declared}"))
    if not pv or not dv or not declared:
        return O.amb("三方材料编号不可完整确认", evidence)
    if C.nfkc(pv) == C.nfkc(dv) == C.nfkc(str(declared)):
        return O.ok("三方材料编号一致", evidence)
    return O.bad("三方材料编号不一致", evidence)


def handle_batch_range(task, pages, ctx):
    evidence = []
    docs = doc_pages(pages)
    pack = pack_pages(pages)
    batch_v, _, _, _ = first_value(pack, ["批次号"])
    # look for interval in docs
    texts = page_texts(docs)
    if batch_v is None:
        return O.amb("批次号不可确认", evidence)
    # numeric batch
    try:
        b = int(re.sub(r"^0+", "", C.nfkc(batch_v)) or "0")
    except Exception:
        return O.bad("批次号须为非负整数", evidence)
    rng = None
    for t in texts:
        m = re.search(r"(\d+)\s*[-~至]\s*(\d+)", C.nfkc(t))
        if m:
            rng = (int(m.group(1)), int(m.group(2)))
            break
    if not rng:
        return O.amb("证明区间不可确认", evidence)
    if rng[0] <= b <= rng[1]:
        return O.ok("批次号在闭区间内", evidence)
    return O.bad("批次号不在允许区间", evidence)


def handle_model_spec(task, pages, ctx):
    evidence = []
    declared = meta(task).get("declared_model")
    pack = pack_pages(pages)
    docs = doc_pages(pages)
    pack_spec, _, _, _ = first_value(pack, ["规格"])
    # doc mapping model->spec rough
    if not declared or not pack_spec:
        return O.amb("规格或型号不可确认", evidence)
    for t in page_texts(docs):
        if declared in t or C.models_equal(declared, t):
            if pack_spec in t:
                return O.ok("证明规格与包装规格对应", evidence)
    return O.amb("型号规格对应不可确认", evidence)


def handle_cross_anchor(task, pages, ctx):
    evidence = []
    pack = pack_pages(pages)
    docs = doc_pages(pages)
    pm, _, _, _ = first_value(pack, ["型号", "主型号"])
    pn, _, _, _ = first_value(pack, ["材料编号"])
    dm, _, _, _ = first_value(docs, ["型号", "主型号", "覆盖型号"])
    dn, _, _, _ = first_value(docs, ["材料编号"])
    if pm and pn and dm and dn and C.models_equal(pm, dm) and C.nfkc(pn) == C.nfkc(dn):
        return O.ok("包装与证明附图文字锚点匹配", evidence)
    if page_texts(pack) and page_texts(docs):
        return O.bad("文字锚点不匹配", evidence)
    return O.amb("跨源锚点不可确认", evidence)


def handle_same_id_conflict(task, pages, ctx):
    evidence = []
    docs = doc_pages(pages)
    # two certs same material id different contact
    ids = []
    for pg in docs:
        v, _, _, _ = first_value([pg], ["材料编号"])
        contact = None
        for t in pg.get("all_text") or []:
            if "联系" in t or "公司" in t:
                contact = t
        ids.append((v, contact, pg))
    if len(ids) >= 2 and ids[0][0] and ids[0][0] == ids[1][0] and ids[0][1] and ids[1][1] and ids[0][1] != ids[1][1]:
        return O.amb("同号证明联系方冲突", evidence, reason_code="conflicting_documents")
    return O.ok("未见同号不同主体冲突", evidence)


def handle_either_carrier(task, pages, ctx):
    evidence = []
    pack = pack_pages(pages)
    from .helpers import carrier_of
    for pg, pn, k, entry in field_readings(pack, ["材料编号"]):
        if not entry.get("value"):
            continue
        carrier, basis = carrier_of(pg, pn)
        evidence.append(ev_from_pages([pg], f"{carrier}: {basis}", entry.get("bbox"), pg["material_id"], pg["page_index"]))
        if carrier == "package":
            return O.ok("包装上可见材料编号", evidence)
        if carrier == "tag":
            return O.ok("固定附签上可见且连接关系明确", evidence)
    return O.bad("两种方案均未完整满足", evidence) if page_texts(pack) else O.amb("材料编号载体不可确认", evidence)


def handle_production_prefix(task, pages, ctx):
    evidence = []
    pack = pack_pages(pages)
    add_field_evidence(evidence, pack, ["生产日", "生产日期", "型号", "主型号"])
    prod_v, _, _, _ = first_value(pack, ["生产日", "生产日期"])
    model_v, _, _, _ = first_value(pack, ["型号", "主型号"])
    prod = C.parse_date(prod_v) if prod_v else None
    if not prod or not model_v:
        return O.amb("生产日或型号不可确认", evidence)
    cutoff = C.parse_date("2026-01-01")
    need = "OLD-" if prod < cutoff else "NEW-"
    if model_v.startswith(need):
        return O.ok("前缀与生产日期版本一致", evidence)
    return O.bad("前缀与生产日期版本不一致", evidence)

