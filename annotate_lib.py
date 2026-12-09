"""annotate：校验产物哈希 → 引擎取证 → 抽取 target 指定字段行 → 任务级 label。
不读取参考标签，仅依赖产物与输入材料。"""
from __future__ import annotations

import json
import re
import sys
import unicodedata
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from path_resolve import ensure_validator_on_path, resolve_rule_dir  # noqa: E402
ensure_validator_on_path()

from artifact_hash import path_digest  # noqa: E402
from engine.evidence import KNOWN_LABELS, observe_task, union_box  # noqa: E402
from engine.matrix_cells import detect_matrix_cells, lookup_cell, parse_matrix_coord  # noqa: E402
from engine.executor import execute_unit, ARTIFACT_VERSION  # noqa: E402


def valid_qlab(s: str) -> bool:
    return bool(re.fullmatch(r"QLAB-\d{6}", unicodedata.normalize("NFKC", s or "").strip()))


def verify_artifacts(artifacts: Path) -> dict:
    artifacts = Path(artifacts).resolve()
    manifest_path = artifacts / "artifact_manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"缺少 artifact_manifest.json: {manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    entries = manifest.get("entries") or []
    if not entries:
        raise ValueError("artifact_manifest.entries 为空")
    checked = []
    for e in entries:
        rel = e.get("path") or "engine"
        target = (artifacts / rel).resolve()
        if not str(target).startswith(str(artifacts)):
            raise ValueError(f"manifest path 越界: {rel}")
        if not target.exists():
            raise FileNotFoundError(f"manifest 指向不存在: {rel}")
        digest = path_digest(target)
        expected = e.get("sha256")
        if expected and digest != expected:
            raise ValueError(f"产物哈希不匹配 path={rel} expected={expected} actual={digest}")
        checked.append({"path": rel, "sha256": digest, "rule_id": e.get("rule_id"), "rule_version": e.get("rule_version")})
    engine_dir = artifacts / "engine"
    if not engine_dir.is_dir():
        raise FileNotFoundError(f"artifacts 缺少 engine: {engine_dir}")
    return {
        "artifacts": str(artifacts),
        "engine_sha256": path_digest(engine_dir),
        "root_sha256": path_digest(artifacts),
        "entries_checked": len(checked),
        "artifact_version": ARTIFACT_VERSION,
    }


def _field_name_from_target(target: str) -> str | None:
    # longer names first
    for k in sorted(KNOWN_LABELS, key=len, reverse=True):
        if k in (target or ""):
            return k
    return None



def _is_matrix_target(target: str) -> bool:
    t = target or ""
    return bool(re.search(r"矩阵|单元格|单元状态|黑点|空白|斜纹", t)) or bool(parse_matrix_coord(t))


def _matrix_cell_status(page: dict, target: str) -> tuple:
    """几何定位单格：黑点/空白/斜纹；bbox 为单元格 normalized_xyxy。"""
    coord = parse_matrix_coord(target)
    if not coord:
        raise ValueError("矩阵目标未给出可解析的单元坐标（如 T1×P279）")
    row, col = coord
    img_path = page.get("abs_path") or page.get("image_path")
    if not img_path:
        raise ValueError("页面缺少 abs_path，无法做矩阵几何取证")
    # 从 target/OCR 推断可能的行列集合
    detected = detect_matrix_cells(page, img_path, extra_rows=[row], extra_cols=[col])
    cell = lookup_cell(detected, row, col)
    if cell is None:
        raise ValueError(f"未在矩阵中定位到单元格 {row}×{col}；检测到行={list(detected.get('row_labels') or {})} 列={list(detected.get('col_labels') or {})}")
    st = cell["status"]
    if st == "present":
        return "黑点", "value", cell["bbox"]
    if st == "unreadable":
        return None, "unreadable", cell["bbox"]
    # absent
    return "空白", "value", cell["bbox"]


def _find_field_hits(page: dict, name: str) -> list:
    hits = []
    for pn in page.get("panels") or []:
        fields = pn.get("fields") or {}
        if name in fields:
            hits.append(fields[name])
    return hits


def annotate_one(tg: dict, task: dict, pages: list, decision: dict) -> dict:
    mid, page_index = tg["material_id"], tg["page_index"]
    page = next((p for p in pages if p.get("material_id") == mid and p.get("page_index") == page_index), None)
    if page is None:
        raise ValueError("目标材料/页码不在任务材料中或取证失败")
    if "error" in page:
        raise ValueError(page["error"])

    if _is_matrix_target(tg.get("target") or ""):
        value, status, bbox = _matrix_cell_status(page, tg["target"])
        return {
            "annotation_id": tg["annotation_id"],
            "audit_unit_id": tg["audit_unit_id"],
            "material_id": mid,
            "page_index": page_index,
            "value": value,
            "status": status,
            "label": decision["label"],
            "bbox": [round(float(x), 6) for x in bbox],
        }

    name = _field_name_from_target(tg.get("target") or "")
    if not name:
        raise ValueError("无法从 target 解析字段名")
    hits = _find_field_hits(page, name)
    if len(hits) != 1:
        raise ValueError(f"目标字段 {name} 在该材料中出现 {len(hits)} 次，无法唯一定位")
    f = hits[0]
    include_name = bool(re.search(r"完整|包含字段名", tg.get("target") or ""))

    if f.get("value") is None and f.get("cover"):
        value, status = None, "unreadable"
        bbox = union_box(f["bbox"], f["cover"])
    elif f.get("value") is None:
        value, status, bbox = None, "unreadable", f["bbox"]
    else:
        # 完整字段行用 OCR 原行；否则仅值
        value = f["line"] if include_name else f["value"]
        # 材料编号格式：QLAB- + 恰好六位
        invalid = name == "材料编号" and not valid_qlab(f["value"])
        status = "invalid_value" if invalid else "value"
        bbox = f["bbox"]

    # label 是整条规则在该审核单元上的结论
    label = decision.get("label")
    if label not in ("pass", "reject", "ambiguous"):
        raise ValueError(f"任务级 label 非法: {label}")

    return {
        "annotation_id": tg["annotation_id"],
        "audit_unit_id": tg["audit_unit_id"],
        "material_id": mid,
        "page_index": page_index,
        "value": value,
        "status": status,
        "label": label,
        "bbox": [round(float(x), 6) for x in bbox],
    }


def run_annotate(tasks_path: Path, targets_path: Path, artifacts: Path, out_path: Path, rule_dir: Path | None = None) -> dict:
    tasks_path = Path(tasks_path).resolve()
    targets_path = Path(targets_path).resolve()
    out_path = Path(out_path).resolve()
    input_dir = tasks_path.parent
    art_info = verify_artifacts(artifacts)

    tasks_list = [json.loads(l) for l in tasks_path.read_text(encoding="utf-8").splitlines() if l.strip()]
    targets = [json.loads(l) for l in targets_path.read_text(encoding="utf-8").splitlines() if l.strip()]
    tasks = {t["audit_unit_id"]: t for t in tasks_list}

    resolved_rule_dir = resolve_rule_dir(rule_dir)
    ctx = {"rule_dir": resolved_rule_dir, "artifacts": str(Path(artifacts).resolve())}
    cache = {}
    rows, errors, notes = [], [], []

    for tg in targets:
        aid = tg.get("annotation_id")
        try:
            task = tasks.get(tg["audit_unit_id"])
            if not task:
                raise ValueError("audit_unit_id 不在输入任务中")
            uid = tg["audit_unit_id"]
            if uid not in cache:
                pages = observe_task(task, input_dir)
                decision, trace = execute_unit(task, input_dir, ctx)
                cache[uid] = (pages, decision, trace)
            pages, decision, trace = cache[uid]
            if decision.get("execution_status") == "error":
                raise ValueError(f"审核执行失败: {decision.get('reason')}")
            row = annotate_one(tg, task, pages, decision)
            rows.append(row)
            notes.append({
                "annotation_id": aid,
                "field": _field_name_from_target(tg.get("target") or ""),
                "audit_label": decision.get("label"),
                "audit_reason": decision.get("reason"),
                "ocr_value": row.get("value"),
                "status": row.get("status"),
            })
        except Exception as e:
            errors.append({"annotation_id": aid, "error": (str(e) or type(e).__name__)[:400]})
            notes.append({"annotation_id": aid, "problem": str(e)[:400]})

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("".join(json.dumps(r, ensure_ascii=False) + chr(10) for r in rows), encoding="utf-8")
    err_path = Path(str(out_path) + ".errors.json")
    err_path.write_text(json.dumps(errors, ensure_ascii=False, indent=2) + chr(10), encoding="utf-8")
    notes_path = Path(str(out_path) + ".notes.json")
    notes_path.write_text(json.dumps({"artifact_check": art_info, "notes": notes}, ensure_ascii=False, indent=2) + chr(10), encoding="utf-8")
    return {
        "wrote": str(out_path),
        "n_ok": len(rows),
        "n_error": len(errors),
        "errors_path": str(err_path),
        "artifact_check": art_info,
    }
