#!/usr/bin/env python3
"""O2 本地 Web 工作台：ThreadingHTTPServer + SQLite，真实调用 build/infer/plugins/iterate。"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import mimetypes
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from path_resolve import ensure_validator_on_path, find_data_root, resolve_rule_dir, resolve_validator_dir  # noqa: E402
ensure_validator_on_path()

from workbench_db import WorkbenchDB, new_id  # noqa: E402
from build_lib import run_build, read_rules_jsonl  # noqa: E402
from artifact_hash import path_digest  # noqa: E402
from iterate_lib import activate_candidate, rollback_to_baseline  # noqa: E402
from plugin_runner import run_plugin_files  # noqa: E402

os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
os.environ.setdefault("PYTHONUTF8", "1")

_DATA_ROOT = find_data_root()
OFFICIAL_60 = (_DATA_ROOT / "01_规则包" / "进阶规则60条.jsonl") if _DATA_ROOT else (HERE / "rules.jsonl")
B001_DIR = resolve_rule_dir() or HERE
PUBLIC_INPUTS = (_DATA_ROOT / "03_公开开发集" / "inputs") if _DATA_ROOT else (HERE / "inputs")
PUBLIC_INPUT_JSONL = PUBLIC_INPUTS / "audit_inputs.jsonl"
PUBLIC_REFS = (_DATA_ROOT / "03_公开开发集" / "references" / "audit_gold.jsonl") if _DATA_ROOT else (HERE / "references" / "audit_gold.jsonl")
VALIDATOR_DIR = resolve_validator_dir()
UI_PATH = HERE / "workbench_ui.html"
PY = HERE / ".venv" / "bin" / "python"

PLUGIN_ENTRY = {
    "conclusion": "plugins.conclusion:evaluate",
    "evidence": "plugins.evidence:evaluate",
    "crash_demo": "plugins.crash_plugin:evaluate",
    "timeout_demo": "plugins.timeout_plugin:evaluate",
}


class State:
    def __init__(self, db: WorkbenchDB, data_dir: Path):
        self.db = db
        self.data_dir = data_dir
        self.lock = threading.RLock()
        self.batch_id: Optional[str] = None
        self.batch_thread: Optional[threading.Thread] = None
        self.batch_stop = threading.Event()
        self.current_proc: Optional[subprocess.Popen] = None
        self.pointer_path = HERE / "结果" / "workbench_active_artifact.json"
        self.artifacts_root = data_dir / "artifacts"
        self.artifacts_root.mkdir(parents=True, exist_ok=True)
        self.exports_dir = data_dir / "exports"
        self.exports_dir.mkdir(parents=True, exist_ok=True)


STATE: Optional[State] = None


def sha256_text(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def json_response(handler: BaseHTTPRequestHandler, code: int, obj: Any) -> None:
    body = json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8")
    handler.send_response(code)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Access-Control-Allow-Origin", "*")
    handler.end_headers()
    handler.wfile.write(body)


def read_body(handler: BaseHTTPRequestHandler) -> dict:
    n = int(handler.headers.get("Content-Length") or 0)
    if n <= 0:
        return {}
    raw = handler.rfile.read(n)
    if not raw:
        return {}
    return json.loads(raw.decode("utf-8"))


def parse_rules_file(path: Path) -> tuple[list[dict], list[dict]]:
    """Return (valid_rules_with_sha, errors). Official schema via build_lib.read_rules_jsonl."""
    valid_rows, bad = read_rules_jsonl(path)
    errors = []
    for b in bad:
        reason = b.get("reason")
        errors.append({
            "line_no": b.get("line_no"),
            "reason": reason,
            "raw": b.get("raw"),
            "next_action": next_action_for_bad_row(reason),
        })
    rules = []
    for row in valid_rows:
        r = dict(row["rule"])
        r["version"] = r.get("version") or r.get("rule_version")
        r["source_sha256"] = sha256_text(r.get("rule_text") or "")
        r["_line_no"] = row["line_no"]
        rules.append(r)
    return rules, errors


_BAD_ROW_TAIL = "合法规则已入库，无需整文件重来。"


def next_action_for_bad_row(reason: Optional[str]) -> str:
    """按坏行原因给出对应的下一步；历史 import_logs 里旧的统一文案在展示时也按此重算。"""
    r = reason or ""
    if r.startswith("缺少 rule_text"):
        return "在该行补上 rule_text 后重导；" + _BAD_ROW_TAIL
    if r.startswith("缺少 rule_id"):
        return "在该行补上缺失的 rule_id / version 后重导；" + _BAD_ROW_TAIL
    if r.startswith("JSON 解析失败") or r.startswith("行不是 JSON 对象"):
        return "修正该行 JSON 后重导；" + _BAD_ROW_TAIL
    return "按该行原因修正后重导；" + _BAD_ROW_TAIL


def normalize_bad_rows(errors: list) -> list[dict]:
    out = []
    for e in errors or []:
        d = dict(e) if isinstance(e, dict) else {"reason": str(e)}
        d["next_action"] = next_action_for_bad_row(d.get("reason"))
        out.append(d)
    return out


def summarize_bad_rows(errors: list) -> dict:
    """摘要覆盖全部坏行：失败对象列全部行号，原因与下一步逐条列出。"""
    rows = normalize_bad_rows(errors)
    nos = [str(r.get("line_no")) for r in rows]
    return {
        "failed_object": "规则 JSONL 第 " + "、".join(nos) + " 行（共 " + str(len(rows)) + " 条坏行）",
        "reason": "；".join("第 " + str(r.get("line_no")) + " 行：" + str(r.get("reason") or "未知") for r in rows),
        "next_action": "；".join("第 " + str(r.get("line_no")) + " 行：" + r["next_action"] for r in rows),
        "bad_rows": rows,
    }


def _plugin_failure_detail(report: Any) -> str:
    """从入库的评估报告里取真实错误信息（最后一个异常行 / error 字段）。"""
    if not isinstance(report, dict):
        return ""
    errs = report.get("errors")
    if isinstance(errs, list):
        for e in errs:
            if isinstance(e, dict) and e.get("detail"):
                lines = [ln.strip() for ln in str(e["detail"]).splitlines() if ln.strip()]
                if lines:
                    return lines[-1][:300]
    if report.get("error"):
        return str(report["error"])[:300]
    return ""


def latest_exceptions() -> dict:
    """P-UX-03：三类异常各自最近一次真实记录（只读 SQLite，不造数据）。"""
    st = STATE
    assert st
    conn = st.db.conn
    with st.lock:
        imp = conn.execute(
            "SELECT * FROM import_logs WHERE bad_count > 0 ORDER BY created_at DESC, rowid DESC LIMIT 1"
        ).fetchone()
        job = conn.execute(
            "SELECT * FROM build_jobs WHERE status='failed' ORDER BY updated_at DESC, rowid DESC LIMIT 1"
        ).fetchone()
        evr = conn.execute(
            "SELECT * FROM eval_reports WHERE status IN ('plugin_failed','plugin_timeout') "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1"
        ).fetchone()

    if imp:
        d = dict(imp)
        try:
            errs = json.loads(d.get("errors_json") or "[]")
        except json.JSONDecodeError:
            errs = []
        bad_import = {
            "occurred": True,
            "log_id": d["log_id"],
            "created_at": d["created_at"],
            "source_path": d.get("source_path"),
            "valid_count": d.get("valid_count"),
            "bad_count": d.get("bad_count"),
            **summarize_bad_rows(errs),
        }
    else:
        bad_import = {"occurred": False, "empty_text": "尚未发生真实的坏规则导入"}

    if job:
        j = dict(job)
        build_failure = {
            "occurred": True,
            "job_id": j["job_id"],
            "rule_id": j.get("rule_id"),
            "version": j.get("version"),
            "status": j.get("status"),
            "error_code": j.get("error_code"),
            "error_message": j.get("error_message"),
            "updated_at": j.get("updated_at"),
            "failed_object": str(j["job_id"]) + "（规则 " + str(j.get("rule_id")) + "@" + str(j.get("version")) + "）",
            "reason": "错误码 " + str(j.get("error_code") or "未记录") + "：" + str(j.get("error_message") or "未记录错误信息"),
            "next_action": "修正规则 JSON（补齐 rule_text）后点「幂等重试」；旧失败记录保留。",
        }
    else:
        build_failure = {"occurred": False, "empty_text": "尚未发生真实的构建失败"}

    if evr:
        e = dict(evr)
        try:
            rep = json.loads(e.get("report_json") or "{}")
        except json.JSONDecodeError:
            rep = {}
        detail = _plugin_failure_detail(rep)
        plugin_failure = {
            "occurred": True,
            "report_id": e["report_id"],
            "plugin_id": e["plugin_id"],
            "status": e["status"],
            "created_at": e["created_at"],
            "detail": detail,
            "failed_object": "插件 " + str(e["plugin_id"]) + "（评估报告 " + str(e["report_id"]) + "）",
            "reason": "状态 " + str(e["status"]) + ("：" + detail if detail else ""),
            "next_action": "在插件列表禁用 " + str(e["plugin_id"]) + "，或重跑其他插件；原始审核结果未受损。",
        }
    else:
        plugin_failure = {"occurred": False, "empty_text": "尚未发生真实的评估插件失败"}

    return {
        "ok": True,
        "db": str(st.db.db_path),
        "bad_import": bad_import,
        "build_failure": build_failure,
        "plugin_failure": plugin_failure,
    }


def import_rules(path: Path, include_b001: bool = False) -> dict:
    st = STATE
    assert st
    rules, errors = parse_rules_file(path)
    inserted = 0
    skipped = 0
    with st.lock:
        for r in rules:
            if st.db.upsert_rule(r):
                inserted += 1
            else:
                skipped += 1
        b001_note = None
        if include_b001:
            # optional; does NOT belong in default "导入全部规则" count of 60
            for name in ("基础规则B001_3.0.json", "基础规则B001_3.1.json"):
                bp = B001_DIR / name
                if not bp.exists():
                    continue
                obj = json.loads(bp.read_text(encoding="utf-8"))
                if "rule_text" not in obj and "text" in obj:
                    obj["rule_text"] = obj["text"]
                obj["version"] = obj.get("version") or obj.get("rule_version") or "3.0"
                obj["source_sha256"] = sha256_text(obj.get("rule_text") or "")
                if st.db.upsert_rule(obj):
                    inserted += 1
                else:
                    skipped += 1
            b001_note = "B001 为可选额外导入；官方 P-TASK-01 计数以 60 个唯一进阶规则 ID 为准。"
        unique_ids = st.db.unique_rule_id_count()
        total_rows = len(st.db.list_rules())
        log_id = st.db.add_import_log(str(path), len(rules), len(errors), unique_ids, errors)
        # advanced-only unique for the official 60 assertion surface
        adv_unique = st.db.conn.execute(
            "SELECT COUNT(DISTINCT rule_id) AS c FROM rules WHERE rule_id LIKE 'R%'"
        ).fetchone()["c"]
    return {
        "ok": True,
        "source": str(path),
        "parsed_valid": len(rules),
        "bad_rows": errors,
        "inserted": inserted,
        "skipped_duplicates": skipped,
        "unique_rule_ids": unique_ids,
        "advanced_unique_rule_ids": adv_unique,
        "total_rule_rows": total_rows,
        "import_log_id": log_id,
        "b001_note": b001_note,
        "message": (
            f"导入完成：合法 {len(rules)} 行，坏行 {len(errors)}；"
            f"唯一 rule_id={unique_ids}（进阶 R*= {adv_unique}）。"
            + (" 请按行号修正后重导坏行。" if errors else "")
        ),
    }


def write_one_rule_jsonl(rule: dict, dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    row = {
        "rule_id": rule["rule_id"],
        "version": rule["version"],
        "rule_text": rule.get("raw_text") or rule.get("rule_text") or "",
    }
    for k in ("title", "family", "material_role_candidates", "rule_name"):
        if rule.get(k) is not None:
            row[k] = rule[k]
    # prefer DB raw_text
    if "raw_text" in rule and rule["raw_text"]:
        row["rule_text"] = rule["raw_text"]
    dest.write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
    return dest


def run_real_build_job(job_id: str, rule_id: str, version: str) -> dict:
    """真实调用 build_lib.run_build（可在子进程中执行以便中断）。"""
    st = STATE
    assert st
    rule = st.db.get_rule(rule_id, version)
    if not rule:
        st.db.update_job(job_id, status="failed", error_code="rule_not_found", error_message=f"{rule_id}@{version} 未导入")
        return {"ok": False, "error_code": "rule_not_found"}

    job_dir = st.artifacts_root / job_id
    rules_path = st.data_dir / "tmp_rules" / f"{job_id}.jsonl"
    write_one_rule_jsonl(rule, rules_path)
    out_dir = job_dir
    if out_dir.exists():
        shutil.rmtree(out_dir)

    st.db.update_job(job_id, status="running", error_code=None, error_message=None)
    # 子进程真实构建，便于 SIGTERM 中断
    cmd = [
        str(PY if PY.exists() else sys.executable),
        "-B",
        str(HERE / "cli.py"),
        "build",
        "--rules",
        str(rules_path),
        "--config",
        str(HERE / "config.json"),
        "--out",
        str(out_dir),
    ]
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["O2_VALIDATOR_DIR"] = str(VALIDATOR_DIR)
    if B001_DIR:
        env["O2_RULE_DIR"] = str(B001_DIR)
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(HERE),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        with st.lock:
            st.current_proc = proc
        stdout, stderr = proc.communicate()
        with st.lock:
            st.current_proc = None
        if st.batch_stop.is_set() and proc.returncode not in (0, None):
            st.db.update_job(
                job_id,
                status="interrupted",
                error_code="interrupted",
                error_message="批量构建被中断",
            )
            return {"ok": False, "error_code": "interrupted", "job_id": job_id}
        if proc.returncode != 0:
            st.db.update_job(
                job_id,
                status="failed",
                error_code="build_failed",
                error_message=(stderr or stdout or f"exit {proc.returncode}")[:2000],
            )
            return {"ok": False, "error_code": "build_failed", "stderr": stderr[-500:], "job_id": job_id}
        if not out_dir.exists():
            st.db.update_job(job_id, status="failed", error_code="missing_artifact", error_message="构建未产出目录")
            return {"ok": False, "error_code": "missing_artifact"}
        digest = path_digest(out_dir)
        art_id = st.db.add_artifact(job_id, str(out_dir), digest)
        st.db.update_job(
            job_id,
            status="built",
            artifact_dir=str(out_dir),
            artifact_sha256=digest,
            error_code=None,
            error_message=None,
        )
        return {"ok": True, "job_id": job_id, "artifact_id": art_id, "artifact_dir": str(out_dir), "artifact_sha256": digest}
    except Exception as e:
        with st.lock:
            st.current_proc = None
        st.db.update_job(job_id, status="failed", error_code="build_exception", error_message=str(e)[:2000])
        return {"ok": False, "error_code": "build_exception", "error": str(e)}


def start_batch(rule_keys: list[tuple[str, str]] | None = None) -> dict:
    st = STATE
    assert st
    with st.lock:
        if st.batch_thread and st.batch_thread.is_alive():
            return {"ok": False, "error": "批量构建仍在进行"}
        st.batch_stop.clear()
        batch_id = new_id("batch_")
        st.batch_id = batch_id
        if rule_keys is None:
            # 仅进阶 60：按官方 P-TASK-01 的 60 个唯一 R* ID
            rows = [r for r in st.db.list_rules() if str(r["rule_id"]).startswith("R")]
            # one version per rule_id (first)
            seen = set()
            keys = []
            for r in rows:
                if r["rule_id"] in seen:
                    continue
                seen.add(r["rule_id"])
                keys.append((r["rule_id"], r["version"]))
        else:
            keys = rule_keys
        job_ids = []
        for rid, ver in keys:
            jid = st.db.create_job(rid, ver, status="pending", batch_id=batch_id)
            job_ids.append(jid)

    def worker():
        for jid in job_ids:
            if st.batch_stop.is_set():
                # mark remaining pending as interrupted
                job = st.db.get_job(jid)
                if job and job["status"] == "pending":
                    st.db.update_job(jid, status="interrupted", error_code="interrupted", error_message="批量中断，未开跑")
                continue
            job = st.db.get_job(jid)
            if not job:
                continue
            run_real_build_job(jid, job["rule_id"], job["version"])
            if st.batch_stop.is_set():
                # if killed mid-job, run_real_build_job may have marked interrupted/failed
                continue

    t = threading.Thread(target=worker, name="batch-build", daemon=True)
    st.batch_thread = t
    t.start()
    return {"ok": True, "batch_id": batch_id, "job_count": len(job_ids), "job_ids": job_ids}


def interrupt_batch() -> dict:
    st = STATE
    assert st
    st.batch_stop.set()
    proc = None
    with st.lock:
        proc = st.current_proc
    killed = False
    if proc and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
        killed = True
        with st.lock:
            st.current_proc = None
    # mark running jobs interrupted
    for j in st.db.list_jobs(batch_id=st.batch_id):
        if j["status"] == "running":
            st.db.update_job(j["job_id"], status="interrupted", error_code="interrupted", error_message="进程被终止")
        elif j["status"] == "pending":
            st.db.update_job(j["job_id"], status="interrupted", error_code="interrupted", error_message="批量中断，未开跑")
    return {
        "ok": True,
        "killed_process": killed,
        "batch_id": st.batch_id,
        "counts": st.db.job_status_counts(st.batch_id),
        "note": "真实 terminate 当前构建子进程；未完成项标 interrupted。",
    }


def resume_batch() -> dict:
    st = STATE
    assert st
    with st.lock:
        if st.batch_thread and st.batch_thread.is_alive():
            return {"ok": False, "error": "仍有构建线程在跑"}
        st.batch_stop.clear()
        batch_id = st.batch_id
        if not batch_id:
            return {"ok": False, "error": "无批量任务"}
        todo = [j for j in st.db.list_jobs(batch_id=batch_id) if j["status"] in ("pending", "interrupted")]
        # reset interrupted/pending to pending for resume; keep built/failed
        resume_ids = []
        for j in todo:
            st.db.update_job(j["job_id"], status="pending", error_code=None, error_message=None)
            resume_ids.append(j["job_id"])
        kept_built = [j for j in st.db.list_jobs(batch_id=batch_id) if j["status"] == "built"]

    def worker():
        for jid in resume_ids:
            if st.batch_stop.is_set():
                job = st.db.get_job(jid)
                if job and job["status"] == "pending":
                    st.db.update_job(jid, status="interrupted", error_code="interrupted", error_message="再次中断")
                continue
            job = st.db.get_job(jid)
            if not job:
                continue
            # 已 built 的不会在 resume_ids 里
            run_real_build_job(jid, job["rule_id"], job["version"])

    t = threading.Thread(target=worker, name="batch-resume", daemon=True)
    st.batch_thread = t
    t.start()
    return {
        "ok": True,
        "batch_id": batch_id,
        "resume_count": len(resume_ids),
        "kept_built_count": len(kept_built),
        "kept_built_job_ids": [j["job_id"] for j in kept_built],
        "kept_built_hashes": [j["artifact_sha256"] for j in kept_built],
    }


def retry_failed_job(old_job_id: str) -> dict:
    st = STATE
    assert st
    old = st.db.get_job(old_job_id)
    if not old:
        return {"ok": False, "error": "job not found"}
    if old["status"] != "failed":
        return {"ok": False, "error": "only failed jobs can retry"}
    # 幂等：同一失败任务若已有未完成/成功的 supersede，则复用
    existing = st.db.conn.execute(
        "SELECT job_id, status FROM build_jobs WHERE superseded_by IS NULL AND parent_sha256=? AND rule_id=? AND version=? AND job_id!=? AND status IN ('pending','running','built')",
        (old_job_id, old["rule_id"], old["version"], old_job_id),
    ).fetchone()
    # use parent_sha256 field to store retry-of link differently — we store old job id in a dedicated way:
    # create one new job; mark old.superseded_by = new
    if old.get("superseded_by"):
        new_j = st.db.get_job(old["superseded_by"])
        if new_j:
            return {
                "ok": True,
                "idempotent": True,
                "old_job_id": old_job_id,
                "new_job_id": new_j["job_id"],
                "new_status": new_j.get("status"),
                "message": "已有重试任务，不重复创建（幂等）",
            }
    new_id_ = st.db.create_job(old["rule_id"], old["version"], status="pending", batch_id=old.get("batch_id"), parent_sha256=old_job_id)
    st.db.update_job(old_job_id, superseded_by=new_id_)
    # run immediately
    if old.get("error_code") == "bad_rule" or old.get("rule_id") == "BAD":
        # 仍用坏规则文件路径，保证失败可复现且不依赖 rules 表
        job_dir = st.artifacts_root / new_id_
        rules_path = st.data_dir / "tmp_rules" / (new_id_ + "_bad.jsonl")
        rules_path.parent.mkdir(parents=True, exist_ok=True)
        rules_path.write_text('{"rule_id":"BAD","version":"0.0"}' + chr(10), encoding="utf-8")
        st.db.update_job(new_id_, status="running")
        try:
            if job_dir.exists():
                shutil.rmtree(job_dir)
            report = run_build(rules_path, {}, job_dir)
            if int(report.get("unique_rules") or 0) == 0:
                raise RuntimeError("坏规则导致 unique_rules=0，构建失败")
            digest = path_digest(job_dir)
            st.db.update_job(new_id_, status="built", artifact_dir=str(job_dir), artifact_sha256=digest)
            result = {"ok": True, "job_id": new_id_, "artifact_sha256": digest}
        except Exception as e:
            st.db.update_job(new_id_, status="failed", error_code="bad_rule", error_message=str(e)[:2000])
            result = {"ok": True, "status": "failed", "error_code": "bad_rule", "error_message": str(e), "job_id": new_id_}
    else:
        result = run_real_build_job(new_id_, old["rule_id"], old["version"])
    result.update({"old_job_id": old_job_id, "new_job_id": new_id_, "old_preserved": True})
    return result


def inject_bad_build() -> dict:
    """注入一条必然失败的构建（坏规则 JSONL），用于 P-TASK-06/10。"""
    st = STATE
    assert st
    batch_id = st.batch_id or new_id("batch_")
    st.batch_id = batch_id
    job_id = st.db.create_job("BAD", "0.0", status="pending", batch_id=batch_id)
    job_dir = st.artifacts_root / job_id
    rules_path = st.data_dir / "tmp_rules" / f"{job_id}_bad.jsonl"
    rules_path.parent.mkdir(parents=True, exist_ok=True)
    # 故意缺 rule_text / 非法 JSON 混合：对 build 而言 valid 为空 → 仍会成功建空产物；
    # 我们改为直接标记失败：调用 build 前写入无法通过的规则，并在包装层检测 unique_rules==0 则失败。
    rules_path.write_text('{"rule_id":"BAD","version":"0.0"}\n', encoding="utf-8")  # missing rule_text
    st.db.update_job(job_id, status="running")
    try:
        if job_dir.exists():
            shutil.rmtree(job_dir)
        report = run_build(rules_path, {}, job_dir)
        # build_lib 对全坏行仍可能产出空 rules；视为失败
        if int(report.get("unique_rules") or 0) == 0:
            raise RuntimeError("坏规则导致 unique_rules=0，构建失败")
        digest = path_digest(job_dir)
        st.db.update_job(job_id, status="built", artifact_dir=str(job_dir), artifact_sha256=digest)
        return {"ok": True, "unexpected_success": True, "job_id": job_id}
    except Exception as e:
        st.db.update_job(
            job_id,
            status="failed",
            error_code="bad_rule",
            error_message=str(e)[:2000],
            artifact_dir=str(job_dir) if job_dir.exists() else None,
        )
        return {
            "ok": True,
            "job_id": job_id,
            "status": "failed",
            "error_code": "bad_rule",
            "error_message": str(e),
            "failed_object": "BAD@0.0",
            "failed_step": "build/read_rules",
            "next_action": "修正规则 JSON（补齐 rule_text）后点「幂等重试」。",
        }


def load_predictions_into_run(preds_path: Path, artifact_sha256: str, artifact_dir: str, input_path: str, note: str = "") -> dict:
    st = STATE
    assert st
    rows = [json.loads(l) for l in preds_path.read_text(encoding="utf-8").splitlines() if l.strip()]
    run_id = st.db.create_run(artifact_sha256, input_path, artifact_dir=artifact_dir, note=note)
    for row in rows:
        st.db.add_prediction(run_id, row)
    st.db.commit()
    return {"run_id": run_id, "count": len(rows), "artifact_sha256": artifact_sha256}


def ensure_mini_infer_input(data_dir: Path) -> Path:
    """在工作目录内建迷你输入目录：一条公开集 JSONL + assets 符号链接到输入原图目录。

    不改协议 infer 的路径语义（仍以 --input 父目录解析相对材料路径）。
    """
    mini_dir = Path(data_dir) / "mini_infer_run"
    mini_dir.mkdir(parents=True, exist_ok=True)
    target_assets = (PUBLIC_INPUTS / "assets").resolve()
    link = mini_dir / "assets"
    if link.exists() or link.is_symlink():
        if not link.is_symlink() or link.resolve() != target_assets:
            if link.is_dir() and not link.is_symlink():
                shutil.rmtree(link)
            else:
                link.unlink()
            link.symlink_to(target_assets, target_is_directory=True)
    else:
        link.symlink_to(target_assets, target_is_directory=True)
    lines = [l for l in PUBLIC_INPUT_JSONL.read_text(encoding="utf-8").splitlines() if l.strip()]
    if not lines:
        raise FileNotFoundError(f"empty public inputs: {PUBLIC_INPUT_JSONL}")
    mini_jsonl = mini_dir / "audit_inputs.jsonl"
    mini_jsonl.write_text(lines[0] + "\n", encoding="utf-8")
    return mini_jsonl


def run_infer(artifact_dir: Path, input_path: Path, out_path: Path, note: str = "") -> dict:
    st = STATE
    assert st
    artifact_dir = Path(artifact_dir).resolve()
    input_path = Path(input_path).resolve()
    out_path = Path(out_path).resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        str(PY if PY.exists() else sys.executable),
        "-B",
        str(HERE / "cli.py"),
        "infer",
        "--input",
        str(input_path),
        "--artifacts",
        str(artifact_dir),
        "--out",
        str(out_path),
    ]
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["O2_VALIDATOR_DIR"] = str(VALIDATOR_DIR)
    if B001_DIR:
        env["O2_RULE_DIR"] = str(B001_DIR)
    r = subprocess.run(cmd, cwd=str(HERE), env=env, capture_output=True, text=True)
    if r.returncode != 0:
        return {
            "ok": False,
            "error": r.stderr or r.stdout,
            "returncode": r.returncode,
            "out_path": str(out_path),
            "input_path": str(input_path),
            "artifact_dir": str(artifact_dir),
        }
    digest = path_digest(artifact_dir)
    rows = [json.loads(l) for l in out_path.read_text(encoding="utf-8").splitlines() if l.strip()]
    statuses = [row.get("execution_status") for row in rows]
    labels = [row.get("label") for row in rows]
    path_errors = [
        row.get("audit_unit_id")
        for row in rows
        if row.get("execution_status") == "error"
        and ("源图路径无法访问" in (row.get("reason") or "") or row.get("error_code") == "material_unreadable_path")
    ]
    business_ok = bool(rows) and all(s != "error" for s in statuses) and not path_errors
    loaded = load_predictions_into_run(out_path, digest, str(artifact_dir), str(input_path), note=note or "infer")
    return {
        "ok": True,
        "business_ok": business_ok,
        "stdout_tail": (r.stdout or "")[-1000:],
        "out_path": str(out_path),
        "input_path": str(input_path),
        "artifact_dir": str(artifact_dir),
        "execution_statuses": statuses,
        "labels": labels,
        "path_errors": path_errors,
        "binding_evidence": "path_digest(artifact_dir) recorded as run artifact_sha256; infer --artifacts pointed at activated candidate",
        **loaded,
    }


def compare_runs(run_a: str, run_b: str) -> dict:
    """用 conclusion 插件标准比较器（metric + _compare）。run_a=baseline, run_b=candidate。"""
    st = STATE
    assert st
    a = st.db.get_run(run_a)
    b = st.db.get_run(run_b)
    if not a or not b:
        return {"ok": False, "error": "run not found"}
    preds_a = [p["raw"] for p in st.db.list_predictions(run_a)]
    preds_b = [p["raw"] for p in st.db.list_predictions(run_b)]
    # write temp files
    tmp = st.data_dir / "compare_tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    pa = tmp / "a.jsonl"
    pb = tmp / "b.jsonl"
    pa.write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in preds_a), encoding="utf-8")
    pb.write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in preds_b), encoding="utf-8")
    # inputs/refs: use public set (gold only after predictions exist — evaluate side)
    inputs = PUBLIC_INPUT_JSONL
    refs = PUBLIC_REFS
    context = {"schema_version": "1.3.1", "purpose": "workbench_compare", "compare_outputs": preds_a}
    report = run_plugin_files(
        PLUGIN_ENTRY["conclusion"],
        inputs,
        pb,  # candidate outputs
        refs,
        context,
        timeout=120,
        workdir=HERE,
    )
    # Also compute label-diff without gold for UI table
    map_a = {p["unit_id"]: p for p in st.db.list_predictions(run_a)}
    map_b = {p["unit_id"]: p for p in st.db.list_predictions(run_b)}
    all_ids = sorted(set(map_a) | set(map_b))
    rows = []
    for uid in all_ids:
        la = (map_a.get(uid) or {}).get("label")
        lb = (map_b.get(uid) or {}).get("label")
        if la == lb:
            kind = "unchanged"
        elif la is None:
            kind = "added"
        elif lb is None:
            kind = "removed"
        else:
            kind = "changed"
        rows.append({"unit_id": uid, "baseline_label": la, "candidate_label": lb, "kind": kind})
    if isinstance(report, dict) and "metrics" not in report and "result" in report:
        inner = report["result"]
    else:
        inner = report
    comparison = (inner.get("metrics") or {}).get("comparison") if isinstance(inner, dict) else None
    return {
        "ok": True,
        "run_a": run_a,
        "run_b": run_b,
        "plugin_report": inner,
        "comparison": comparison,
        "label_diff_rows": rows,
        "label_diff_counts": {
            "unchanged": sum(1 for r in rows if r["kind"] == "unchanged"),
            "changed": sum(1 for r in rows if r["kind"] == "changed"),
            "added": sum(1 for r in rows if r["kind"] == "added"),
            "removed": sum(1 for r in rows if r["kind"] == "removed"),
        },
        "standard_counts": {
            "regressed": (comparison or {}).get("regressed_count"),
            "repaired": (comparison or {}).get("fixed_count"),
            "unchanged_correct": (comparison or {}).get("unchanged_correct_count"),
            "regressed_ids": (comparison or {}).get("regressed_ids"),
            "repaired_ids": (comparison or {}).get("fixed_ids"),
        } if comparison else None,
    }


def export_run(run_id: str) -> dict:
    st = STATE
    assert st
    run = st.db.get_run(run_id)
    if not run:
        return {"ok": False, "error": "run not found"}
    preds = st.db.list_predictions(run_id)
    out_json = st.exports_dir / f"{run_id}.json"
    out_csv = st.exports_dir / f"{run_id}.csv"
    # A/U/Q via conclusion plugin after export materialization
    tmp_preds = st.exports_dir / f"{run_id}.preds.jsonl"
    tmp_preds.write_text("".join(json.dumps(p["raw"], ensure_ascii=False) + "\n" for p in preds), encoding="utf-8")
    metrics = {}
    try:
        report = run_plugin_files(
            PLUGIN_ENTRY["conclusion"],
            PUBLIC_INPUT_JSONL,
            tmp_preds,
            PUBLIC_REFS,
            {"schema_version": "1.3.1", "purpose": "workbench_export"},
            timeout=120,
            workdir=HERE,
        )
        inner = report.get("result") if isinstance(report, dict) and "result" in report else report
        metrics = (inner or {}).get("metrics") or {}
    except Exception as e:
        metrics = {"error": str(e)}
    payload = {
        "run_id": run_id,
        "artifact_sha256": run["artifact_sha256"],
        "input_path": run["input_path"],
        "count": len(preds),
        "metrics": {
            "A": metrics.get("accuracy"),
            "U": metrics.get("correct_decisive_coverage") or metrics.get("U"),
            "Q": metrics.get("quality") or metrics.get("Q"),
        },
        "rows": [
            {
                "unit_id": p["unit_id"],
                "rule_id": p["rule_id"],
                "rule_version": p["rule_version"],
                "label": p["label"],
                "applicability": p["applicability"],
                "artifact_sha256": run["artifact_sha256"],
            }
            for p in preds
        ],
    }
    out_json.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    with out_csv.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(
            f,
            fieldnames=["unit_id", "rule_id", "rule_version", "label", "applicability", "artifact_sha256"],
        )
        w.writeheader()
        for row in payload["rows"]:
            w.writerow(row)
    return {
        "ok": True,
        "run_id": run_id,
        "json_path": str(out_json),
        "csv_path": str(out_csv),
        "row_count": len(preds),
        "metrics": payload["metrics"],
        "unit_ids": [p["unit_id"] for p in preds],
    }


def do_activate(candidate_dir: Path, baseline_dir: Path, gate_report_path: Path, infer_input: Path | None = None) -> dict:
    st = STATE
    assert st
    gate = json.loads(Path(gate_report_path).read_text(encoding="utf-8"))
    ptr = activate_candidate(Path(baseline_dir), Path(candidate_dir), st.pointer_path, gate)
    st.db.set_active_artifact(ptr["active_sha256"], str(Path(candidate_dir).resolve()))
    if infer_input is None:
        infer_input = ensure_mini_infer_input(st.data_dir)
    out = st.data_dir / "infer_after_activate.jsonl"
    infer_result = run_infer(Path(candidate_dir), Path(infer_input), out, note="post-activate")
    ok = bool(infer_result.get("ok") and infer_result.get("business_ok"))
    return {
        "ok": ok,
        "pointer": ptr,
        "infer": infer_result,
        "active_artifact_dir": str(Path(candidate_dir).resolve()),
        "active_sha256": ptr.get("active_sha256"),
    }


def do_rollback() -> dict:
    st = STATE
    assert st
    if not st.pointer_path.exists():
        return {"ok": False, "error": "no pointer"}
    ptr = rollback_to_baseline(st.pointer_path)
    st.db.set_active_artifact(ptr["active_sha256"], ptr["baseline_dir"])
    return {"ok": True, "pointer": ptr}


def run_plugins_eval(outputs_path: Path | None = None) -> dict:
    st = STATE
    assert st
    outputs_path = Path(outputs_path or (HERE / "结果" / "predictions.jsonl"))
    if not outputs_path.exists():
        return {"ok": False, "error": f"missing outputs {outputs_path}"}
    results = []
    for p in st.db.list_plugins():
        pid = p["plugin_id"]
        if not p["enabled"]:
            results.append({
                "plugin_id": pid,
                "status": "skipped_disabled",
                "call_count_after": p["call_count"],
                "message": f"插件 {pid} 已禁用，本次调用次数不增加；可重新启用后重跑。",
                "next_action": "启用该插件或重跑其他已启用插件",
            })
            continue
        entry = p["entry"] or PLUGIN_ENTRY.get(pid)
        timeout = 5.0 if pid == "timeout_demo" else 180.0
        try:
            report = run_plugin_files(
                entry,
                PUBLIC_INPUT_JSONL,
                outputs_path,
                PUBLIC_REFS,
                {"schema_version": "1.3.1", "purpose": "workbench_eval"},
                timeout=timeout,
                workdir=HERE,
            )
            # detect failure wrapper
            status = "ok"
            if isinstance(report, dict):
                errs = report.get("errors") or []
                codes = {e.get("code") for e in errs if isinstance(e, dict)}
                if "plugin_timeout" in codes or report.get("status") == "plugin_timeout":
                    status = "plugin_timeout"
                elif "plugin_failed" in codes or report.get("status") in ("plugin_failed", "error", "failed"):
                    status = "plugin_failed"
                elif codes:
                    status = "plugin_failed"
            st.db.bump_plugin_calls(pid, 1)
            rid = st.db.add_eval_report(pid, status, report if isinstance(report, dict) else {"raw": str(report)})
            results.append({
                "plugin_id": pid,
                "status": status,
                "report_id": rid,
                "call_count_after": st.db.conn.execute("SELECT call_count FROM plugin_configs WHERE plugin_id=?", (pid,)).fetchone()[0],
                "report": report,
                "audit_untouched": True,
                "message": (
                    f"插件 {pid} 状态={status}。原始审核结果未受损，可禁用该插件或重跑其他插件。"
                    if status != "ok"
                    else f"插件 {pid} 报告已产出。"
                ),
                "next_action": "禁用该插件或重跑其他插件" if status != "ok" else None,
            })
        except subprocess.TimeoutExpired:
            st.db.bump_plugin_calls(pid, 1)
            rid = st.db.add_eval_report(pid, "plugin_timeout", {"error": "timeout"})
            results.append({
                "plugin_id": pid,
                "status": "plugin_timeout",
                "report_id": rid,
                "audit_untouched": True,
                "message": f"插件 {pid} 超时 (plugin_timeout)。原始审核结果未受损。",
                "next_action": "禁用该插件或重跑其他插件",
            })
        except Exception as e:
            st.db.bump_plugin_calls(pid, 1)
            rid = st.db.add_eval_report(pid, "plugin_failed", {"error": str(e), "trace": traceback.format_exc()[-1000:]})
            results.append({
                "plugin_id": pid,
                "status": "plugin_failed",
                "report_id": rid,
                "error": str(e),
                "audit_untouched": True,
                "message": f"插件 {pid} 失败 (plugin_failed)：{e}。原始审核结果未受损。",
                "next_action": "禁用该插件或重跑其他插件",
            })
    return {"ok": True, "results": results, "plugins": st.db.list_plugins()}


def safe_media_path(rel: str) -> Path:
    """只允许读取配置的公开集 inputs/ 目录下文件。"""
    base = PUBLIC_INPUTS.resolve()
    # rel may be assets/... or absolute under base
    cand = (base / rel).resolve() if not Path(rel).is_absolute() else Path(rel).resolve()
    if not str(cand).startswith(str(base) + os.sep) and cand != base:
        raise PermissionError("path escapes inputs root")
    if not cand.is_file():
        raise FileNotFoundError(str(cand))
    return cand


def prediction_detail(run_id: str, unit_id: str) -> dict:
    st = STATE
    assert st
    run = st.db.get_run(run_id)
    pred = st.db.get_prediction(run_id, unit_id)
    if not run or not pred:
        return {"ok": False, "error": "not found"}
    rule = st.db.get_rule(pred["rule_id"], pred["rule_version"]) if pred.get("rule_id") else None
    # material paths from input jsonl (with fallback to relative / PUBLIC_INPUT_JSONL)
    materials = []
    inp_candidates = []
    if run.get("input_path"):
        p = Path(run["input_path"])
        inp_candidates.append(p)
        if not p.is_absolute():
            inp_candidates.append(HERE / p)
    inp_candidates.append(PUBLIC_INPUT_JSONL)
    inp_file = next((c for c in inp_candidates if c and c.is_file()), None)
    if inp_file:
        try:
            for line in inp_file.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                obj = json.loads(line)
                if obj.get("audit_unit_id") == unit_id:
                    materials = obj.get("materials") or []
                    break
        except Exception:
            materials = []
    # normalize evidence bbox as normalized_xyxy
    evidence = []
    for e in pred.get("evidence") or []:
        ee = dict(e)
        if "bbox" in ee and "normalized_xyxy" not in ee:
            ee["normalized_xyxy"] = ee["bbox"]
        evidence.append(ee)
    raw = pred.get("raw") or {}
    return {
        "ok": True,
        "run_id": run_id,
        "unit_id": unit_id,
        "rule_id": pred.get("rule_id"),
        "rule_version": pred.get("rule_version"),
        "rule_text": (rule or {}).get("raw_text") or "",
        "rule_source_sha256": (rule or {}).get("source_sha256"),
        "label": pred.get("label"),
        "applicability": pred.get("applicability"),
        "reason_code": pred.get("reason_code") or raw.get("reason_code"),
        "reason_detail": raw.get("reason") or raw.get("detail") or raw.get("message"),
        "evidence": evidence,
        "materials": materials,
        "artifact_sha256": run.get("artifact_sha256"),
        "artifact_dir": run.get("artifact_dir"),
        "artifact_version": raw.get("artifact_version"),
        "raw": raw,
    }


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args) -> None:
        sys.stderr.write("[workbench] " + (fmt % args) + "\n")

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def do_GET(self) -> None:
        try:
            self._get()
        except Exception as e:
            json_response(self, 500, {"ok": False, "error": str(e), "trace": traceback.format_exc()[-1500:]})

    def do_POST(self) -> None:
        try:
            self._post()
        except Exception as e:
            json_response(self, 500, {"ok": False, "error": str(e), "trace": traceback.format_exc()[-1500:]})

    def _get(self) -> None:
        st = STATE
        assert st
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path in ("/", "/index.html", "/workbench"):
            data = UI_PATH.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        if path == "/api/health":
            return json_response(self, 200, {"ok": True, "db": str(st.db.db_path)})

        if path == "/api/rules":
            rules = st.db.list_rules()
            return json_response(self, 200, {
                "ok": True,
                "rules": rules,
                "unique_rule_ids": st.db.unique_rule_id_count(),
                "advanced_unique_rule_ids": st.db.conn.execute(
                    "SELECT COUNT(DISTINCT rule_id) AS c FROM rules WHERE rule_id LIKE 'R%'"
                ).fetchone()["c"],
                "total_rows": len(rules),
                "latest_import": st.db.latest_import_log(),
            })

        if path.startswith("/api/rules/"):
            parts = path.strip("/").split("/")
            # /api/rules/{id}/{ver}
            if len(parts) >= 4:
                rid, ver = parts[2], parts[3]
                rule = st.db.get_rule(rid, ver)
                if not rule:
                    return json_response(self, 404, {"ok": False, "error": "not found"})
                return json_response(self, 200, {"ok": True, "rule": rule})

        if path == "/api/build/jobs":
            failed_only = (qs.get("failed_only") or ["0"])[0] in ("1", "true", "yes")
            raw_bid = (qs.get("batch_id") or [None])[0]
            if raw_bid == "__single__":
                q = "SELECT * FROM build_jobs WHERE batch_id IS NULL"
                args: list[Any] = []
                if failed_only:
                    q += " AND status='failed'"
                q += " ORDER BY created_at DESC, job_id DESC"
                jobs = [dict(r) for r in st.db.conn.execute(q, args).fetchall()]
                counts = {"built": 0, "failed": 0, "pending": 0, "interrupted": 0, "running": 0}
                for r in st.db.conn.execute("SELECT status, COUNT(*) AS c FROM build_jobs WHERE batch_id IS NULL GROUP BY status"):
                    counts[r["status"]] = r["c"]
                counts["total"] = sum(counts.values())
                batch_id = "__single__"
            else:
                if raw_bid == "__all__":
                    batch_id = None
                elif raw_bid:
                    batch_id = raw_bid
                else:
                    batch_id = st.batch_id
                jobs = st.db.list_jobs(batch_id=batch_id, failed_only=failed_only)
                counts = st.db.job_status_counts(batch_id)
            batch_rows = st.db.conn.execute(
                """SELECT batch_id, MIN(created_at) AS created_at, COUNT(*) AS total,
                          SUM(CASE WHEN status='built' THEN 1 ELSE 0 END) AS built,
                          SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END) AS failed,
                          SUM(CASE WHEN status='interrupted' THEN 1 ELSE 0 END) AS interrupted
                   FROM build_jobs WHERE batch_id IS NOT NULL
                   GROUP BY batch_id ORDER BY created_at DESC"""
            ).fetchall()
            single_count = int(st.db.conn.execute("SELECT COUNT(*) AS c FROM build_jobs WHERE batch_id IS NULL").fetchone()["c"])
            return json_response(self, 200, {
                "ok": True,
                "batch_id": batch_id,
                "jobs": jobs,
                "batches": [dict(r) for r in batch_rows],
                "single_count": single_count,
                "counts": counts,
                "batch_running": bool(st.batch_thread and st.batch_thread.is_alive()),
            })

        if path == "/api/runs":
            return json_response(self, 200, {"ok": True, "runs": st.db.list_runs()})

        if path.startswith("/api/runs/") and path.endswith("/predictions"):
            run_id = path.split("/")[3]
            rule_id = (qs.get("rule_id") or [None])[0]
            label = (qs.get("label") or [None])[0]
            preds = st.db.list_predictions(run_id, rule_id=rule_id, label=label)
            # strip heavy raw for list
            lite = [{k: p[k] for k in ("unit_id", "rule_id", "rule_version", "label", "applicability", "reason_code")} for p in preds]
            return json_response(self, 200, {"ok": True, "run_id": run_id, "predictions": lite, "count": len(lite)})

        if path.startswith("/api/runs/") and "/units/" in path:
            # /api/runs/{run}/units/{unit}
            parts = path.strip("/").split("/")
            run_id, unit_id = parts[2], parts[4]
            return json_response(self, 200, prediction_detail(run_id, unit_id))

        if path == "/api/active":
            ptr = None
            if st.pointer_path.exists():
                ptr = json.loads(st.pointer_path.read_text(encoding="utf-8"))
            return json_response(self, 200, {"ok": True, "pointer": ptr, "db_active": st.db.get_active_artifact()})

        if path == "/api/plugins":
            return json_response(self, 200, {"ok": True, "plugins": st.db.list_plugins(), "reports": st.db.list_eval_reports(20)})

        if path == "/api/exceptions":
            return json_response(self, 200, latest_exceptions())

        if path == "/api/persistence_snapshot":
            return json_response(self, 200, {"ok": True, "snapshot": st.db.persistence_snapshot()})

        if path == "/api/media":
            rel = (qs.get("path") or [""])[0]
            try:
                fp = safe_media_path(rel)
            except Exception as e:
                return json_response(self, 403, {"ok": False, "error": str(e)})
            data = fp.read_bytes()
            ctype = mimetypes.guess_type(str(fp))[0] or "application/octet-stream"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(data)
            return

        if path.startswith("/api/export/") and path.endswith("/download.json"):
            run_id = path.split("/")[3]
            fp = st.exports_dir / f"{run_id}.json"
            if not fp.exists():
                return json_response(self, 404, {"ok": False, "error": "export first"})
            data = fp.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        if path.startswith("/api/export/") and path.endswith("/download.csv"):
            run_id = path.split("/")[3]
            fp = st.exports_dir / f"{run_id}.csv"
            if not fp.exists():
                return json_response(self, 404, {"ok": False, "error": "export first"})
            data = fp.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        json_response(self, 404, {"ok": False, "error": f"unknown GET {path}"})

    def _post(self) -> None:
        st = STATE
        assert st
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        body = read_body(self)

        if path == "/api/rules/import":
            if body.get("ensure_bad_mix") or body.get("create_bad_mix"):
                if not OFFICIAL_60.is_file():
                    return json_response(self, 400, {"ok": False, "error": f"找不到规则文件: {OFFICIAL_60}，请通过 --rules-file 指定"})
                mix = st.data_dir / "bad_mix_rules.jsonl"
                goods = [ln for ln in OFFICIAL_60.read_text(encoding="utf-8").splitlines() if ln.strip()]
                good1 = goods[0] if goods else "{}"
                good2 = goods[1] if len(goods) > 1 else good1
                parts = [good1, '{not json', '{"rule_id":"R999","version":"3.0"}', good2]
                mix.write_text(chr(10).join(parts) + chr(10), encoding="utf-8")
                return json_response(self, 200, import_rules(mix, include_b001=False))
            src = Path(body.get("path") or OFFICIAL_60)
            if not src.is_file():
                return json_response(self, 400, {"ok": False, "error": f"找不到规则文件: {src}，请通过 --rules-file 或请求参数 path 指定"})
            include_b001 = bool(body.get("include_b001"))
            return json_response(self, 200, import_rules(src, include_b001=include_b001))

        if path == "/api/build/single":
            rid = body.get("rule_id")
            ver = body.get("version")
            if not rid or not ver:
                # default first advanced rule
                rules = [r for r in st.db.list_rules() if str(r["rule_id"]).startswith("R")]
                if not rules:
                    return json_response(self, 400, {"ok": False, "error": "no rules imported"})
                rid, ver = rules[0]["rule_id"], rules[0]["version"]
            job_id = st.db.create_job(rid, ver, status="pending")
            result = run_real_build_job(job_id, rid, ver)
            result["rule_id"] = rid
            result["version"] = ver
            result["job"] = st.db.get_job(job_id)
            return json_response(self, 200, result)

        if path == "/api/build/batch/start":
            return json_response(self, 200, start_batch())

        if path == "/api/build/batch/interrupt":
            return json_response(self, 200, interrupt_batch())

        if path == "/api/build/batch/resume":
            return json_response(self, 200, resume_batch())

        if path == "/api/build/inject_bad":
            return json_response(self, 200, inject_bad_build())

        if path.startswith("/api/build/retry/"):
            job_id = path.strip("/").split("/")[-1]
            return json_response(self, 200, retry_failed_job(job_id))

        if path == "/api/infer":
            art = Path(body.get("artifacts") or (HERE / "baseline"))
            inp = Path(body.get("input") or PUBLIC_INPUT_JSONL)
            out = Path(body.get("out") or (st.data_dir / "infer_out.jsonl"))
            return json_response(self, 200, run_infer(art, inp, out, note=body.get("note") or "api_infer"))

        if path == "/api/runs/load_predictions":
            preds = Path(body["predictions"])
            art_dir = Path(body.get("artifacts") or (HERE / "baseline"))
            digest = body.get("artifact_sha256") or path_digest(art_dir)
            inp = body.get("input_path") or str(PUBLIC_INPUT_JSONL)
            return json_response(self, 200, {"ok": True, **load_predictions_into_run(preds, digest, str(art_dir), inp, note=body.get("note") or "loaded")})

        if path == "/api/compare":
            return json_response(self, 200, compare_runs(body["run_a"], body["run_b"]))

        if path == "/api/export":
            return json_response(self, 200, export_run(body["run_id"]))

        if path == "/api/activate":
            cand = Path(body.get("candidate") or (HERE / "验收" / "iteration" / "candidate"))
            base = Path(body.get("baseline") or (HERE / "baseline"))
            gate = Path(body.get("gate_report") or (HERE / "结果" / "gate_report.json"))
            return json_response(self, 200, do_activate(cand, base, gate))

        if path == "/api/rollback":
            return json_response(self, 200, do_rollback())

        if path == "/api/plugins/set":
            st.db.set_plugin_enabled(body["plugin_id"], bool(body.get("enabled")))
            return json_response(self, 200, {"ok": True, "plugins": st.db.list_plugins()})

        if path == "/api/plugins/reset_counts":
            st.db.reset_plugin_calls(body.get("plugin_id"))
            return json_response(self, 200, {"ok": True, "plugins": st.db.list_plugins()})

        if path == "/api/evaluate":
            return json_response(self, 200, run_plugins_eval(Path(body["outputs"]) if body.get("outputs") else None))

        json_response(self, 404, {"ok": False, "error": f"unknown POST {path}"})


def main(argv: list[str] | None = None) -> None:
    import argparse
    global STATE, OFFICIAL_60, B001_DIR, PUBLIC_INPUTS, PUBLIC_INPUT_JSONL, PUBLIC_REFS, VALIDATOR_DIR
    ap = argparse.ArgumentParser(description="O2 workbench server")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--db", default=str(HERE / "workbench_data" / "workbench.db"))
    ap.add_argument("--data-root", default=None, help="可选：官方数据资料包根目录")
    ap.add_argument("--rules-file", default=None, help="可选：进阶规则 60 条 JSONL 路径")
    ap.add_argument("--b001-dir", default=None, help="可选：基础规则 B001 JSON 所在目录")
    ap.add_argument("--public-inputs", default=None, help="可选：公开集 inputs 目录或 audit_inputs.jsonl")
    ap.add_argument("--public-refs", default=None, help="可选：公开集 audit_gold.jsonl 路径")
    ap.add_argument("--validator-dir", default=None, help="可选：官方校验工具目录")
    args = ap.parse_args(argv)

    root = find_data_root(args.data_root)
    if args.validator_dir:
        VALIDATOR_DIR = ensure_validator_on_path(args.validator_dir, root)
    elif root:
        VALIDATOR_DIR = ensure_validator_on_path(None, root)
    if args.rules_file:
        OFFICIAL_60 = Path(args.rules_file).resolve()
    elif root and (root / "01_规则包" / "进阶规则60条.jsonl").is_file():
        OFFICIAL_60 = root / "01_规则包" / "进阶规则60条.jsonl"
    if args.b001_dir:
        B001_DIR = Path(args.b001_dir).resolve()
    elif root and (root / "01_规则包").is_dir():
        B001_DIR = root / "01_规则包"
    if args.public_inputs:
        pi = Path(args.public_inputs).resolve()
        if pi.is_file():
            PUBLIC_INPUT_JSONL = pi
            PUBLIC_INPUTS = pi.parent
        else:
            PUBLIC_INPUTS = pi
            PUBLIC_INPUT_JSONL = pi / "audit_inputs.jsonl"
    elif root and (root / "03_公开开发集" / "inputs").is_dir():
        PUBLIC_INPUTS = root / "03_公开开发集" / "inputs"
        PUBLIC_INPUT_JSONL = PUBLIC_INPUTS / "audit_inputs.jsonl"
    if args.public_refs:
        PUBLIC_REFS = Path(args.public_refs).resolve()
    elif root and (root / "03_公开开发集" / "references" / "audit_gold.jsonl").is_file():
        PUBLIC_REFS = root / "03_公开开发集" / "references" / "audit_gold.jsonl"

    db_path = Path(args.db).resolve()
    data_dir = db_path.parent
    data_dir.mkdir(parents=True, exist_ok=True)
    db = WorkbenchDB(db_path)
    STATE = State(db, data_dir)
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(json.dumps({
        "workbench": True,
        "host": args.host,
        "port": args.port,
        "db": str(db_path),
        "url": f"http://{args.host}:{args.port}/",
    }, ensure_ascii=False), flush=True)

    def _stop(signum, frame):
        print("shutting down", signum, flush=True)
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    try:
        server.serve_forever()
    finally:
        db.close()


if __name__ == "__main__":
    main()
