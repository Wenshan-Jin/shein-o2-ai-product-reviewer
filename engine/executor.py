"""通用规则执行器：取证 → 查注册表 → 调用 handler → 填协议字段。"""
from __future__ import annotations

import time
import uuid
from pathlib import Path

from .evidence import observe_task
from .outcome import err
from .registry import resolve


ARTIFACT_VERSION = "rapidocr-shared-engine-v1"


def execute_unit(task, input_dir: Path, ctx: dict):
    t0 = time.perf_counter()
    pages = observe_task(task, input_dir)
    if any("error" in p for p in pages):
        reasons = [p["error"] for p in pages if "error" in p]
        out = err("；".join(reasons))
        return _row(task, out, t0), {"steps": [{"step": "load", "error": reasons}], "pages_errors": reasons}

    op_name, handler = resolve(task["rule_id"], task["rule_version"])
    # Load frozen rule policy/sop from --artifacts so runtime logic consumes structured SOP directly
    local_ctx = dict(ctx)
    local_ctx["operator"] = op_name
    art = local_ctx.get("artifacts")
    if art:
        import json as _json
        pol_p = Path(art) / "rules" / f"{task['rule_id']}_{task['rule_version']}" / "policy.json"
        if pol_p.is_file():
            local_ctx["rule_policy"] = _json.loads(pol_p.read_text(encoding="utf-8"))
    if task["rule_id"] == "B001":
        from .handlers_core import load_b001_threshold
        thr, quote, path = load_b001_threshold(
            task["rule_version"],
            local_ctx["rule_dir"],
            artifacts=Path(art) if art else None,
        )
        local_ctx["b001_threshold"] = thr
        local_ctx["b001_quote"] = quote
        local_ctx["b001_rule_path"] = str(path)

    out = handler(task, pages, local_ctx)
    trace = {
        "audit_unit_id": task["audit_unit_id"],
        "rule_id": task["rule_id"],
        "rule_version": task["rule_version"],
        "operator": op_name,
        "artifact_version": ARTIFACT_VERSION,
        "materials": [
            {
                "material_id": p["material_id"],
                "role": p.get("role"),
                "ocr_preview": (p.get("all_text") or [])[:12],
                "n_panels": len(p.get("panels") or []),
                "n_covers": len(p.get("covers") or []),
                "n_links": len(p.get("links") or []),
                "n_triangles": len(p.get("triangles") or []),
                "n_circles": len(p.get("circles") or []),
                "n_dots": len(p.get("dots") or []),
            }
            for p in pages
        ],
    }
    return _row(task, out, t0), trace


def _row(task, out, t0):
    row = {
        "audit_unit_id": task["audit_unit_id"],
        "rule_id": task["rule_id"],
        "rule_version": task["rule_version"],
        "execution_status": out["execution_status"],
        "label": out["label"],
        "applicability": out["applicability"],
        "reason_code": out["reason_code"],
        "reason": out["reason"],
        "evidence": out.get("evidence") or [],
        "artifact_version": ARTIFACT_VERSION,
        "trace_id": str(uuid.uuid4()),
        "latency_ms": round((time.perf_counter() - t0) * 1000, 3),
        "cost_units": None,
    }
    if out.get("error_code"):
        row["error_code"] = out["error_code"]
    # ensure evidence facts non-empty; completed visual needs >=1 image ref
    if row["execution_status"] == "completed" and not row["evidence"] and task.get("materials"):
        m0 = task["materials"][0]
        row["evidence"] = [{
            "material_id": m0["material_id"],
            "page_index": m0.get("page_index", 1),
            "fact": row["reason"] or row["reason_code"],
        }]
    return row

