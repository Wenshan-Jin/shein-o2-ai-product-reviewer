"""保护集门禁：对齐 04 quality.gate 口径。
promotion = complete and not protected new_error_ids and not new_failures
            and candidate repair accuracy >= baseline repair accuracy
联合错误同时考虑标签、适用性和输出合法性（官方 metric 已如此）。
本模块是评估侧，显式接收 references；不是 iterate 读金标。"""
from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from path_resolve import ensure_validator_on_path  # noqa: E402
ensure_validator_on_path()
from quality import metric, gate as official_gate  # noqa: E402


def run_gate(
    repair_refs,
    repair_tasks,
    protected_refs,
    protected_tasks,
    baseline_repair_preds,
    candidate_repair_preds,
    baseline_protected_preds,
    candidate_protected_preds,
    versions=None,
):
    repair_ids = {r["audit_unit_id"] for r in repair_refs}
    protected_ids = {r["audit_unit_id"] for r in protected_refs}
    overlap = sorted(repair_ids & protected_ids)
    if overlap:
        return {
            "comparison_inputs_valid": False,
            "promotion_eligible": False,
            "overlap_ids": overlap,
            "errors": [{"code": "repair_protected_overlap", "ids": overlap}],
            "note": "修复集与保护集 ID 严禁重叠",
            "evaluation_side": True,
        }

    outputs = {
        "baseline_repair": baseline_repair_preds,
        "candidate_repair": candidate_repair_preds,
        "baseline_protected": baseline_protected_preds,
        "candidate_protected": candidate_protected_preds,
    }
    result = official_gate(
        repair_refs, repair_tasks, protected_refs, protected_tasks, outputs, versions
    )
    result["overlap_ids"] = []
    result["evaluation_side"] = True
    result["note"] = "门禁使用公开 references；iterate 命令本身不读金标。"
    return result
