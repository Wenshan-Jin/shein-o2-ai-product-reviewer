"""矩阵单元格几何检测：行列标题 + 网格面板 → 每格 status/value/bbox。"""
from __future__ import annotations

import re
import unicodedata
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image


def _nfkc(s: str) -> str:
    return unicodedata.normalize("NFKC", s or "").strip()


def _center(b):
    return (b[0] + b[2]) / 2, (b[1] + b[3]) / 2


def _is_row_label(tt: str) -> bool:
    # 仅 T* 作行标；勿把 P* 列标误收为行
    return bool(re.fullmatch(r"T\d+", tt))


def _is_col_label(tt: str) -> bool:
    return bool(re.fullmatch(r"P\d+", tt)) or bool(re.fullmatch(r"EDU[-–]?\d+", tt, re.I))


def _mark_in(cell, marks) -> bool:
    for m in marks:
        mx, my = _center(m)
        if cell[0] <= mx <= cell[2] and cell[1] <= my <= cell[3]:
            return True
    return False


def _classify_patch(img: np.ndarray, cell, present_marks) -> dict:
    bbox = [round(float(cell[0]), 6), round(float(cell[1]), 6), round(float(cell[2]), 6), round(float(cell[3]), 6)]
    if _mark_in(cell, present_marks):
        return {"status": "present", "value": "黑点", "bbox": bbox, "metrics": {"via": "dot_mark"}}

    H, W = img.shape[:2]
    x1, y1 = int(cell[0] * W), int(cell[1] * H)
    x2, y2 = int(cell[2] * W), int(cell[3] * H)
    pad_x = max(2, int(0.12 * (x2 - x1)))
    pad_y = max(2, int(0.12 * (y2 - y1)))
    y2e = max(y1 + pad_y + 1, y2 - pad_y)
    x2e = max(x1 + pad_x + 1, x2 - pad_x)
    patch = img[y1 + pad_y : y2e, x1 + pad_x : x2e]
    if patch.size == 0:
        return {"status": "absent", "value": "空白", "bbox": bbox, "metrics": {"via": "empty_patch"}}

    gray = patch.mean(axis=2).astype(float)
    mean = float(gray.mean())
    std = float(gray.std())
    dark = float((gray < 140).mean())
    very_dark = float((gray < 80).mean())
    gx = float(np.abs(np.diff(gray, axis=1)).mean()) if gray.shape[1] > 1 else 0.0
    gy = float(np.abs(np.diff(gray, axis=0)).mean()) if gray.shape[0] > 1 else 0.0
    aniso = max(gx, gy) / (min(gx, gy) + 1e-6)
    metrics = {"mean": mean, "std": std, "dark": dark, "very_dark": very_dark, "gx": gx, "gy": gy, "aniso": aniso}

    # 实心黑点：局部有一团很黑的像素，但整体仍偏亮、各向异性低（非斜纹）
    if very_dark >= 0.02 and aniso < 4.0 and mean > 200:
        metrics["via"] = "dark_blob"
        return {"status": "present", "value": "黑点", "bbox": bbox, "metrics": metrics}

    # 公开斜纹格：mean≈182 std≈15.4 dark≈0.1 aniso≈16；空白 mean≈253
    # 用各向异性 + 中等变暗区分斜纹，避免把空白误判为斜纹
    if mean < 220 and dark >= 0.03 and (aniso >= 4.0 or (std >= 10 and dark >= 0.06 and mean < 230)):
        return {"status": "unreadable", "value": "斜纹", "bbox": bbox, "metrics": metrics}
    return {"status": "absent", "value": "空白", "bbox": bbox, "metrics": metrics}


def detect_matrix_cells(page: dict, img_path: str | Path | None = None, extra_rows=None, extra_cols=None) -> dict[str, Any]:
    """检测矩阵每个 (row,col) 单元格。extra_rows/cols 可传入申报的 component_id / model。"""
    path = img_path or page.get("abs_path") or page.get("image_path")
    if not path:
        raise FileNotFoundError("detect_matrix_cells 需要 abs_path/image_path，got relative=" + str(page.get("relative_path")))
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(f"矩阵源图不存在: {path}")

    img = np.array(Image.open(path).convert("RGB"))
    lines = page.get("ocr_lines") or []

    row_labels: dict[str, list] = {}
    col_labels: dict[str, list] = {}
    wanted_rows = set(extra_rows or [])
    wanted_cols = set(extra_cols or [])
    for ln in lines:
        tt = _nfkc(ln["text"])
        bb = ln["bbox"]
        if (_is_row_label(tt) or tt in wanted_rows) and not _is_col_label(tt):
            row_labels[tt] = bb
        if _is_col_label(tt) or tt in wanted_cols:
            col_labels[tt] = bb
        # 申报型号可能与 OCR 不完全一致
        for wc in list(wanted_cols):
            if tt == wc or tt.replace(" ", "") == wc.replace(" ", ""):
                col_labels[wc] = bb

    cells = []
    for pn in page.get("panels") or []:
        if pn.get("synthetic"):
            continue
        b = pn["box"]
        w, hh = b[2] - b[0], b[3] - b[1]
        if 0.12 < w < 0.40 and 0.10 < hh < 0.35:
            cells.append(b)

    present_marks = []
    for ln in lines:
        if _nfkc(ln["text"]) in ("●", "•", "黑点"):
            present_marks.append(ln["bbox"])
    for d in page.get("dots") or []:
        if 80 <= (d.get("area") or 0) <= 2500:
            present_marks.append(d["box"])

    out_cells = {}
    if row_labels and col_labels and cells:
        for rid, rb in row_labels.items():
            for cid, cb in col_labels.items():
                icx, icy = _center(cb)[0], _center(rb)[1]
                best = min(cells, key=lambda b: abs(_center(b)[0] - icx) + abs(_center(b)[1] - icy))
                out_cells[(rid, cid)] = _classify_patch(img, best, present_marks)

    return {
        "row_labels": {k: v for k, v in row_labels.items()},
        "col_labels": {k: v for k, v in col_labels.items()},
        "grid_boxes": cells,
        "cells": out_cells,
        "image_path": str(path),
    }


def lookup_cell(detected: dict, row: str, col: str) -> dict | None:
    cells = detected.get("cells") or {}
    if (row, col) in cells:
        return cells[(row, col)]
    for (r, c), v in cells.items():
        if _nfkc(r) == _nfkc(row) and _nfkc(c) == _nfkc(col):
            return v
    return None


def parse_matrix_coord(target: str) -> tuple[str, str] | None:
    """从标注 target 解析 T1×P279 / T1xP279。"""
    m = re.search(r"([A-Za-z]\w*)\s*[×xX]\s*([A-Za-z0-9][\w\-]*)", target or "")
    if not m:
        return None
    return _nfkc(m.group(1)), _nfkc(m.group(2))
