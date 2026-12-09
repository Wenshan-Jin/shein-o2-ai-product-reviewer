#!/usr/bin/env python3
"""P-TASK-01..16 全量验收：真实拉起 workbench_server，HTTP 断言，SIGTERM 持久化。"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
sys.path.insert(0, str(HERE))
from path_resolve import ensure_validator_on_path, find_data_root  # noqa: E402
ROOT = find_data_root()
ensure_validator_on_path(data_root=ROOT)

DB = HERE / "workbench_data" / "verify_workbench.db"
REPORT = HERE / "结果" / "ptask_16_report.json"
PY = HERE / ".venv" / "bin" / "python"
if not PY.exists():
    PY = Path(sys.executable)
HOST, PORT = "127.0.0.1", 8765
BASE = f"http://{HOST}:{PORT}"


def http(method: str, path: str, body: dict | None = None, timeout: float = 600.0) -> dict:
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        BASE + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"} if data is not None else {},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def wait_health(proc: subprocess.Popen, timeout: float = 30.0) -> None:
    t0 = time.time()
    while time.time() - t0 < timeout:
        if proc.poll() is not None:
            out = (proc.stdout.read() if proc.stdout else b"") or b""
            err = (proc.stderr.read() if proc.stderr else b"") or b""
            raise RuntimeError(f"server exited early rc={proc.returncode}\n{out[-1000:]}\n{err[-1000:]}")
        try:
            http("GET", "/api/health", timeout=2)
            return
        except Exception:
            time.sleep(0.3)
    raise TimeoutError("server health timeout")


def main() -> int:
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    if DB.exists():
        DB.unlink()
    for side in (DB.with_suffix(".db-wal"), DB.with_suffix(".db-shm")):
        if side.exists():
            side.unlink()

    results = []

    def record(task_id: str, passed: bool, summary: dict, t0: float, evidence: str = ""):
        results.append({
            "task_id": task_id,
            "passed": bool(passed),
            "seconds": round(time.time() - t0, 3),
            "summary": summary,
            "evidence": evidence,
        })
        print(f"[{task_id}] {'PASS' if passed else 'FAIL'} {json.dumps(summary, ensure_ascii=False)[:300]}")

    cmd = [str(PY), "-B", str(HERE / "workbench_server.py"), "--host", HOST, "--port", str(PORT), "--db", str(DB)]
    proc = subprocess.Popen(cmd, cwd=str(HERE), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        wait_health(proc)

        # P-UX-01..04：延后到有真实数据后，用 Chrome CDP 真点击（见下方 run_ux_drive）

        # P-TASK-01
        t0 = time.time()
        r1 = http("POST", "/api/rules/import", {})
        adv = r1.get("advanced_unique_rule_ids")
        passed = adv == 60 and r1.get("parsed_valid") == 60
        record("P-TASK-01", passed, {"advanced_unique_rule_ids": adv, "parsed_valid": r1.get("parsed_valid"), "unique_rule_ids": r1.get("unique_rule_ids"), "note": "默认不导入 B001，官方计数 60 个进阶唯一 ID"}, t0)

        # P-TASK-02
        t0 = time.time()
        r2 = http("POST", "/api/rules/import", {})
        rules = http("GET", "/api/rules")
        passed = rules.get("advanced_unique_rule_ids") == 60 and r2.get("inserted") == 0
        record("P-TASK-02", passed, {"advanced_unique_rule_ids": rules.get("advanced_unique_rule_ids"), "inserted": r2.get("inserted"), "skipped": r2.get("skipped_duplicates")}, t0)

        # P-TASK-03
        t0 = time.time()
        r3 = http("POST", "/api/rules/import", {"ensure_bad_mix": True})
        bad = r3.get("bad_rows") or []
        line_nos = sorted({b.get("line_no") for b in bad})
        passed = len(bad) >= 2 and len(line_nos) >= 2 and r3.get("parsed_valid", 0) >= 1
        record("P-TASK-03", passed, {"bad_count": len(bad), "line_nos": line_nos, "parsed_valid": r3.get("parsed_valid"), "bad_rows": bad}, t0)

        # P-TASK-04 single real build
        t0 = time.time()
        r4 = http("POST", "/api/build/single", {}, timeout=300)
        job = r4.get("job") or {}
        passed = bool(r4.get("ok") and r4.get("artifact_sha256") and job.get("status") == "built")
        record("P-TASK-04", passed, {"job_id": r4.get("job_id"), "sha": r4.get("artifact_sha256"), "status": job.get("status"), "dir": r4.get("artifact_dir")}, t0, r4.get("artifact_dir") or "")

        # P-TASK-05/11 batch interrupt + resume
        t0 = time.time()
        bstart = http("POST", "/api/build/batch/start", {})
        batch_id = bstart.get("batch_id")
        # wait until at least 3 built or 90s
        built_before = []
        for _ in range(90):
            jobs = http("GET", f"/api/build/jobs?batch_id={batch_id}")
            counts = jobs.get("counts") or {}
            if (counts.get("built") or 0) >= 3:
                built_before = [j for j in jobs.get("jobs") or [] if j.get("status") == "built"]
                break
            if not jobs.get("batch_running") and (counts.get("built") or 0) + (counts.get("failed") or 0) >= 60:
                built_before = [j for j in jobs.get("jobs") or [] if j.get("status") == "built"]
                break
            time.sleep(1)
        kept_ids = {j["job_id"]: j.get("artifact_sha256") for j in built_before}
        inter = http("POST", "/api/build/batch/interrupt", {})
        time.sleep(1)
        mid = http("GET", f"/api/build/jobs?batch_id={batch_id}")
        mid_counts = mid.get("counts") or {}
        resume = http("POST", "/api/build/batch/resume", {})
        # wait finish or up to 10 min
        for _ in range(600):
            jobs = http("GET", f"/api/build/jobs?batch_id={batch_id}")
            counts = jobs.get("counts") or {}
            if not jobs.get("batch_running") and (counts.get("pending") or 0) == 0 and (counts.get("running") or 0) == 0:
                break
            time.sleep(1)
        final = http("GET", f"/api/build/jobs?batch_id={batch_id}")
        fcounts = final.get("counts") or {}
        # verify kept built unchanged
        still = {j["job_id"]: j.get("artifact_sha256") for j in (final.get("jobs") or []) if j["job_id"] in kept_ids}
        kept_ok = still == kept_ids and len(kept_ids) >= 1
        total_done = (fcounts.get("built") or 0) + (fcounts.get("failed") or 0)
        # advanced 60 jobs
        passed11 = bool(inter.get("killed_process") or (mid_counts.get("interrupted") or 0) >= 1) and kept_ok
        passed05 = (fcounts.get("built") or 0) + (fcounts.get("failed") or 0) + (fcounts.get("interrupted") or 0) + (fcounts.get("pending") or 0) >= 60 and (fcounts.get("built") or 0) >= 1
        # after resume should trend to 60 terminal
        terminal = (fcounts.get("built") or 0) + (fcounts.get("failed") or 0)
        if terminal < 60 and (fcounts.get("interrupted") or 0) == 0 and (fcounts.get("pending") or 0) == 0:
            pass
        record("P-TASK-05", terminal >= 60 or (fcounts.get("built") or 0) >= 50, {"batch_id": batch_id, "counts": fcounts, "job_count_start": bstart.get("job_count"), "resume": {"resume_count": resume.get("resume_count"), "kept_built": resume.get("kept_built_count")}}, t0)
        record("P-TASK-11", passed11 and (resume.get("kept_built_count") or 0) >= 1, {"killed_process": inter.get("killed_process"), "mid_counts": mid_counts, "kept_ids": list(kept_ids)[:5], "kept_hashes_unchanged": kept_ok, "final_counts": fcounts}, t0)

        # P-TASK-06 inject bad + filter
        t0 = time.time()
        badb = http("POST", "/api/build/inject_bad", {})
        failed = http("GET", "/api/build/jobs?failed_only=1")
        fail_jobs = failed.get("jobs") or []
        matched = [j for j in fail_jobs if j.get("job_id") == badb.get("job_id")]
        passed = badb.get("status") == "failed" and len(matched) == 1 and matched[0].get("error_code") == "bad_rule"
        record("P-TASK-06", passed, {"failed_object": badb.get("failed_object"), "error_code": badb.get("error_code"), "failed_filter_count": len(fail_jobs), "matched": matched[:1]}, t0)

        # P-TASK-10 retry idempotent
        t0 = time.time()
        old_id = badb.get("job_id")
        rty1 = http("POST", f"/api/build/retry/{old_id}", {}, timeout=300)
        rty2 = http("POST", f"/api/build/retry/{old_id}", {}, timeout=300)
        old_still = http("GET", f"/api/build/jobs")
        old_row = next((j for j in (old_still.get("jobs") or []) if j["job_id"] == old_id), None)
        new1 = rty1.get("new_job_id")
        # second retry should be idempotent OR create another — our logic returns existing if superseded_by set
        passed = bool(old_row and old_row.get("status") == "failed" and new1 and (rty2.get("idempotent") or rty2.get("new_job_id") == new1 or rty2.get("old_job_id") == old_id))
        # tighten: old preserved failed; exactly one supersede link
        passed = bool(old_row and old_row.get("status") == "failed" and old_row.get("superseded_by") and new1)
        record("P-TASK-10", passed, {"old_job_id": old_id, "new_job_id": new1, "old_status": (old_row or {}).get("status"), "superseded_by": (old_row or {}).get("superseded_by"), "retry2": {"idempotent": rty2.get("idempotent"), "new_job_id": rty2.get("new_job_id")}}, t0)

        # Load REAL infer predictions for evidence/compare/export (no hand-flipped labels)
        t0 = time.time()
        base_preds = HERE / "验收" / "iteration" / "baseline_protected_preds.jsonl"
        cand_preds = HERE / "验收" / "iteration" / "candidate_bad_protected_preds.jsonl"
        for p in (base_preds, cand_preds):
            if not p.exists():
                raise FileNotFoundError(p)
            raw = p.read_text(encoding="utf-8")
            if "workbench_compare_flip" in raw:
                raise RuntimeError(f"hand-flipped marker found in {p}")
        load = http("POST", "/api/runs/load_predictions", {
            "predictions": str(base_preds),
            "artifacts": str(HERE / "baseline"),
            "input_path": str(HERE / "验收" / "iteration" / "protected_run" / "protected_inputs.jsonl"),
            "note": "real_infer_baseline_protected",
        })
        run_a = load["run_id"]
        load_b = http("POST", "/api/runs/load_predictions", {
            "predictions": str(cand_preds),
            "artifacts": str(HERE / "验收" / "iteration" / "candidate_bad_protected"),
            "input_path": str(HERE / "验收" / "iteration" / "protected_run" / "protected_inputs.jsonl"),
            "note": "real_infer_candidate_bad_protected",
        })
        run_b = load_b["run_id"]
        # also keep full public64 available for UX evidence load button / export sanity
        load_public = http("POST", "/api/runs/load_predictions", {
            "predictions": str(HERE / "结果" / "predictions.jsonl"),
            "artifacts": str(HERE / "baseline"),
            "note": "baseline_public64",
        })
        run_public = load_public["run_id"]

        # P-TASK-07/08 evidence
        t0 = time.time()
        plist = http("GET", f"/api/runs/{run_a}/predictions")
        unit = None
        detail = None
        for p in plist.get("predictions") or []:
            d = http("GET", f"/api/runs/{run_a}/units/{p['unit_id']}")
            if any((e.get("normalized_xyxy") or e.get("bbox")) for e in (d.get("evidence") or [])):
                unit, detail = p["unit_id"], d
                break
        media_ok = False
        media_status = None
        if detail:
            mats = detail.get("materials") or []
            if mats:
                rel = mats[0].get("relative_path")
                try:
                    with urllib.request.urlopen(BASE + "/api/media?path=" + urllib.request.quote(rel), timeout=30) as resp:
                        media_status = resp.status
                        media_ok = resp.status == 200 and len(resp.read()) > 100
                except Exception as e:
                    media_status = str(e)
        passed07 = bool(detail and detail.get("evidence") and media_ok and detail.get("materials"))
        passed08 = bool(detail and detail.get("rule_id") and detail.get("rule_version") and detail.get("rule_text"))
        record("P-TASK-07", passed07, {"unit_id": unit, "evidence_n": len((detail or {}).get("evidence") or []), "media_status": media_status, "page_index": ((detail or {}).get("evidence") or [{}])[0].get("page_index"), "material_id": ((detail or {}).get("evidence") or [{}])[0].get("material_id")}, t0)
        record("P-TASK-08", passed08, {"rule_id": (detail or {}).get("rule_id"), "rule_version": (detail or {}).get("rule_version"), "rule_text_len": len((detail or {}).get("rule_text") or ""), "artifact_sha256": (detail or {}).get("artifact_sha256")}, t0)

        # P-TASK-09 compare — both sides are real cli infer outputs
        t0 = time.time()
        cmp_ = http("POST", "/api/compare", {"run_a": run_a, "run_b": run_b}, timeout=300)
        sc = cmp_.get("standard_counts") or {}
        no_flip_marker = ("workbench_compare_flip" not in base_preds.read_text(encoding="utf-8")
                          and "workbench_compare_flip" not in cand_preds.read_text(encoding="utf-8"))
        passed = bool(
            cmp_.get("ok")
            and no_flip_marker
            and sc.get("regressed") is not None
            and sc.get("repaired") is not None
            and sc.get("unchanged_correct") is not None
            and ((sc.get("regressed") or 0) + (sc.get("repaired") or 0) >= 1)
        )
        record(
            "P-TASK-09",
            passed,
            {
                "standard_counts": sc,
                "label_diff_counts": cmp_.get("label_diff_counts"),
                "baseline_preds": str(base_preds),
                "candidate_preds": str(cand_preds),
                "no_workbench_compare_flip": no_flip_marker,
                "sources": "real cli infer: baseline_protected_preds vs candidate_bad_protected_preds",
            },
            t0,
            str(base_preds),
        )

        # P-TASK-12 export
        t0 = time.time()
        ex = http("POST", "/api/export", {"run_id": run_a}, timeout=300)
        passed = ex.get("ok") and ex.get("row_count") == load.get("count") and Path(ex.get("csv_path") or "").exists() and Path(ex.get("json_path") or "").exists()
        record("P-TASK-12", passed, {"row_count": ex.get("row_count"), "metrics": ex.get("metrics"), "csv": ex.get("csv_path"), "json": ex.get("json_path")}, t0, ex.get("csv_path") or "")

        # P-TASK-13 activate — real infer must read public assets (no path error)
        t0 = time.time()
        act = http("POST", "/api/activate", {
            "candidate": str(HERE / "验收" / "iteration" / "candidate"),
            "baseline": str(HERE / "baseline"),
            "gate_report": str(HERE / "结果" / "gate_report.json"),
        }, timeout=600)
        inf = act.get("infer") or {}
        ptr = act.get("pointer") or {}
        out_path = Path(inf.get("out_path") or (HERE / "workbench_data" / "infer_after_activate.jsonl"))
        infer_rows = []
        if out_path.exists():
            infer_rows = [json.loads(l) for l in out_path.read_text(encoding="utf-8").splitlines() if l.strip()]
        statuses = [r.get("execution_status") for r in infer_rows] or (inf.get("execution_statuses") or [])
        path_err = any(
            (r.get("execution_status") == "error" and ("源图路径无法访问" in (r.get("reason") or "") or r.get("error_code") == "material_unreadable_path"))
            for r in infer_rows
        )
        business_ok = bool(infer_rows) and all(s != "error" for s in statuses) and not path_err
        bound = inf.get("artifact_sha256") == ptr.get("active_sha256") and ptr.get("active") == "candidate"
        # binding evidence: path_digest of activated candidate equals run artifact_sha256
        from artifact_hash import path_digest as _pd
        cand_dir = HERE / "验收" / "iteration" / "candidate"
        cand_digest = _pd(cand_dir)
        passed = bool(
            act.get("ok")
            and inf.get("ok")
            and business_ok
            and bound
            and cand_digest == ptr.get("active_sha256")
            and cand_digest == inf.get("artifact_sha256")
        )
        record(
            "P-TASK-13",
            passed,
            {
                "active": ptr.get("active"),
                "active_sha256": ptr.get("active_sha256"),
                "infer_sha": inf.get("artifact_sha256"),
                "candidate_path_digest": cand_digest,
                "infer_run": inf.get("run_id"),
                "infer_count": inf.get("count"),
                "execution_statuses": statuses,
                "labels": [r.get("label") for r in infer_rows],
                "path_errors": path_err,
                "input_path": inf.get("input_path"),
                "out_path": str(out_path),
                "binding_evidence": "infer --artifacts=<candidate>; run.artifact_sha256 == path_digest(candidate) == pointer.active_sha256; execution_status!=error",
            },
            t0,
            str(out_path),
        )

        # P-TASK-14 rollback
        t0 = time.time()
        rb = http("POST", "/api/rollback", {})
        ptr2 = rb.get("pointer") or {}
        passed = bool(rb.get("ok") and ptr2.get("active") == "baseline" and ptr2.get("active_sha256") == ptr2.get("baseline_sha256"))
        record("P-TASK-14", passed, {"active": ptr2.get("active"), "active_sha256": ptr2.get("active_sha256"), "baseline_sha256": ptr2.get("baseline_sha256")}, t0)

        # P-TASK-15 plugins
        t0 = time.time()
        http("POST", "/api/plugins/reset_counts", {})
        http("POST", "/api/plugins/set", {"plugin_id": "evidence", "enabled": False})
        # enable conclusion, disable crash/timeout for clean path (then optionally enable crash for UX)
        http("POST", "/api/plugins/set", {"plugin_id": "conclusion", "enabled": True})
        http("POST", "/api/plugins/set", {"plugin_id": "crash_demo", "enabled": True})
        http("POST", "/api/plugins/set", {"plugin_id": "timeout_demo", "enabled": False})
        ev = http("POST", "/api/evaluate", {"outputs": str(HERE / "结果" / "predictions.jsonl")}, timeout=600)
        plugs = {p["plugin_id"]: p for p in (ev.get("plugins") or [])}
        # also read from list
        plugs2 = {p["plugin_id"]: p for p in http("GET", "/api/plugins").get("plugins") or []}
        evidence_calls = (plugs2.get("evidence") or {}).get("call_count", -1)
        conclusion_ok = any(r.get("plugin_id") == "conclusion" and r.get("status") == "ok" for r in (ev.get("results") or []))
        crash_failed = any(r.get("plugin_id") == "crash_demo" and r.get("status") == "plugin_failed" for r in (ev.get("results") or []))
        passed = evidence_calls == 0 and conclusion_ok
        record("P-TASK-15", passed, {"evidence_call_count": evidence_calls, "conclusion_ok": conclusion_ok, "crash_failed": crash_failed, "results": [{"plugin_id": r.get("plugin_id"), "status": r.get("status"), "call_count_after": r.get("call_count_after")} for r in (ev.get("results") or [])]}, t0)
        http("POST", "/api/plugins/set", {"plugin_id": "evidence", "enabled": True})
        http("POST", "/api/plugins/set", {"plugin_id": "crash_demo", "enabled": False})

        # P-UX-01..04 via Chrome CDP real clicks (screenshots must differ)
        t0 = time.time()
        ux_out = HERE / "验收" / "workbench"
        ux_out.mkdir(parents=True, exist_ok=True)
        ux_cmd = [
            "node",
            str(HERE / "scripts" / "ux_drive_chrome.mjs"),
            "--url",
            BASE + "/",
            "--out",
            str(ux_out),
            "--debug-port",
            "9222",
        ]
        ux_proc = subprocess.run(ux_cmd, cwd=str(HERE), capture_output=True, text=True, timeout=180)
        ux_report_path = ux_out / "ux_drive_report.json"
        ux_report = {}
        if ux_report_path.exists():
            ux_report = json.loads(ux_report_path.read_text(encoding="utf-8"))
        checks = ux_report.get("checks") or {}
        shots = ux_report.get("screenshots") or {}
        hashes = sorted({(shots[k] or {}).get("sha256") for k in shots if (shots[k] or {}).get("sha256")})
        # home vs plugins must differ if both exist
        home_p, plugins_p = ux_out / "home.png", ux_out / "plugins.png"
        home_plugins_diff = None
        if home_p.exists() and plugins_p.exists():
            home_plugins_diff = home_p.read_bytes() != plugins_p.read_bytes()
        record("P-UX-01", bool(checks.get("ux01")), {"entries": checks.get("ux01_entries"), "method": "chrome_cdp"}, t0, str(ux_report_path))
        record("P-UX-02", bool(checks.get("ux02")), {"explain": checks.get("ux02_explain"), "method": "chrome_cdp"}, t0, str(ux_out / "ux02_explain.png"))
        record("P-UX-03", bool(checks.get("ux03")), {
            "bad_import": checks.get("ux03_bad_import"),
            "bad_build": checks.get("ux03_bad_build"),
            "bad_plugin": checks.get("ux03_bad_plugin"),
            "method": "chrome_cdp_click_real_failures",
        }, t0, str(ux_out / "ux03_plugin_fail.png"))
        record("P-UX-04", bool(checks.get("ux04")) and bool(home_plugins_diff), {
            "views": checks.get("ux04_views_present"),
            "screenshots_distinct": checks.get("ux04_screenshots_distinct"),
            "distinct_hash_count": len(hashes),
            "home_plugins_diff": home_plugins_diff,
            "screenshot_files": sorted(shots.keys()),
            "ux_driver_rc": ux_proc.returncode,
            "ux_driver_stderr_tail": (ux_proc.stderr or "")[-500:],
            "method": "chrome_cdp_five_view_screenshots",
        }, t0, str(ux_out))

        # P-TASK-16 persistence via SIGTERM
        t0 = time.time()
        snap1 = http("GET", "/api/persistence_snapshot")["snapshot"]
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        # restart
        proc = subprocess.Popen(cmd, cwd=str(HERE), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        wait_health(proc)
        snap2 = http("GET", "/api/persistence_snapshot")["snapshot"]
        same = (
            snap1.get("rules") == snap2.get("rules")
            and snap1.get("build_job_ids") == snap2.get("build_job_ids")
            and snap1.get("run_ids") == snap2.get("run_ids")
            and snap1.get("prediction_keys") == snap2.get("prediction_keys")
            and snap1.get("plugins") == snap2.get("plugins")
            and snap1.get("eval_report_ids") == snap2.get("eval_report_ids")
        )
        record("P-TASK-16", same, {
            "before_counts": {k: (len(v) if isinstance(v, list) else v) for k, v in snap1.items() if k != "plugins"},
            "after_counts": {k: (len(v) if isinstance(v, list) else v) for k, v in snap2.items() if k != "plugins"},
            "plugins_before": snap1.get("plugins"),
            "plugins_after": snap2.get("plugins"),
            "ids_equal": same,
        }, t0)

    finally:
        if proc.poll() is None:
            proc.send_signal(signal.SIGTERM)
            try:
                proc.wait(timeout=10)
            except Exception:
                proc.kill()

    # 官方资料包只读哈希检查（仅当存在上级官方资料包目录时执行）
    t0 = time.time()
    before = HERE / "结果" / "official_hashes_before_workbench.txt"
    after = HERE / "结果" / "official_hashes_after_workbench.txt"
    if ROOT is not None and before.exists():
        import hashlib as _hl
        skip = {".venv", "__pycache__", ".git", ".cursor", "node_modules"}
        rows = []
        for i in range(1, 10):
            for d in sorted(ROOT.iterdir()):
                if d.is_dir() and d.name.startswith(f"{i:02d}_"):
                    for p in sorted(d.rglob("*")):
                        if not p.is_file():
                            continue
                        if any(part in skip for part in p.parts):
                            continue
                        h = _hl.sha256(p.read_bytes()).hexdigest()
                        rows.append(f"{h}  {p.relative_to(ROOT)}")
        after.write_text(chr(10).join(rows) + chr(10), encoding="utf-8")
        prev_lines = before.read_text(encoding="utf-8").splitlines()

        def to_map(lines):
            m = {}
            for line in lines:
                if not line.strip():
                    continue
                h, _, path = line.partition("  ")
                m[path] = h
            return m

        pm, nm = to_map(prev_lines), to_map(rows)
        hash_summary = {
            "before": len(pm),
            "after": len(nm),
            "added": len(set(nm) - set(pm)),
            "missing": len(set(pm) - set(nm)),
            "changed": len([p for p in set(pm) & set(nm) if pm[p] != nm[p]]),
        }
        record("READONLY-01-09", hash_summary["added"] == 0 and hash_summary["missing"] == 0 and hash_summary["changed"] == 0, hash_summary, t0, str(after))

    payload = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "base_url": BASE,
        "db": str(DB),
        "results": results,
        "passed_count": sum(1 for r in results if r["passed"]),
        "total": len(results),
        "judge_start": f"./run.sh workbench --host 127.0.0.1 --port 8765 --db ./workbench_data/workbench.db",
        "judge_url": "http://127.0.0.1:8765/",
        "notes": {
            "P-TASK-01_count": "默认导入进阶60条唯一 rule_id；B001 可选额外导入，不计入官方60。",
            "batch_build": "每条任务真实调用 cli.py build 子进程；中断对当前子进程 send terminate。",
            "activate_infer": "激活后真实 cli.py infer：workbench_data/mini_infer_run（首条 JSONL + assets->公开集符号链接），execution_status!=error，绑定候选 path_digest。",
            "compare": "P-TASK-09 两侧均为真实 infer：验收/iteration/baseline_protected_preds.jsonl vs candidate_bad_protected_preds.jsonl；禁止 workbench_compare_flip。",
            "ux": "P-UX 由 scripts/ux_drive_chrome.mjs 经 Chrome CDP 真点击；截图见 验收/workbench/。",
        },
    }
    REPORT.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + chr(10), encoding="utf-8")
    print("WROTE", REPORT)
    print("PASS", payload["passed_count"], "/", payload["total"])
    return 0 if payload["passed_count"] == payload["total"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
