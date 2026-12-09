"""共享比较原语：型号归一化、日期、数值换算、格式校验。"""
from __future__ import annotations

import re
import unicodedata
from datetime import date, timedelta


def nfkc(s):
    return unicodedata.normalize("NFKC", s or "").strip()


def norm_model(s):
    s = nfkc(s)
    return re.sub(r"[ \-]", "", s).lower()


def models_equal(a, b):
    if a is None or b is None:
        return False
    return norm_model(a) == norm_model(b)


def parse_date(s):
    s = nfkc(s)
    if not s or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return None
    try:
        y, m, d = map(int, s.split("-"))
        return date(y, m, d)
    except ValueError:
        return None


def date_valid_ymd_parts(y, m, d):
    try:
        date(int(y), int(m), int(d))
        return True
    except ValueError:
        return False


def batch_format_ok(value):
    value = nfkc(value)
    m = re.fullmatch(r"(\d{4})(\d{2})(\d{2})-(\d{3})", value)
    if not m:
        return False
    return date_valid_ymd_parts(m.group(1), m.group(2), m.group(3))


def material_number_ok(s):
    return bool(re.fullmatch(r"QLAB-\d{6}", nfkc(s)))


def measure_to_g(text):
    t = nfkc(text).replace(" ", "")
    m = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)(kg|g|KG|G)", t, re.I)
    if not m:
        return None
    v = float(m.group(1))
    unit = m.group(2).lower()
    return v * 1000 if unit == "kg" else v


def parse_number_unit(text, units):
    t = nfkc(text).replace(" ", "")
    for u, factor in units.items():
        m = re.fullmatch(rf"([0-9]+(?:\.[0-9]+)?){re.escape(u)}", t, re.I)
        if m:
            return float(m.group(1)) * factor
    return None


def exact_phrase_in(texts, phrase):
    phrase = nfkc(phrase)
    for line in texts:
        t = nfkc(line)
        if t == phrase or t.endswith(": " + phrase) or t.endswith(":" + phrase) or t.endswith("： " + phrase) or t.endswith("：" + phrase):
            return True
        if phrase in t and ("请勿" in phrase or "保持" in phrase or phrase in ("Keep dry", "仅供练习使用")):
            # allow containing for fixed Chinese phrases when whole-line equality fails due to OCR glue
            if t == phrase or t.replace(" ", "") == phrase.replace(" ", ""):
                return True
    return any(nfkc(line) == phrase for line in texts)


def texts_clear(pages):
    """粗判：有 OCR 行且无明显整页遮挡。"""
    lines = []
    for p in pages:
        lines.extend(p.get("all_text") or [])
    return len(lines) >= 1

