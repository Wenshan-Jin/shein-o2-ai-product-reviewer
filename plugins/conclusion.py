"""结论质量插件：官方口径 A/U/Q + error/invalid/missing；可选两版对比。"""
from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
from path_resolve import ensure_validator_on_path  # noqa: E402
ensure_validator_on_path()

from quality import metric  # noqa: E402


PLUGIN_ID = "conclusion"
PLUGIN_VERSION = "1.0.0"


def _compare(baseline_metric: dict, candidate_metric: dict) -> dict:
    base_ok = set(baseline_metric.get("correct_ids") or [])
    cand_ok = set(candidate_metric.get("correct_ids") or [])
    fixed = sorted(cand_ok - base_ok)
    regressed = sorted(base_ok - cand_ok)
    unchanged_correct = sorted(base_ok & cand_ok)
    all_ids = set(baseline_metric.get("outcomes") or {}) | set(candidate_metric.get("outcomes") or {})
    unchanged = sorted(
        uid for uid in all_ids
        if (baseline_metric.get("outcomes") or {}).get(uid) == (candidate_metric.get("outcomes") or {}).get(uid)
    )
    return {
        "fixed_ids": fixed,
        "regressed_ids": regressed,
        "unchanged_correct_ids": unchanged_correct,
        "unchanged_outcome_ids": unchanged,
        "fixed_count": len(fixed),
        "regressed_count": len(regressed),
        "unchanged_correct_count": len(unchanged_correct),
        "note": "对比按 audit_unit_id 对齐；官方 metric 已要求 rule_id/rule_version 与输入一致，不跨版本混算。",
    }


def evaluate(inputs, outputs, references, context):
    """标准签名 evaluate(inputs, outputs, references, context) -> dict。"""
    errors = []
    diagnostics = []
    try:
        m = metric(references, outputs, inputs)
    except Exception as e:
        return {
            "plugin_id": PLUGIN_ID,
            "plugin_version": PLUGIN_VERSION,
            "input_schema_version": "1.3.1",
            "metrics": {
                "accuracy": None,
                "machine_review_rate": None,
                "machine_accuracy": None,
                "quality": None,
                "correct_decisive_coverage": None,
            },
            "diagnostics": [],
            "errors": [{"code": "metric_failed", "detail": str(e)}],
        }

    metrics = {
        "accuracy": m.get("accuracy"),
        "quality": m.get("quality"),
        "correct_decisive_coverage": m.get("correct_decisive_coverage"),  # U
        "machine_review_rate": m.get("machine_review_rate"),
        "machine_accuracy": m.get("machine_accuracy"),
        "applicability_accuracy": m.get("applicability_accuracy"),
        "label_only_accuracy": m.get("label_only_accuracy"),
        "all": m.get("all"),
        "correct": m.get("correct"),
        "error": m.get("error"),
        "invalid": m.get("invalid"),
        "missing": m.get("missing"),
        "pass": m.get("pass"),
        "reject": m.get("reject"),
        "ambiguous": m.get("ambiguous"),
        "A": m.get("accuracy"),
        "U": m.get("correct_decisive_coverage"),
        "Q": m.get("quality"),
    }

    # 逐单元诊断（不含金标回流到策略；仅评估报告）
    outcomes = m.get("outcomes") or {}
    issues = m.get("issues") or {}
    for uid, out in outcomes.items():
        diagnostics.append({
            "audit_unit_id": uid,
            "outcome": out,
            "issues": issues.get(uid) or [],
        })

    # 可选两版对比：context["compare_outputs"] 为另一版预测列表
    compare_outputs = (context or {}).get("compare_outputs")
    if compare_outputs is not None:
        try:
            m2 = metric(references, compare_outputs, inputs)
            # 约定：outputs=候选/新版，compare_outputs=基线/旧版
            metrics["comparison"] = {
                "baseline": {
                    "accuracy": m2.get("accuracy"),
                    "quality": m2.get("quality"),
                    "correct_decisive_coverage": m2.get("correct_decisive_coverage"),
                    "error": m2.get("error"),
                    "invalid": m2.get("invalid"),
                    "missing": m2.get("missing"),
                },
                "candidate": {
                    "accuracy": m.get("accuracy"),
                    "quality": m.get("quality"),
                    "correct_decisive_coverage": m.get("correct_decisive_coverage"),
                    "error": m.get("error"),
                    "invalid": m.get("invalid"),
                    "missing": m.get("missing"),
                },
                **_compare(m2, m),
            }
        except Exception as e:
            errors.append({"code": "comparison_failed", "detail": str(e)})

    return {
        "plugin_id": PLUGIN_ID,
        "plugin_version": PLUGIN_VERSION,
        "input_schema_version": "1.3.1",
        "metrics": metrics,
        "diagnostics": diagnostics,
        "errors": errors,
    }


# 兼容 module:function 入口名
conclusion = evaluate
