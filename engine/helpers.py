"""通用规则处理器：注册表里的 operator → 函数。
取证用 evidence.observe_task；比较用 compare；输出用 outcome。
不把公开金标写进逻辑。"""
from __future__ import annotations

import re
from datetime import date

from . import compare as C
from . import outcome as O
from .evidence import center_in, union_box


def ev_from_pages(pages, fact, bbox=None, material_id=None, page_index=None):
    if material_id is None and pages:
        material_id = pages[0]["material_id"]
        page_index = pages[0]["page_index"]
    e = {"material_id": material_id, "page_index": page_index, "fact": fact}
    if bbox is not None:
        e["bbox"] = [round(float(x), 6) for x in bbox]
    return e


def pack_pages(pages):
    return [p for p in pages if p.get("role") in ("package_photos", "tag_photos", "product_photos")]


def doc_pages(pages):
    return [p for p in pages if p.get("role") == "certificate_pages"]


def all_fields(pages, names):
    """Yield (page, panel, name, entry)."""
    names = set(names)
    for pg in pages:
        for pn in pg.get("panels") or []:
            for k, entry in (pn.get("fields") or {}).items():
                if k in names:
                    yield pg, pn, k, entry


def field_readings(pages, names):
    return list(all_fields(pages, names))


def first_value(pages, names):
    for pg, pn, k, entry in all_fields(pages, names):
        if entry.get("value"):
            return entry["value"], pg, pn, entry
        if entry.get("cover"):
            return None, pg, pn, entry  # present but covered
    return None, None, None, None


def has_readable(pages, names):
    for pg, pn, k, entry in all_fields(pages, names):
        if entry.get("value"):
            return True
    return False


def has_covered_only(pages, names):
    seen = False
    for pg, pn, k, entry in all_fields(pages, names):
        seen = True
        if entry.get("value"):
            return False
        if entry.get("cover") or entry.get("value") is None:
            continue
    return seen


def carrier_of(page, panel):
    """Infer package vs tag using 外包装 anchor + link, same idea as 08 B001."""
    if panel.get("synthetic"):
        return "package", "无独立边框，按外包装路径处理"
    outer = [pn for pn in page.get("panels") or [] if pn.get("anchor_outer_package")]
    if not outer:
        return "package", "未见独立外包装锚点，按外包装标签处理"
    op = outer[0]
    if panel is op:
        return "package", "字段所在矩形含「外包装」"
    links = page.get("links") or []
    for lk in links:
        if sorted(lk["rects"]) == sorted([panel["rect_index"], op["rect_index"]]):
            return "tag", "标签矩形与外包装矩形之间有连接线"
    return "separate_no_link", "与外包装分离且无连接线"


def page_texts(pages):
    out = []
    for p in pages:
        out.extend(p.get("all_text") or [])
    return out


def meta(task):
    return task.get("metadata") or {}


def add_field_evidence(evidence, pages, names):
    for pg, pn, k, entry in all_fields(pages, names):
        fact = entry["line"] if entry.get("value") is not None else (k + "：值被遮挡或未读出")
        bbox = union_box(entry["bbox"], entry["cover"]) if entry.get("cover") else entry["bbox"]
        evidence.append(ev_from_pages([pg], fact, bbox, pg["material_id"], pg["page_index"]))

