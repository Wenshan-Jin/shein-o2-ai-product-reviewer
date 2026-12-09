"""证据插件：引用合法性核验 + 独立重读源图做文本事实支撑检查。
分列：支持 / 不支持 / 无法用文本核实。形状/载体/连接线等非文本事实归「无法用文本核实」。"""
from __future__ import annotations

import re
import sys
import unicodedata
from pathlib import Path

PLUGIN_ID = "evidence"
PLUGIN_VERSION = "1.0.0"

# 非文本事实关键词（OCR 文本无法核实）
NON_TEXT_FACT_PATTERNS = [
    r"载体判断",
    r"连接线",
    r"矩形",
    r"外包装锚点",
    r"三角形|三角标",
    r"空心圆",
    r"实心点",
    r"遮挡|被遮挡",
    r"像素",
    r"边框",
    r"scenario\.",
    r"申报",
    r"矩阵",
    r"黑点|斜纹",
    r"箭头",
    r"任一允许位置",
    r"没有型号",
    r"未解析到",
    r"尝试矩阵还原",
    r"适用条件",
    r"不依赖较小",
    r"不能猜较小",
    r"规则缺口",
    r"完整标签明确",
    r"包装与文件",
    r"同号冲突",
    r"证明文件",
    r"检测到",
]


def _is_json_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _bbox_ok(b) -> bool:
    if not isinstance(b, list) or len(b) != 4:
        return False
    if any(isinstance(x, bool) or not isinstance(x, (int, float)) for x in b):
        return False
    x1, y1, x2, y2 = [float(x) for x in b]
    return 0.0 <= x1 < x2 <= 1.0 and 0.0 <= y1 < y2 <= 1.0


def _nfkc(s: str) -> str:
    return unicodedata.normalize("NFKC", s or "").strip()


def _non_text_fact(fact: str) -> bool:
    f = fact or ""
    for pat in NON_TEXT_FACT_PATTERNS:
        if re.search(pat, f):
            return True
    return False


def _extract_expected_text(fact: str) -> str | None:
    """从 fact 里抽出可用于 OCR 比对的文本。如「型号：EDU-753」→ 含 EDU-753 / 型号。"""
    f = _nfkc(fact)
    if not f:
        return None
    if _non_text_fact(f):
        return None
    return f


def _ocr_crop_texts(image_path: Path, bbox, pad: float = 0.02):
    """独立重读源图：整图 OCR + 可选 bbox 邻域过滤。"""
    from plugins.evidence_ocr_util import ocr_all_lines, filter_nearby
    lines = ocr_all_lines(image_path)
    if bbox and _bbox_ok(bbox):
        return filter_nearby(lines, bbox, pad=pad)
    return lines


def _text_supports(fact: str, ocr_lines: list) -> str:
    """返回 supported / not_supported / unverifiable_by_text。"""
    if _non_text_fact(fact):
        return "unverifiable_by_text"
    expected = _extract_expected_text(fact)
    if expected is None:
        return "unverifiable_by_text"
    blob = " ".join(L["text"] for L in ocr_lines)
    # 抽 fact 中冒号后的值与整句
    val = None
    if "：" in expected:
        val = expected.split("：", 1)[1].strip()
    elif ":" in expected:
        val = expected.split(":", 1)[1].strip()
    # 支持：OCR 中出现关键值或较长子串
    candidates = []
    if val:
        candidates.append(val)
    # 去掉字段名后的剩余
    compact = re.sub(r"^(型号|主型号|材料编号|覆盖型号|批次号|序列号|有效起始日|有效截止日|件数|标称重量|重量|净重|产品名称|Product Name|支持地址|启用日|截止日|签发日|签发日期|版本|生产日|生产日期|可调高度|规格)\s*[:：]?\s*", "", expected)
    if compact and compact != expected:
        candidates.append(compact)
    candidates.append(expected)
    for c in candidates:
        c2 = _nfkc(c)
        if len(c2) >= 2 and c2 in blob:
            return "supported"
        # 宽松：去空格比较
        if len(c2) >= 2 and c2.replace(" ", "") in blob.replace(" ", ""):
            return "supported"
    # OCR 完全空 → 无法核实；有字但对不上 → 不支持
    if not blob.strip():
        return "unverifiable_by_text"
    return "not_supported"


def _check_ref_legality(ev: dict, task: dict) -> list:
    """引用合法性；不存在材料与坐标错误分开报，不静默修正。"""
    issues = []
    if not isinstance(ev, dict):
        return ["evidence_not_object"]
    if not {"material_id", "page_index", "fact"} <= set(ev.keys()):
        issues.append("missing_required_evidence_fields")
        return issues
    mid = ev.get("material_id")
    page = ev.get("page_index")
    fact = ev.get("fact")
    if not isinstance(mid, str) or not mid.strip():
        issues.append("invalid_material_id")
    if isinstance(page, bool) or not isinstance(page, int):
        issues.append("page_index_not_json_integer")
    if not isinstance(fact, str) or not fact.strip():
        issues.append("empty_fact")

    materials = {m["material_id"]: m for m in task.get("materials") or []}
    if isinstance(mid, str) and mid not in materials:
        issues.append("material_id_not_in_input")
    elif isinstance(mid, str) and mid in materials:
        m = materials[mid]
        if _is_json_int(page) and page != m.get("page_index"):
            issues.append("page_index_mismatch_with_source")

    if "bbox" in ev:
        if ev["bbox"] is None:
            issues.append("bbox_null")
        elif not _bbox_ok(ev["bbox"]):
            # 细分
            b = ev["bbox"]
            if not isinstance(b, list) or len(b) != 4:
                issues.append("bbox_shape_invalid")
            elif any(isinstance(x, bool) for x in b):
                issues.append("bbox_boolean_coordinate")
            else:
                try:
                    x1, y1, x2, y2 = [float(x) for x in b]
                    if not (0 <= x1 <= 1 and 0 <= y1 <= 1 and 0 <= x2 <= 1 and 0 <= y2 <= 1):
                        issues.append("bbox_out_of_range")
                    elif x1 >= x2 or y1 >= y2:
                        issues.append("bbox_empty_or_reversed")
                    else:
                        issues.append("invalid_bbox")
                except (TypeError, ValueError):
                    issues.append("bbox_non_numeric")
    return issues


def evaluate(inputs, outputs, references, context):
    tasks = {t["audit_unit_id"]: t for t in inputs if isinstance(t, dict) and t.get("audit_unit_id")}
    # 图片根目录：任务 JSONL 所在目录（协议：相对路径相对任务 JSONL 目录）
    input_dir = Path((context or {}).get("input_dir") or ".")
    if (context or {}).get("inputs_path"):
        input_dir = Path(context["inputs_path"]).resolve().parent

    diagnostics = []
    errors = []
    counts = {
        "evidence_total": 0,
        "ref_legal": 0,
        "ref_illegal": 0,
        "content_supported": 0,
        "content_not_supported": 0,
        "content_unverifiable_by_text": 0,
        "skipped_illegal_no_content_check": 0,
    }

    # OCR 缓存：同一图片不重复跑
    ocr_cache = {}

    for pred in outputs:
        if not isinstance(pred, dict):
            continue
        uid = pred.get("audit_unit_id")
        task = tasks.get(uid)
        unit_diag = {
            "audit_unit_id": uid,
            "rule_id": pred.get("rule_id"),
            "rule_version": pred.get("rule_version"),
            "evidence_items": [],
        }
        if not task:
            unit_diag["issues"] = ["prediction_audit_unit_not_in_inputs"]
            diagnostics.append(unit_diag)
            continue

        for idx, ev in enumerate(pred.get("evidence") or []):
            counts["evidence_total"] += 1
            item = {"index": idx, "fact": (ev or {}).get("fact") if isinstance(ev, dict) else None}
            legality = _check_ref_legality(ev, task)
            item["ref_issues"] = legality
            if legality:
                counts["ref_illegal"] += 1
                item["ref_legal"] = False
                item["content_verdict"] = "skipped_illegal_reference"
                counts["skipped_illegal_no_content_check"] += 1
                unit_diag["evidence_items"].append(item)
                continue

            counts["ref_legal"] += 1
            item["ref_legal"] = True

            # 独立重读源图
            mid = ev["material_id"]
            mat = next(m for m in task["materials"] if m["material_id"] == mid)
            rel = mat["relative_path"]
            img_path = (input_dir / rel).resolve()
            try:
                img_path.relative_to(input_dir.resolve())
            except ValueError:
                item["content_verdict"] = "unverifiable_by_text"
                item["content_detail"] = "unsafe_or_out_of_root_path"
                counts["content_unverifiable_by_text"] += 1
                unit_diag["evidence_items"].append(item)
                continue

            if not img_path.is_file():
                item["content_verdict"] = "unverifiable_by_text"
                item["content_detail"] = "source_image_missing"
                counts["content_unverifiable_by_text"] += 1
                unit_diag["evidence_items"].append(item)
                continue

            cache_key = str(img_path)
            if cache_key not in ocr_cache:
                try:
                    from plugins.evidence_ocr_util import ocr_all_lines
                    ocr_cache[cache_key] = ocr_all_lines(img_path)
                except Exception as e:
                    ocr_cache[cache_key] = {"_error": str(e)}

            cached = ocr_cache[cache_key]
            if isinstance(cached, dict) and "_error" in cached:
                item["content_verdict"] = "unverifiable_by_text"
                item["content_detail"] = f"ocr_failed:{cached['_error'][:200]}"
                counts["content_unverifiable_by_text"] += 1
                unit_diag["evidence_items"].append(item)
                continue

            try:
                from plugins.evidence_ocr_util import filter_nearby
                lines = filter_nearby(cached, ev.get("bbox")) if ev.get("bbox") else cached
            except Exception as e:
                item["content_verdict"] = "unverifiable_by_text"
                item["content_detail"] = f"ocr_failed:{e}"[:240]
                counts["content_unverifiable_by_text"] += 1
                unit_diag["evidence_items"].append(item)
                continue

            verdict = _text_supports(ev.get("fact") or "", lines)
            item["content_verdict"] = verdict
            item["ocr_nearby_preview"] = [L["text"] for L in lines[:8]]
            if verdict == "supported":
                counts["content_supported"] += 1
            elif verdict == "not_supported":
                counts["content_not_supported"] += 1
            else:
                counts["content_unverifiable_by_text"] += 1
            unit_diag["evidence_items"].append(item)

        diagnostics.append(unit_diag)

    # 证据支持率：支持 / (支持+不支持)；无法用文本核实不进分母
    denom = counts["content_supported"] + counts["content_not_supported"]
    support_rate = (counts["content_supported"] / denom) if denom else None

    metrics = {
        "evidence_total": counts["evidence_total"],
        "ref_legal_count": counts["ref_legal"],
        "ref_illegal_count": counts["ref_illegal"],
        "content_supported": counts["content_supported"],
        "content_not_supported": counts["content_not_supported"],
        "content_unverifiable_by_text": counts["content_unverifiable_by_text"],
        "skipped_illegal_no_content_check": counts["skipped_illegal_no_content_check"],
        "text_support_rate": support_rate,
        "text_support_rate_definition": "content_supported / (content_supported + content_not_supported); unverifiable_by_text excluded from denominator",
        "note": "引用合法性与内容核实分开统计；形状/载体/连接线等归 unverifiable_by_text。",
    }

    return {
        "plugin_id": PLUGIN_ID,
        "plugin_version": PLUGIN_VERSION,
        "input_schema_version": "1.3.1",
        "metrics": metrics,
        "diagnostics": diagnostics,
        "errors": errors,
    }


evidence = evaluate
