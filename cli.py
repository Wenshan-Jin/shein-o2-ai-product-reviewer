#!/usr/bin/env python3
"""O2 CLI：协议 1.3.1 五命令入口（build/infer/annotate/iterate/evaluate）及门禁/工作台工具。"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from path_resolve import ensure_validator_on_path, resolve_rule_dir  # noqa: E402
ensure_validator_on_path()

from build_lib import run_build  # noqa: E402
from engine.executor import execute_unit, ARTIFACT_VERSION  # noqa: E402
from plugin_runner import run_plugin_files  # noqa: E402
from iterate_lib import run_iterate, activate_candidate, rollback_to_baseline  # noqa: E402
from annotate_lib import run_annotate, verify_artifacts  # noqa: E402
from gate_lib import run_gate  # noqa: E402
from artifact_hash import path_digest  # noqa: E402


def read_jsonl(path: Path):
    return [json.loads(l) for l in Path(path).read_text(encoding="utf-8").splitlines() if l.strip()]


def write_jsonl(path: Path, rows):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + chr(10) for r in rows), encoding="utf-8")


def write_json(path: Path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + chr(10), encoding="utf-8")


def cmd_build(args):
    config = {}
    if args.config:
        config = json.loads(Path(args.config).read_text(encoding="utf-8"))
    out = Path(args.out).resolve()
    report = run_build(Path(args.rules).resolve(), config, out)
    print(json.dumps({
        "unique_rules": report["unique_rules"],
        "unique_advanced": report["unique_advanced"],
        "unique_b001": report["unique_b001"],
        "bad_rows": report["bad_rows"],
        "duplicates": len(report["duplicates"]),
        "engine_sha256": report["engine_sha256"],
        "artifact_root_sha256": report["artifact_root_sha256"],
        "out": str(out),
    }, ensure_ascii=False, indent=2))


def cmd_infer(args):
    """协议：infer --input --artifacts --out。校验产物清单哈希；执行用本包 engine（与 baseline/engine 同步）。"""
    inp = Path(args.input).resolve()
    artifacts = Path(args.artifacts).resolve()
    out = Path(args.out).resolve()
    engine_dir = artifacts / "engine"
    if not engine_dir.is_dir():
        raise FileNotFoundError(f"artifacts 缺少 engine: {engine_dir}")
    # 校验传入产物的 manifest 与目录 SHA（官方 path_digest）
    art_info = verify_artifacts(artifacts)
    print(json.dumps({"artifacts_verified": True, **{k: art_info[k] for k in ("engine_sha256", "entries_checked", "artifact_version")}}, ensure_ascii=False))
    # 说明：Python 已加载的是本目录 engine/ 源码；build 时已把同一份同步进 artifacts/engine。
    # 这里强制校验哈希一致，避免评委传入被篡改的产物仍静默通过。
    sys.path.insert(0, str(artifacts))
    tasks = read_jsonl(inp)
    input_dir = inp.parent
    rule_dir = resolve_rule_dir(getattr(args, "rule_dir", None))
    ctx = {"rule_dir": rule_dir, "artifacts": str(artifacts), "artifact_check": art_info}
    preds, traces = [], []
    for i, task in enumerate(tasks, 1):
        row, trace = execute_unit(task, input_dir, ctx)
        # artifact_version 与产物一致
        row["artifact_version"] = ARTIFACT_VERSION
        preds.append(row)
        traces.append(trace)
        print(f"[{i}/{len(tasks)}] {row['audit_unit_id']} {row['rule_id']}@{row['rule_version']} "
              f"label={row['label']} app={row['applicability']} {row['reason_code']}")
    write_jsonl(out, preds)
    write_jsonl(Path(str(out) + ".trace.jsonl"), traces)
    print("artifact_version", ARTIFACT_VERSION)
    print("artifacts", artifacts)
    print("wrote", out)


def cmd_annotate(args):
    """annotate --input --targets --artifacts --out。校验产物哈希后抽取字段行。"""
    summary = run_annotate(
        Path(args.input).resolve(),
        Path(args.targets).resolve(),
        Path(args.artifacts).resolve(),
        Path(args.out).resolve(),
        rule_dir=resolve_rule_dir(getattr(args, "rule_dir", None)),
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))


def cmd_iterate(args):
    out_dir = Path(args.out).resolve()
    # 外部报告：避免候选目录哈希自引用
    report_path = Path(getattr(args, "report", None) or (str(out_dir) + ".iteration_report.json"))
    report = run_iterate(
        Path(args.base).resolve(),
        Path(args.feedback).resolve(),
        Path(args.input).resolve(),
        out_dir,
        report_path=report_path,
    )
    # 逐字符核对
    actual = path_digest(out_dir)
    assert report["candidate_artifact_sha256"] == actual, (
        report["candidate_artifact_sha256"], actual
    )
    print(json.dumps({
        "action": report["action"],
        "base_artifact_sha256": report["base_artifact_sha256"],
        "candidate_artifact_sha256": report["candidate_artifact_sha256"],
        "candidate_artifact_sha256_matches_path_digest": report["candidate_artifact_sha256"] == actual,
        "report_path": str(report_path),
        "summary": report["summary"],
        "decisions": [
            {"packet_id": d["packet_id"], "decision": d["decision"], "reason": d["reason"][:120]}
            for d in report["decisions"]
        ],
        "out": str(out_dir),
    }, ensure_ascii=False, indent=2))


def cmd_evaluate(args):
    timeout = args.timeout
    if timeout is None and os.environ.get("PLUGIN_TIMEOUT_SECONDS"):
        timeout = float(os.environ["PLUGIN_TIMEOUT_SECONDS"])
    context = {
        "schema_version": "1.3.1",
        "purpose": "public_development",
        "inputs_path": str(Path(args.inputs).resolve()),
        "input_dir": str(Path(args.inputs).resolve().parent),
    }
    if getattr(args, "compare_outputs", None):
        context["compare_outputs"] = read_jsonl(Path(args.compare_outputs).resolve())

    # 插件 ID 映射
    plugin_map = {
        "conclusion": "plugins.conclusion:evaluate",
        "evidence": "plugins.evidence:evaluate",
        "crash": "plugins.crash_plugin:evaluate",
        "timeout": "plugins.timeout_plugin:evaluate",
    }
    entry = plugin_map.get(args.plugin, args.plugin)
    report = run_plugin_files(
        entry,
        Path(args.inputs).resolve(),
        Path(args.outputs).resolve(),
        Path(args.references).resolve(),
        context,
        timeout=timeout,
        workdir=HERE,
    )
    write_json(args.out, report)
    # 摘要打印
    m = report.get("metrics") or {}
    print(json.dumps({
        "plugin_id": report.get("plugin_id"),
        "errors": report.get("errors"),
        "metrics_summary": {k: m.get(k) for k in list(m)[:20]},
        "isolation_unchanged": (report.get("isolation") or {}).get("original_files_unchanged"),
        "out": str(Path(args.out).resolve()),
    }, ensure_ascii=False, indent=2))


def cmd_gate(args):
    """评估侧门禁（显式传 references），不是 iterate 的一部分。"""
    repair_tasks = read_jsonl(args.repair_inputs)
    protected_tasks = read_jsonl(args.protected_inputs)
    repair_refs = read_jsonl(args.repair_references)
    protected_refs = read_jsonl(args.protected_references)
    result = run_gate(
        repair_refs, repair_tasks, protected_refs, protected_tasks,
        read_jsonl(args.baseline_repair_outputs),
        read_jsonl(args.candidate_repair_outputs),
        read_jsonl(args.baseline_protected_outputs),
        read_jsonl(args.candidate_protected_outputs),
    )
    # 哈希未变检查（评估前后由调用方提供记录；此处核对当前目录）
    if args.baseline_dir and args.candidate_dir:
        result["baseline_sha256_now"] = path_digest(Path(args.baseline_dir))
        result["candidate_sha256_now"] = path_digest(Path(args.candidate_dir))
        if args.baseline_sha_before:
            result["baseline_hash_unchanged"] = result["baseline_sha256_now"] == args.baseline_sha_before
        if args.candidate_sha_before:
            result["candidate_hash_unchanged"] = result["candidate_sha256_now"] == args.candidate_sha_before
        if result.get("baseline_hash_unchanged") is False or result.get("candidate_hash_unchanged") is False:
            result["promotion_eligible"] = False
            result.setdefault("errors", []).append({"code": "artifact_hash_changed_during_eval"})
    write_json(args.out, result)
    print(json.dumps({
        "promotion_eligible": result.get("promotion_eligible"),
        "comparison_inputs_valid": result.get("comparison_inputs_valid"),
        "overlap_ids": result.get("overlap_ids"),
        "new_execution_failure_ids": result.get("new_execution_failure_ids"),
        "out": str(Path(args.out).resolve()),
    }, ensure_ascii=False, indent=2))


def cmd_activate(args):
    gate = json.loads(Path(args.gate_report).read_text(encoding="utf-8"))
    ptr = activate_candidate(Path(args.base), Path(args.candidate), Path(args.pointer), gate)
    print(json.dumps(ptr, ensure_ascii=False, indent=2))


def cmd_rollback(args):
    ptr = rollback_to_baseline(Path(args.pointer))
    print(json.dumps(ptr, ensure_ascii=False, indent=2))


def cmd_workbench(args):
    """本地 Web 工作台（不影响既有五命令）。"""
    from workbench_server import main as workbench_main
    wb_args = ["--host", args.host, "--port", str(args.port), "--db", args.db]
    for flag, attr in (
        ("--data-root", "data_root"),
        ("--rules-file", "rules_file"),
        ("--b001-dir", "b001_dir"),
        ("--public-inputs", "public_inputs"),
        ("--public-refs", "public_refs"),
        ("--validator-dir", "validator_dir"),
    ):
        val = getattr(args, attr, None)
        if val:
            wb_args.extend([flag, str(val)])
    workbench_main(wb_args)


def cmd_hash(args):
    print(path_digest(Path(args.path).resolve()))


def main():
    ap = argparse.ArgumentParser(description="O2 审核系统 CLI（协议 1.3.1）")
    ap.add_argument("--validator-dir", default=None, help="可选：官方校验工具目录（覆盖自动探测与内置 official/）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("build")
    b.add_argument("--rules", required=True)
    b.add_argument("--config", default=None)
    b.add_argument("--out", required=True)

    i = sub.add_parser("infer")
    i.add_argument("--input", required=True)
    i.add_argument("--artifacts", required=True)
    i.add_argument("--out", required=True)
    i.add_argument("--rule-dir", default=None, help="可选：官方规则目录（B001 JSON 兜底路径）")

    a = sub.add_parser("annotate")
    a.add_argument("--input", required=True)
    a.add_argument("--targets", required=True)
    a.add_argument("--artifacts", required=True)
    a.add_argument("--out", required=True)
    a.add_argument("--rule-dir", default=None, help="可选：官方规则目录（B001 JSON 兜底路径）")

    it = sub.add_parser("iterate")
    it.add_argument("--base", required=True)
    it.add_argument("--feedback", required=True)
    it.add_argument("--input", required=True)
    it.add_argument("--out", required=True)
    it.add_argument("--report", default=None, help="外部 iteration_report 路径（默认 <out>.iteration_report.json）")

    e = sub.add_parser("evaluate")
    e.add_argument("--plugin", required=True)
    e.add_argument("--inputs", required=True)
    e.add_argument("--outputs", required=True)
    e.add_argument("--references", required=True)
    e.add_argument("--out", required=True)
    e.add_argument("--timeout", type=float, default=None)
    e.add_argument("--compare-outputs", default=None, help="可选：对照预测 JSONL（两版对比）")

    g = sub.add_parser("gate", help="评估侧保护集门禁（显式 references）")
    g.add_argument("--repair-inputs", required=True)
    g.add_argument("--protected-inputs", required=True)
    g.add_argument("--repair-references", required=True)
    g.add_argument("--protected-references", required=True)
    g.add_argument("--baseline-repair-outputs", required=True)
    g.add_argument("--candidate-repair-outputs", required=True)
    g.add_argument("--baseline-protected-outputs", required=True)
    g.add_argument("--candidate-protected-outputs", required=True)
    g.add_argument("--baseline-dir", default=None)
    g.add_argument("--candidate-dir", default=None)
    g.add_argument("--baseline-sha-before", default=None)
    g.add_argument("--candidate-sha-before", default=None)
    g.add_argument("--out", required=True)

    ac = sub.add_parser("activate")
    ac.add_argument("--base", required=True)
    ac.add_argument("--candidate", required=True)
    ac.add_argument("--gate-report", required=True)
    ac.add_argument("--pointer", required=True)

    rb = sub.add_parser("rollback")
    rb.add_argument("--pointer", required=True)

    h = sub.add_parser("hash")
    h.add_argument("--path", required=True)

    w = sub.add_parser("workbench", help="本地 Web 工作台（P-TASK / P-UX）")
    w.add_argument("--host", default="127.0.0.1")
    w.add_argument("--port", type=int, default=8765)
    w.add_argument("--db", default=str(HERE / "workbench_data" / "workbench.db"))
    w.add_argument("--data-root", default=None, help="可选：官方数据资料包根目录（含 01_规则包 / 03_公开开发集）")
    w.add_argument("--rules-file", default=None, help="可选：进阶规则 60 条 JSONL 路径")
    w.add_argument("--b001-dir", default=None, help="可选：含基础规则 B001_3.0/3.1 JSON 的目录")
    w.add_argument("--public-inputs", default=None, help="可选：公开开发集 inputs 目录（含 audit_inputs.jsonl 与 assets/）")
    w.add_argument("--public-refs", default=None, help="可选：公开开发集 audit_gold.jsonl 路径")
    w.add_argument("--validator-dir", default=None, help="可选：官方校验工具目录")

    args = ap.parse_args()
    if getattr(args, "validator_dir", None):
        ensure_validator_on_path(args.validator_dir)
    if args.cmd == "build":
        cmd_build(args)
    elif args.cmd == "infer":
        cmd_infer(args)
    elif args.cmd == "annotate":
        cmd_annotate(args)
    elif args.cmd == "iterate":
        cmd_iterate(args)
    elif args.cmd == "evaluate":
        cmd_evaluate(args)
    elif args.cmd == "gate":
        cmd_gate(args)
    elif args.cmd == "activate":
        cmd_activate(args)
    elif args.cmd == "rollback":
        cmd_rollback(args)
    elif args.cmd == "workbench":
        cmd_workbench(args)
    elif args.cmd == "hash":
        cmd_hash(args)


if __name__ == "__main__":
    main()
