"""OCR helpers for evidence plugin."""
from __future__ import annotations

import re
import unicodedata
from pathlib import Path

_engine = None


def nfkc(s: str) -> str:
    return unicodedata.normalize("NFKC", s or "").strip()


def ocr_engine():
    global _engine
    if _engine is None:
        from rapidocr import RapidOCR
        _engine = RapidOCR(params={"Global.log_level": "error"})
    return _engine


def ocr_all_lines(image_path: Path):
    from PIL import Image
    with Image.open(image_path) as im:
        w, h = im.size
    res = ocr_engine()(str(image_path))
    lines = []
    if res.txts is None:
        return lines
    for txt, score, quad in zip(res.txts, res.scores, res.boxes):
        xs = [float(p[0]) for p in quad]
        ys = [float(p[1]) for p in quad]
        nb = [min(xs) / w, min(ys) / h, max(xs) / w, max(ys) / h]
        lines.append({"text": nfkc(txt), "bbox": nb, "confidence": float(score)})
    return lines


def filter_nearby(lines, bbox, pad: float = 0.02):
    if not bbox or not isinstance(bbox, list) or len(bbox) != 4:
        return lines
    try:
        x1, y1, x2, y2 = [float(x) for x in bbox]
    except (TypeError, ValueError):
        return lines
    x1, y1 = max(0.0, x1 - pad), max(0.0, y1 - pad)
    x2, y2 = min(1.0, x2 + pad), min(1.0, y2 + pad)

    def overlap(a, b):
        return not (a[2] < b[0] or a[0] > b[2] or a[3] < b[1] or a[1] > b[3])

    near = [L for L in lines if overlap(L["bbox"], [x1, y1, x2, y2])]
    return near if near else lines
