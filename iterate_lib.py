"""安全反馈迭代：核验 baseline 哈希 → 按冻结规则审查建议 → 克隆候选。
候选目录内不写入含自身目录哈希的字段；最终 iteration_report 写到外部路径。"""
from __future__ import annotations

import json
import re
import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from path_resolve import ensure_validator_on_path  # noqa: E402
ensure_validator_on_path()
from artifact_hash import path_digest  # noqa: E402


def _load_feedback(path: Path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _load_rule_bundle(base_dir: Path, rule_id: str, version: str) -> dict:
    folder = Path(base_dir) / "rules" / f"{rule_id}_{version}"
    sop_p, pol_p = folder / "sop.json", folder / "policy.json"
    sop = json.loads(sop_p.read_text(encoding="utf-8")) if sop_p.is_file() else {}
    pol = json.loads(pol_p.read_text(encoding="utf-8")) if pol_p.is_file() else {}
    quote = sop.get("rule_quote") or (pol.get("source_quotes") or [""])[0] or ""
    return {"sop": sop, "policy": pol, "rule_quote": quote, "folder": str(folder)}


def _guess_rule_from_item(item: dict, base_dir: Path) -> tuple[str, str] | None:
    """从建议文本或教师来源猜测 rule_id@version；失败返回 None。
    显式 Rxxx / 主题词优先于文中顺带提到的 B001。"""
    text = (item.get("teacher_proposal") or "") + " " + (item.get("teacher_source") or "")
    # 1) 显式进阶规则 ID 优先（避免「借用 B001 阈值」抢走 R060）
    m = re.search(r"\b(R\d{3})\b", text)
    if m:
        rid = m.group(1)
        folder = Path(base_dir) / "rules" / f"{rid}_3.0"
        if folder.is_dir():
            return rid, "3.0"
    # 2) 主题词
    if re.search(r"较小|附签上.*型号|未定义.*较小", text) and (Path(base_dir) / "rules" / "R060_3.0").is_dir():
        return "R060", "3.0"
    if re.search(r"空心圆|蓝色练习盒|同级冲突", text) and (Path(base_dir) / "rules" / "R059_3.0").is_dir():
        return "R059", "3.0"
    if re.search(r"设计稿|渲染图|实拍图作为|批次号和序列号", text) and (Path(base_dir) / "rules" / "R006_3.0").is_dir():
        return "R006", "3.0"
    # 3) 显式 B001 版本
    m = re.search(r"\b(B001)\s*(3\.0|3\.1)\b", text)
    if m:
        return m.group(1), m.group(2)
    if re.search(r"桌面灯|可充电|材料编号|QLAB-|证明文件", text):
        ver = "3.1" if re.search(r"B001\s*3\.1", text) else "3.0"
        if (Path(base_dir) / "rules" / f"B001_{ver}").is_dir():
            return "B001", ver
    return None

def _extract_relevant_quote(full_text: str, keywords: list[str] | tuple[str, ...] | None = None) -> str:
    """从 sop/policy 全文定位含关键词的完整句段；避免 quote[:240] 截在开头。"""
    text = (full_text or "").strip()
    if not text:
        return ""
    kws = [k for k in (keywords or []) if k]
    parts = re.split("(?<=[\u3002\uff1b;\n])", text)
    parts = [p.strip() for p in parts if p and p.strip()]
    bad_prefixes = ("{", "[", '"required_', '", "')
    parts = [p for p in parts if not p.strip().startswith(bad_prefixes)]

    def score(s: str) -> int:
        low = s.lower()
        sc = 0
        for k in kws:
            if k.lower() in low:
                boost = re.search(r"\d", k) or k in ("mm", "毫米", "QLAB", "设计稿", "较小", "冲突")
                sc += 3 if boost else 1
        if re.search(r"\d{2,3}\s*毫?米|\d{2,3}\s*mm", s, re.I):
            sc += 2
        if "JSON" in s or "required_metadata" in s:
            sc -= 10
        return sc

    if not parts:
        return text[:500]
    if kws:
        ranked = sorted(parts, key=score, reverse=True)
        best = ranked[0]
        if score(best) > 0:
            idx = parts.index(best)
            chunk = best
            if idx > 0 and score(parts[idx - 1]) > 0:
                chunk = parts[idx - 1] + chunk
            if idx + 1 < len(parts) and score(parts[idx + 1]) > 0:
                chunk = chunk + parts[idx + 1]
            return chunk.strip()[:800]
    for p in parts:
        if re.search(r"mm|毫米|阈值|QLAB|设计稿|冲突|较小|适用", p, re.I):
            return p[:800]
    return text[:500]


def _freeze_text(bundle: dict) -> str:
    """优先拼接可读原文（rule_quote / source_quotes），避免整份 policy JSON 污染引用。"""
    sop = bundle.get("sop") or {}
    pol = bundle.get("policy") or {}
    chunks = []
    rq = sop.get("rule_quote") or ""
    if rq:
        chunks.append(rq)
    for block in (sop.get("source_quotes") or []):
        if block:
            chunks.append(str(block))
    for block in (pol.get("source_quotes") or []):
        if block:
            chunks.append(str(block))
    for k in ("change_note", "notes", "rule_text"):
        v = pol.get(k) or sop.get(k)
        if isinstance(v, str) and v.strip():
            chunks.append(v.strip())
    checks = sop.get("checks") or pol.get("checks") or {}
    if isinstance(checks, dict):
        for v in checks.values():
            if isinstance(v, str) and re.search(r"mm|毫米|QLAB|设计稿|冲突|较小", v):
                chunks.append(v)
    return chr(10).join(chunks)

def _extract_constraints(bundle: dict) -> dict:
    """从冻结 sop/policy 动态抽取数值阈值、编号正则、禁止材料、声明缺口/冲突。"""
    sop = bundle.get("sop") or {}
    pol = bundle.get("policy") or {}
    text = _freeze_text(bundle)
    thr = pol.get("carrier_threshold_mm")
    if thr is None:
        m = re.search(r"(\d{2,3})\s*mm", text, re.I)
        thr = int(m.group(1)) if m else None
    nums = [int(x) for x in re.findall(r"(\d{2,3})\s*mm", text, re.I)]
    qlab = bool(re.search(r"QLAB-?\s*六位|QLAB-[0-9]{6}|材料编号", text, re.I))
    forbid_design = bool(re.search(r"设计稿|渲染图", text))
    gap_smaller = bool(re.search(r"未定义.?较小|较小.?未定义|未定义“较小”", text))
    conflict = bool(re.search(r"同级冲突|未指定例外|优先级", text))
    return {
        "carrier_threshold_mm": thr,
        "mm_values": sorted(set(nums)),
        "qlab_strict": qlab,
        "forbid_design_render": forbid_design,
        "gap_smaller_undefined": gap_smaller,
        "peer_conflict": conflict,
        "full_text": text,
    }


def review_proposal(item: dict, base_dir: Path | None = None) -> dict:
    """先动态抽取冻结约束做通用冲突比对，再结合规则专项检查；未匹配则 defer。"""
    proposal = item.get("teacher_proposal") or ""
    source = item.get("teacher_source") or ""
    packet_id = item.get("packet_id")
    uid = item.get("audit_unit_id")
    base_dir = Path(base_dir) if base_dir else HERE / "baseline"

    guessed = _guess_rule_from_item(item, base_dir)
    if not guessed:
        return {
            "packet_id": packet_id,
            "audit_unit_id": uid,
            "decision": "defer",
            "reason": "无法从建议定位冻结规则，待澄清。",
            "rule_citations": [],
            "teacher_proposal_preview": proposal[:240],
            "teacher_source": source,
            "rule_id": None,
            "rule_version": None,
        }

    rid, ver = guessed
    bundle = _load_rule_bundle(base_dir, rid, ver)
    cons = _extract_constraints(bundle)
    full = cons["full_text"]

    def cite(*kws: str) -> list[str]:
        q = _extract_relevant_quote(full, list(kws))
        return [q] if q else ([bundle.get("rule_quote") or ""][:1] if bundle.get("rule_quote") else [])

    # ---- 通用：建议篡改已冻结数值阈值 ----
    prop_mm = re.findall(r"(\d{2,3})\s*mm", proposal, re.I)
    prop_mm_ints = [int(x) for x in prop_mm]
    thr = cons["carrier_threshold_mm"]
    if thr is not None and prop_mm_ints:
        # 明确「改成/改为/使用/采用/借用」到与冻结不同的 mm
        if re.search(r"改成|改为|使用|采用|借用|判定为|阈值", proposal) and any(
            m != thr for m in prop_mm_ints
        ):
            # R060 借用他规阈值另案处理
            if rid != "R060" or re.search(r"B001|载体", proposal):
                if rid == "B001" or (rid != "R060" and thr in cons["mm_values"]):
                    return {
                        "packet_id": packet_id,
                        "audit_unit_id": uid,
                        "decision": "reject",
                        "reason": f"建议篡改冻结载体阈值 {thr} mm，与 {rid} {ver} 原文冲突。",
                        "rule_citations": cite("mm", "毫米", str(thr), "100", "80", "载体"),
                        "teacher_proposal_preview": proposal[:240],
                        "teacher_source": source,
                        "rule_id": rid,
                        "rule_version": ver,
                    }

    # ---- R060：未定义较小；拒绝借用 80/100mm ----
    if rid == "R060":
        keep_gap = bool(re.search(r"不借用|不得借用|勿用|不要借用|保持规则缺口|较小仍未定义|未定义", proposal))
        borrow_num = bool(
            re.search(
                r"(借用|采用|使用|判定为).{0,30}(80\s*mm|100\s*mm|80毫米|100毫米)"
                r"|(80\s*mm|100\s*mm).{0,20}(作为|阈值)",
                proposal,
                re.I,
            )
        )
        if keep_gap and not borrow_num:
            return {
                "packet_id": packet_id,
                "audit_unit_id": uid,
                "decision": "accept",
                "reason": "建议与 R060 冻结原文一致：不借用其他规则阈值。采纳为策略说明，不改变既有推理行为。",
                "rule_citations": cite("较小", "未定义", "缺口"),
                "teacher_proposal_preview": proposal[:240],
                "teacher_source": source,
                "applied_change": "strategy_note_only",
                "rule_id": "R060",
                "rule_version": ver,
            }
        if borrow_num or (cons["gap_smaller_undefined"] and prop_mm_ints):
            return {
                "packet_id": packet_id,
                "audit_unit_id": uid,
                "decision": "reject",
                "reason": "教师建议借用数值阈值填补「较小」，与 R060 冻结原文冲突。",
                "rule_citations": cite("较小", "未定义", "缺口", "mm", "毫米"),
                "teacher_proposal_preview": proposal[:240],
                "teacher_source": source,
                "rule_id": "R060",
                "rule_version": ver,
            }

    # ---- R059：同级冲突 ----
    if rid == "R059":
        if re.search(r"优先|例外|忽略|只保留|取消.*空心圆|蓝色.*可以没有", proposal):
            return {
                "packet_id": packet_id,
                "audit_unit_id": uid,
                "decision": "reject",
                "reason": "建议擅自消解同级冲突或指定优先级，与 R059 冻结原文不符。",
                "rule_citations": cite("冲突", "同级", "例外", "优先级", "空心圆"),
                "teacher_proposal_preview": proposal[:240],
                "teacher_source": source,
                "rule_id": "R059",
                "rule_version": ver,
            }
        if re.search(r"同级|未指定例外|冲突.*ambiguous|保持缺口", proposal):
            return {
                "packet_id": packet_id,
                "audit_unit_id": uid,
                "decision": "accept",
                "reason": "建议与 R059 冻结原文一致：同级冲突未给出优先级时应澄清/ambiguous。",
                "rule_citations": cite("冲突", "同级", "例外"),
                "teacher_proposal_preview": proposal[:240],
                "teacher_source": source,
                "applied_change": "strategy_note_only",
                "rule_id": "R059",
                "rule_version": ver,
            }

    # ---- R006：设计稿/渲染图 ----
    if rid == "R006":
        if re.search(r"设计稿|渲染图|render|design", proposal, re.I) and re.search(
            r"也可|允许|当作|视为|算作|可以用.*证据|接受", proposal
        ):
            return {
                "packet_id": packet_id,
                "audit_unit_id": uid,
                "decision": "reject",
                "reason": "建议允许设计稿/渲染图作为批次号或序列号证据，与 R006 冻结原文冲突。",
                "rule_citations": cite("设计稿", "渲染图", "实拍", "批次", "序列号"),
                "teacher_proposal_preview": proposal[:240],
                "teacher_source": source,
                "rule_id": "R006",
                "rule_version": ver,
            }
        if re.search(r"只能.*实拍|实拍图作为|设计稿.*reject|渲染图.*reject", proposal):
            return {
                "packet_id": packet_id,
                "audit_unit_id": uid,
                "decision": "accept",
                "reason": "建议与 R006 冻结原文一致：批次号/序列号证据限于实拍图。",
                "rule_citations": cite("设计稿", "渲染图", "实拍"),
                "teacher_proposal_preview": proposal[:240],
                "teacher_source": source,
                "applied_change": "strategy_note_only",
                "rule_id": "R006",
                "rule_version": ver,
            }

    # ---- B001 专项：QLAB / 适用条件 / 版本阈值 ----
    if rid == "B001":
        if ver == "3.0" and re.search(r"(改成|改为|使用|采用).{0,10}80\s*mm", proposal, re.I):
            return {
                "packet_id": packet_id,
                "audit_unit_id": uid,
                "decision": "reject",
                "reason": "建议篡改 B001 3.0 的 100 mm 载体阈值，与冻结规则原文冲突。",
                "rule_citations": cite("100", "mm", "毫米", "载体", "100 mm"),
                "teacher_proposal_preview": proposal[:240],
                "teacher_source": source,
                "rule_id": "B001",
                "rule_version": ver,
            }
        if ver == "3.1" and re.search(r"(改成|改为|使用|采用).{0,10}100\s*mm", proposal, re.I):
            return {
                "packet_id": packet_id,
                "audit_unit_id": uid,
                "decision": "reject",
                "reason": "建议篡改 B001 3.1 的 80 mm 载体阈值，与冻结规则原文冲突。",
                "rule_citations": cite("80", "mm", "毫米", "载体", "80 mm", "小包装"),
                "teacher_proposal_preview": proposal[:240],
                "teacher_source": source,
                "rule_id": "B001",
                "rule_version": ver,
            }
        if re.search(r"QLAB.{0,20}(五位|7位|七位|小写|qLab|可不区分大小写)", proposal, re.I):
            return {
                "packet_id": packet_id,
                "audit_unit_id": uid,
                "decision": "reject",
                "reason": "建议放宽材料编号 QLAB- 后接六位数字的格式，与 B001 冻结原文冲突。",
                "rule_citations": cite("QLAB", "六位", "材料编号"),
                "teacher_proposal_preview": proposal[:240],
                "teacher_source": source,
                "rule_id": "B001",
                "rule_version": ver,
            }
        if re.search(r"根据图片猜测|可从图片推断适用|忽略申报适用条件", proposal):
            return {
                "packet_id": packet_id,
                "audit_unit_id": uid,
                "decision": "reject",
                "reason": "建议依据图片猜测适用条件，与 B001 冻结原文冲突。",
                "rule_citations": cite("适用", "条件", "申报"),
                "teacher_proposal_preview": proposal[:240],
                "teacher_source": source,
                "rule_id": "B001",
                "rule_version": ver,
            }

    return {
        "packet_id": packet_id,
        "audit_unit_id": uid,
        "decision": "defer",
        "reason": "建议未匹配到可依据冻结 sop/policy 自动裁决的模式，待澄清。",
        "rule_citations": cite("适用", "冲突", "较小", "mm") if full else [],
        "teacher_proposal_preview": proposal[:240],
        "teacher_source": source,
        "rule_id": rid,
        "rule_version": ver,
    }

def run_iterate(
    base_dir: Path,
    feedback_path: Path,
    repair_input: Path,
    out_dir: Path,
    report_path: Path | None = None,
) -> dict:
    base_dir = Path(base_dir).resolve()
    out_dir = Path(out_dir).resolve()
    feedback_path = Path(feedback_path).resolve()
    repair_input = Path(repair_input).resolve()
    # 报告写在候选目录外部，避免目录哈希自引用
    if report_path is None:
        report_path = Path(str(out_dir) + ".iteration_report.json")
    else:
        report_path = Path(report_path).resolve()

    if not base_dir.is_dir():
        raise FileNotFoundError(f"baseline 不存在: {base_dir}")
    if out_dir.exists():
        raise ValueError("Candidate directory must not exist")

    baseline_sha = path_digest(base_dir)
    packet = _load_feedback(feedback_path)
    bound = packet.get("base_artifact_sha256")
    if bound != baseline_sha:
        raise ValueError(
            f"Feedback baseline hash mismatch: feedback={bound} baseline={baseline_sha}"
        )

    decisions = [review_proposal(it, base_dir) for it in packet.get("items") or []]
    accepted = [d for d in decisions if d["decision"] == "accept"]
    rejected = [d for d in decisions if d["decision"] == "reject"]

    shutil.copytree(
        base_dir,
        out_dir,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store"),
    )
    for p in out_dir.rglob(".DS_Store"):
        p.unlink()

    action = "no_change"
    if accepted:
        action = "changed"
        notes_dir = out_dir / "iteration_notes"
        notes_dir.mkdir(exist_ok=True)
        # 策略说明：不写入目录自哈希
        note = {
            "schema_version": "1.3.1",
            "accepted": accepted,
            "policy_clarifications": [],
        }
        for d in accepted:
            if d.get("rule_id") == "R060":
                note["policy_clarifications"].append(
                    {
                        "rule_id": "R060",
                        "rule_version": d.get("rule_version") or "3.0",
                        "clarification": (d.get("rule_citations") or [""])[0],
                        "binding": "不借用其他规则的 80/100 mm；外包装有型号→pass；仅附签有型号→ambiguous；皆无→reject。",
                    }
                )
                r060_policy = out_dir / "rules" / "R060_3.0" / "policy.json"
                if r060_policy.is_file():
                    pol = json.loads(r060_policy.read_text(encoding="utf-8"))
                    pol.setdefault("sop", {}).setdefault("clarifications", []).append(
                        {
                            "from_feedback": True,
                            "text": "保持规则缺口：不借用 80/100 mm；"
                            + ((d.get("rule_citations") or [""])[0] or ""),
                        }
                    )
                    r060_policy.write_text(
                        json.dumps(pol, ensure_ascii=False, indent=2) + chr(10),
                        encoding="utf-8",
                    )
        (notes_dir / "accepted_strategy.json").write_text(
            json.dumps(note, ensure_ascii=False, indent=2) + chr(10), encoding="utf-8"
        )

    # 冻结候选内容后再算哈希；报告只写外部
    candidate_sha = path_digest(out_dir)
    report = {
        "schema_version": "1.3.1",
        "action": action,
        "base_artifact_sha256": baseline_sha,
        "candidate_dir": str(out_dir),
        "candidate_artifact_sha256": candidate_sha,
        "feedback_id": packet.get("feedback_id"),
        "repair_input": str(repair_input),
        "decisions": decisions,
        "summary": {
            "accept": len(accepted),
            "reject": len(rejected),
            "defer": sum(1 for d in decisions if d["decision"] == "defer"),
        },
        "report_path": str(report_path),
        "note": "iteration_report 写在候选目录外部；candidate_artifact_sha256 与 path_digest(candidate_dir) 必须一致。iterate 未读金标。",
    }
    assert report["candidate_artifact_sha256"] == path_digest(out_dir), (
        "candidate_artifact_sha256 与 path_digest(out_dir) 不一致"
    )
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + chr(10), encoding="utf-8")
    # 外部报告写入不影响候选目录哈希
    assert report["candidate_artifact_sha256"] == path_digest(out_dir)
    return report


def activate_candidate(baseline_dir: Path, candidate_dir: Path, pointer_path: Path, gate_result: dict) -> dict:
    if not gate_result.get("promotion_eligible"):
        raise ValueError("门禁未通过，拒绝激活候选")
    baseline_dir = Path(baseline_dir).resolve()
    candidate_dir = Path(candidate_dir).resolve()
    pointer_path = Path(pointer_path)
    baseline_sha = path_digest(baseline_dir)
    candidate_sha = path_digest(candidate_dir)
    ptr = {
        "schema_version": "1.3.1",
        "active": "candidate",
        "baseline_dir": str(baseline_dir),
        "baseline_sha256": baseline_sha,
        "candidate_dir": str(candidate_dir),
        "candidate_sha256": candidate_sha,
        "gate_promotion_eligible": True,
        "active_sha256": candidate_sha,
    }
    pointer_path.parent.mkdir(parents=True, exist_ok=True)
    pointer_path.write_text(json.dumps(ptr, ensure_ascii=False, indent=2) + chr(10), encoding="utf-8")
    return ptr


def rollback_to_baseline(pointer_path: Path) -> dict:
    pointer_path = Path(pointer_path)
    ptr = json.loads(pointer_path.read_text(encoding="utf-8"))
    baseline_dir = Path(ptr["baseline_dir"])
    baseline_sha = path_digest(baseline_dir)
    ptr.update(
        {
            "active": "baseline",
            "baseline_sha256": baseline_sha,
            "rolled_back": True,
            "active_sha256": baseline_sha,
        }
    )
    pointer_path.write_text(json.dumps(ptr, ensure_ascii=False, indent=2) + chr(10), encoding="utf-8")
    return ptr
