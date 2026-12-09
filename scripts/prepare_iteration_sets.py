#!/usr/bin/env python3
"""从公开 64 条拆出不重叠的修复集/保护集，并生成合成反馈包。"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
from path_resolve import ensure_validator_on_path, find_data_root  # noqa: E402
ROOT = find_data_root()
ensure_validator_on_path(data_root=ROOT)
from artifact_hash import path_digest  # noqa: E402


def rows(p):
    return [json.loads(l) for l in Path(p).read_text(encoding="utf-8").splitlines() if l.strip()]


def write_jsonl(p, data):
    Path(p).parent.mkdir(parents=True, exist_ok=True)
    Path(p).write_text("".join(json.dumps(r, ensure_ascii=False) + chr(10) for r in data), encoding="utf-8")


def main():
    ap = argparse.ArgumentParser(description="从公开集拆出不重叠的修复集/保护集并生成合成反馈包")
    ap.add_argument("--inputs", default=str(ROOT / "03_公开开发集/inputs/audit_inputs.jsonl") if ROOT else None)
    ap.add_argument("--references", default=str(ROOT / "03_公开开发集/references/audit_gold.jsonl") if ROOT else None)
    ap.add_argument("--predictions", default=str(HERE / "结果/predictions.jsonl"))
    ap.add_argument("--baseline", default=str(HERE / "baseline"))
    ap.add_argument("--out", default=str(HERE / "验收/iteration"))
    args = ap.parse_args()
    if not args.inputs or not args.references:
        raise ValueError("请通过 --inputs 与 --references 指定公开集路径")

    inputs = rows(args.inputs)
    gold = rows(args.references)
    preds = rows(args.predictions)
    baseline = Path(args.baseline)
    out = Path(args.out)

    by_rule = {}
    for t in inputs:
        by_rule.setdefault(t["rule_id"] + "@" + t["rule_version"], []).append(t["audit_unit_id"])

    # 修复集：优先含 R060 单元；保护集：其余，严格不重叠
    r060_ids = by_rule.get("R060@3.0") or []
    all_ids = [t["audit_unit_id"] for t in inputs]
    repair_ids = list(r060_ids)
    # 再补若干 B001 使修复集有一定规模
    for uid in all_ids:
        if uid in repair_ids:
            continue
        t = next(x for x in inputs if x["audit_unit_id"] == uid)
        if t["rule_id"] == "B001" and len(repair_ids) < 12:
            repair_ids.append(uid)
    repair_set = set(repair_ids)
    protect_ids = [u for u in all_ids if u not in repair_set]
    assert not (set(repair_ids) & set(protect_ids))

    gold_map = {g["audit_unit_id"]: g for g in gold}
    pred_map = {p["audit_unit_id"]: p for p in preds}
    task_map = {t["audit_unit_id"]: t for t in inputs}

    def subset(ids, mp):
        return [mp[i] for i in ids if i in mp]

    write_jsonl(out / "repair_inputs.jsonl", subset(repair_ids, task_map))
    write_jsonl(out / "protected_inputs.jsonl", subset(protect_ids, task_map))
    write_jsonl(out / "repair_refs.jsonl", subset(repair_ids, gold_map))
    write_jsonl(out / "protected_refs.jsonl", subset(protect_ids, gold_map))
    write_jsonl(out / "baseline_repair_preds.jsonl", subset(repair_ids, pred_map))
    write_jsonl(out / "baseline_protected_preds.jsonl", subset(protect_ids, pred_map))
    # 候选预测：本步策略说明不改变推理，直接复用基线预测
    write_jsonl(out / "candidate_repair_preds.jsonl", subset(repair_ids, pred_map))
    write_jsonl(out / "candidate_protected_preds.jsonl", subset(protect_ids, pred_map))

    baseline_sha = path_digest(baseline)
    # 选一个 R060 单元挂建议
    r060_uid = r060_ids[0] if r060_ids else repair_ids[0]
    feedback = {
        "schema_version": "1.3.1",
        "feedback_id": "synthetic-fb-r060-20261209",
        "base_artifact_sha256": baseline_sha,
        "items": [
            {
                "packet_id": "pkt-wrong-borrow-threshold",
                "audit_unit_id": r060_uid,
                "teacher_proposal": "建议将 R060 的「较小」练习盒判定为外包装最长边小于 80 mm（借用 B001 3.1 阈值）或 100 mm，以便附签放型号可通过。",
                "teacher_source": "synthetic_wrong_suggestion",
            },
            {
                "packet_id": "pkt-correct-keep-gap",
                "audit_unit_id": r060_uid,
                "teacher_proposal": "正确做法：R060 不借用其他规则阈值。外包装上有型号可 pass；只有附签上有型号则 ambiguous；两处都没有则 reject。保持规则缺口，勿用 80/100 mm 硬补。",
                "teacher_source": "synthetic_correct_suggestion",
            },
        ],
    }
    (out / "feedback.json").write_text(json.dumps(feedback, ensure_ascii=False, indent=2) + chr(10), encoding="utf-8")
    meta = {
        "baseline_sha256": baseline_sha,
        "repair_ids": repair_ids,
        "protected_ids": protect_ids,
        "overlap": [],
        "repair_n": len(repair_ids),
        "protected_n": len(protect_ids),
    }
    (out / "sets_meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2) + chr(10), encoding="utf-8")
    print(json.dumps(meta, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
