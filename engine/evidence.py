"""共享取证原语：RapidOCR 读字读框 + 像素形状（矩形/连接线/遮挡/三角/圆/实心点）。"""
from __future__ import annotations

import hashlib
import re
import unicodedata
from pathlib import Path

import cv2
import numpy as np
from PIL import Image

_engine = None

KNOWN_LABELS = [
    "覆盖型号", "材料编号", "有效起始日", "有效截止日", "型号", "主型号", "兼容型号",
    "批次号", "序列号", "件数", "支持地址", "启用日", "截止日", "产品名称", "Product Name",
    "标称重量", "重量", "净重", "总重", "签发日", "签发日期", "版本", "生产日", "生产日期",
    "可调高度", "规格",
]


def ocr_engine():
    global _engine
    if _engine is None:
        from rapidocr import RapidOCR
        _engine = RapidOCR(params={"Global.log_level": "error"})
    return _engine


def sha256(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def norm_box(quad, w, h):
    xs = [float(p[0]) for p in quad]
    ys = [float(p[1]) for p in quad]
    c = lambda v: round(max(0.0, min(1.0, v)), 6)
    return [c(min(xs) / w), c(min(ys) / h), c(max(xs) / w), c(max(ys) / h)]


def ocr_lines(path):
    with Image.open(path) as im:
        w, h = im.size
    res = ocr_engine()(str(path))
    lines = []
    if res.txts is not None:
        for txt, s, q in zip(res.txts, res.scores, res.boxes):
            lines.append({"text": txt, "confidence": round(float(s), 4), "bbox": norm_box(q, w, h)})
    return lines



def detect_shapes(path):
    """矩形边框、连接线、灰色遮挡、三角形、空心圆、实心点。只看像素。"""
    im = np.array(Image.open(path).convert("RGB")).astype(int)
    H, W = im.shape[:2]
    dark = im.max(axis=2) <= 140
    hk = cv2.getStructuringElement(cv2.MORPH_RECT, (max(3, int(W * 0.05)), 1))
    vk = cv2.getStructuringElement(cv2.MORPH_RECT, (1, max(3, int(H * 0.05))))
    d8 = dark.astype(np.uint8) * 255
    grid = cv2.bitwise_or(cv2.morphologyEx(d8, cv2.MORPH_OPEN, hk), cv2.morphologyEx(d8, cv2.MORPH_OPEN, vk)) > 0
    g = cv2.dilate(grid.astype(np.uint8), np.ones((3, 3), np.uint8))
    cnts, _ = cv2.findContours(g, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    boxes = []
    for c in cnts:
        x, y, w, h = cv2.boundingRect(c)
        if w > 0.03 * W and h > 0.02 * H:
            b = [round(x / W, 6), round(y / H, 6), round((x + w) / W, 6), round((y + h) / H, 6)]
            if any(max(abs(b[i] - o[i]) for i in range(4)) < 0.012 for o in boxes):
                continue
            boxes.append(b)
    boxes.sort(key=lambda b: (b[2] - b[0]) * (b[3] - b[1]))
    page_frame = boxes[-1] if boxes else None
    inner = boxes[:-1]

    strokes = dark & ~cv2.dilate(grid.astype(np.uint8), np.ones((3, 3), np.uint8)).astype(bool)
    n, lab, stats, _ = cv2.connectedComponentsWithStats(strokes.astype(np.uint8), connectivity=8)

    def border_zone(r, pad=6):
        x1, y1, x2, y2 = int(round(r[0] * W)), int(round(r[1] * H)), int(round(r[2] * W)), int(round(r[3] * H))
        m = np.zeros_like(dark, bool)
        m[max(0, y1 - pad):y2 + pad, max(0, x1 - pad):x2 + pad] = True
        inner_m = np.zeros_like(dark, bool)
        inner_m[y1 + pad:max(y1 + pad, y2 - pad), x1 + pad:max(x1 + pad, x2 - pad)] = True
        return m & ~inner_m

    links = []
    for i in range(len(inner)):
        for j in range(i + 1, len(inner)):
            za, zb = border_zone(inner[i]), border_zone(inner[j])
            for k in range(1, n):
                if stats[k, cv2.CC_STAT_AREA] < 20:
                    continue
                comp = lab == k
                dil = cv2.dilate(comp.astype(np.uint8), np.ones((9, 9), np.uint8)).astype(bool)
                if (dil & za & grid).any() and (dil & zb & grid).any():
                    x, y, w, h, _ = stats[k]
                    links.append({"rects": [i, j], "bbox": [round(x / W, 6), round(y / H, 6), round((x + w) / W, 6), round((y + h) / H, 6)]})

    mn, mx = im.min(axis=2), im.max(axis=2)
    gray = ((mn >= 100) & (mx <= 185) & ((mx - mn) < 25)).astype(np.uint8)
    n2, lab2, stats2, _ = cv2.connectedComponentsWithStats(gray, connectivity=4)
    covers = []
    for k in range(1, n2):
        x, y, w, h, a = stats2[k]
        if a > 300 and w > 20 and h > 10 and a / (w * h) > 0.8:
            covers.append([round(x / W, 6), round(y / H, 6), round((x + w) / W, 6), round((y + h) / H, 6)])

    # 三角形 / 空心圆 / 实心点：只看像素
    gray8 = im.max(axis=2).astype(np.uint8)
    edge = cv2.Canny(gray8, 60, 160)
    edge = cv2.dilate(edge, np.ones((3, 3), np.uint8))
    cnt_edge, _ = cv2.findContours(edge, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    triangles, circles, dots = [], [], []
    for c in cnt_edge:
        area = float(cv2.contourArea(c))
        if area < 200:
            continue
        peri = cv2.arcLength(c, True)
        if peri < 1:
            continue
        x, y, w, h = cv2.boundingRect(c)
        if w < 0.04 * W or h < 0.04 * H or w > 0.55 * W or h > 0.55 * H:
            continue
        box = [round(x / W, 6), round(y / H, 6), round((x + w) / W, 6), round((y + h) / H, 6)]
        tri_hit = False
        for eps in (0.04, 0.05, 0.06, 0.08):
            approx = cv2.approxPolyDP(c, eps * peri, True)
            if len(approx) == 3 and cv2.isContourConvex(approx):
                triangles.append({"box": box, "area": area})
                tri_hit = True
                break
        if tri_hit:
            continue
        circularity = 4 * np.pi * area / (peri * peri + 1e-6)
        if 0.55 <= circularity <= 1.35 and 150 < area < 0.05 * W * H:
            mask = np.zeros((H, W), np.uint8)
            cv2.drawContours(mask, [c], -1, 255, -1)
            er = cv2.erode(mask, np.ones((5, 5), np.uint8))
            inner_px = im[er > 0]
            if len(inner_px) == 0:
                continue
            if float(inner_px.mean()) > 180:
                circles.append({"box": box, "area": area, "hollow": True})
            elif area < 2500 and w < 0.08 * W and h < 0.08 * H:
                dots.append({"box": box, "area": area})
    n3, lab3, stats3, _ = cv2.connectedComponentsWithStats((im.max(axis=2) <= 90).astype(np.uint8), connectivity=8)
    for k in range(1, n3):
        x, y, w, h, a = stats3[k]
        if 30 <= a <= 1200 and 0.5 <= w / max(h, 1) <= 2.0 and w < 0.06 * W and h < 0.06 * H:
            box = [round(x / W, 6), round(y / H, 6), round((x + w) / W, 6), round((y + h) / H, 6)]
            if not any(max(abs(box[i] - d["box"][i]) for i in range(4)) < 0.01 for d in dots):
                dots.append({"box": box, "area": float(a)})

    return {
        "page_frame": page_frame,
        "rects": inner,
        "links": links,
        "covers": covers,
        "triangles": triangles,
        "circles": circles,
        "dots": dots,
    }


def center_in(box, rect):
    cx, cy = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
    return rect[0] < cx < rect[2] and rect[1] < cy < rect[3]


def union_box(a, b):
    return [min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3])]


def parse_field(text):
    t = unicodedata.normalize("NFKC", text).strip()
    for sep in ("：", ":"):
        if sep in t:
            k, v = t.split(sep, 1)
            k, v = k.strip(), v.strip()
            if k in ("型亏", "型导", "型弓", "型简"):
                k = "型号"
            if k in KNOWN_LABELS:
                return k, (v if v else None)
    if t == "外包装":
        return "外包装", ""
    # bare known labels without value
    if t in KNOWN_LABELS:
        return t, None
    return None


def observe_task(task, input_dir: Path):
    pages = []
    for mat in task["materials"]:
        p = (input_dir / mat["relative_path"]).resolve()
        page = {
            "material_id": mat["material_id"],
            "role": mat["role"],
            "page_index": mat["page_index"],
            "relative_path": mat["relative_path"],
        }
        ctx = (task.get("metadata") or {}).get("material_context") or {}
        page["context"] = ctx.get(mat["material_id"], {})
        page["face"] = page["context"].get("face_id")
        page["source_type"] = page["context"].get("source_type")
        page["is_standard_front_view"] = page["context"].get("is_standard_front_view")
        page["abs_path"] = str(p)
        page["image_path"] = str(p)
        if not p.exists():
            page["error"] = "源图路径无法访问：" + mat["relative_path"]
            pages.append(page)
            continue
        page["image_sha256"] = sha256(p)
        lines = ocr_lines(p)
        shapes = detect_shapes(p)
        rects = shapes["rects"]
        panels = [{"rect_index": i, "box": r, "texts": [], "fields": {}, "anchor_outer_package": False} for i, r in enumerate(rects)]
        loose = []
        for ln in lines:
            idx = next((i for i, r in enumerate(rects) if center_in(ln["bbox"], r)), None)
            if idx is None:
                loose.append(ln)
                # still parse fields on loose lines into a virtual panel later
                continue
            panels[idx]["texts"].append(ln)
            f = parse_field(ln["text"])
            if f is None:
                continue
            k, v = f
            if k == "外包装":
                panels[idx]["anchor_outer_package"] = True
                continue
            if k in panels[idx]["fields"]:
                continue
            entry = {"value": v, "line": ln["text"], "bbox": ln["bbox"], "confidence": ln["confidence"], "cover": None}
            if v is None:
                lb = ln["bbox"]
                for cv in shapes["covers"]:
                    if cv[0] >= lb[2] - 0.01 and not (cv[3] < lb[1] or cv[1] > lb[3]):
                        entry["cover"] = cv
                        break
            panels[idx]["fields"][k] = entry
        # fields on loose lines (no panel) — attach to synthetic panel -1
        if loose:
            synth = {"rect_index": -1, "box": [0, 0, 1, 1], "texts": loose, "fields": {}, "anchor_outer_package": False, "synthetic": True}
            for ln in loose:
                f = parse_field(ln["text"])
                if f is None:
                    continue
                k, v = f
                if k == "外包装":
                    synth["anchor_outer_package"] = True
                    continue
                if k not in synth["fields"]:
                    entry = {"value": v, "line": ln["text"], "bbox": ln["bbox"], "confidence": ln["confidence"], "cover": None}
                    if v is None:
                        lb = ln["bbox"]
                        for cv in shapes["covers"]:
                            if cv[0] >= lb[2] - 0.01 and not (cv[3] < lb[1] or cv[1] > lb[3]):
                                entry["cover"] = cv
                                break
                    synth["fields"][k] = entry
            if synth["fields"] or synth["anchor_outer_package"]:
                panels.append(synth)
        page.update({
            "ocr_lines": lines,
            "panels": panels,
            "loose_lines": loose,
            "links": shapes["links"],
            "covers": shapes["covers"],
            "page_frame": shapes["page_frame"],
            "triangles": shapes["triangles"],
            "circles": shapes["circles"],
            "dots": shapes["dots"],
            "all_text": [ln["text"] for ln in lines],
        })
        pages.append(page)
    return pages

