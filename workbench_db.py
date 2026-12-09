"""Workbench SQLite persistence for O2 P-TASK-01..16."""
from __future__ import annotations

import json
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any, Optional

SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS rules (
  rule_id TEXT NOT NULL,
  version TEXT NOT NULL,
  title TEXT,
  family TEXT,
  raw_text TEXT NOT NULL,
  source_sha256 TEXT NOT NULL,
  imported_at TEXT NOT NULL,
  PRIMARY KEY (rule_id, version)
);
CREATE TABLE IF NOT EXISTS import_logs (
  log_id TEXT PRIMARY KEY,
  source_path TEXT,
  created_at TEXT NOT NULL,
  valid_count INTEGER NOT NULL,
  bad_count INTEGER NOT NULL,
  unique_count INTEGER NOT NULL,
  errors_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS build_jobs (
  job_id TEXT PRIMARY KEY,
  rule_id TEXT,
  version TEXT,
  status TEXT NOT NULL,
  error_code TEXT,
  error_message TEXT,
  artifact_dir TEXT,
  artifact_sha256 TEXT,
  parent_sha256 TEXT,
  is_active INTEGER NOT NULL DEFAULT 0,
  batch_id TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  superseded_by TEXT
);
CREATE TABLE IF NOT EXISTS artifacts (
  artifact_id TEXT PRIMARY KEY,
  job_id TEXT,
  artifact_dir TEXT NOT NULL,
  artifact_sha256 TEXT NOT NULL,
  parent_sha256 TEXT,
  is_active INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_runs (
  run_id TEXT PRIMARY KEY,
  artifact_id TEXT,
  artifact_sha256 TEXT NOT NULL,
  artifact_dir TEXT,
  input_path TEXT NOT NULL,
  created_at TEXT NOT NULL,
  note TEXT
);
CREATE TABLE IF NOT EXISTS predictions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id TEXT NOT NULL,
  unit_id TEXT NOT NULL,
  rule_id TEXT,
  rule_version TEXT,
  label TEXT,
  applicability TEXT,
  reason_code TEXT,
  evidence_json TEXT,
  raw_json TEXT NOT NULL,
  UNIQUE(run_id, unit_id)
);
CREATE TABLE IF NOT EXISTS plugin_configs (
  plugin_id TEXT PRIMARY KEY,
  enabled INTEGER NOT NULL DEFAULT 1,
  call_count INTEGER NOT NULL DEFAULT 0,
  version TEXT,
  entry TEXT,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS eval_reports (
  report_id TEXT PRIMARY KEY,
  plugin_id TEXT NOT NULL,
  created_at TEXT NOT NULL,
  status TEXT NOT NULL,
  report_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
"""

DEFAULT_PLUGINS = [
    ("conclusion", 1, "1.0.0", "plugins.conclusion:evaluate"),
    ("evidence", 1, "1.0.0", "plugins.evidence:evaluate"),
    ("crash_demo", 0, "1.0.0", "plugins.crash_plugin:evaluate"),
    ("timeout_demo", 0, "1.0.0", "plugins.timeout_plugin:evaluate"),
]


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def new_id(prefix: str = "") -> str:
    return f"{prefix}{uuid.uuid4().hex[:16]}"


class WorkbenchDB:
    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self._ensure_plugins()
        self.conn.commit()

    def _ensure_plugins(self) -> None:
        for pid, enabled, ver, entry in DEFAULT_PLUGINS:
            self.conn.execute(
                "INSERT OR IGNORE INTO plugin_configs(plugin_id, enabled, call_count, version, entry, updated_at) VALUES (?,?,0,?,?,?)",
                (pid, enabled, ver, entry, _now()),
            )

    def close(self) -> None:
        self.conn.close()

    # ---- rules ----
    def upsert_rule(self, rule: dict) -> bool:
        """Insert rule; return True if newly inserted, False if duplicate key."""
        rid = rule["rule_id"]
        ver = rule["version"]
        cur = self.conn.execute("SELECT 1 FROM rules WHERE rule_id=? AND version=?", (rid, ver))
        if cur.fetchone():
            return False
        self.conn.execute(
            "INSERT INTO rules(rule_id, version, title, family, raw_text, source_sha256, imported_at) VALUES (?,?,?,?,?,?,?)",
            (
                rid,
                ver,
                rule.get("title") or rule.get("rule_name") or "",
                rule.get("family") or ("B001" if rid == "B001" else "advanced"),
                rule.get("rule_text") or rule.get("raw_text") or "",
                rule["source_sha256"],
                _now(),
            ),
        )
        return True

    def add_import_log(self, source_path: str, valid_count: int, bad_count: int, unique_count: int, errors: list) -> str:
        log_id = new_id("imp_")
        self.conn.execute(
            "INSERT INTO import_logs(log_id, source_path, created_at, valid_count, bad_count, unique_count, errors_json) VALUES (?,?,?,?,?,?,?)",
            (log_id, source_path, _now(), valid_count, bad_count, unique_count, json.dumps(errors, ensure_ascii=False)),
        )
        self.conn.commit()
        return log_id

    def list_rules(self) -> list[dict]:
        rows = self.conn.execute("SELECT * FROM rules ORDER BY rule_id, version").fetchall()
        return [dict(r) for r in rows]

    def unique_rule_id_count(self) -> int:
        row = self.conn.execute("SELECT COUNT(DISTINCT rule_id) AS c FROM rules").fetchone()
        return int(row["c"])

    def get_rule(self, rule_id: str, version: str) -> Optional[dict]:
        row = self.conn.execute("SELECT * FROM rules WHERE rule_id=? AND version=?", (rule_id, version)).fetchone()
        return dict(row) if row else None

    def latest_import_log(self) -> Optional[dict]:
        row = self.conn.execute("SELECT * FROM import_logs ORDER BY created_at DESC LIMIT 1").fetchone()
        if not row:
            return None
        d = dict(row)
        d["errors"] = json.loads(d.pop("errors_json"))
        return d

    # ---- build jobs ----
    def create_job(
        self,
        rule_id: str | None,
        version: str | None,
        status: str = "pending",
        batch_id: str | None = None,
        parent_sha256: str | None = None,
    ) -> str:
        job_id = new_id("job_")
        now = _now()
        self.conn.execute(
            """INSERT INTO build_jobs(job_id, rule_id, version, status, parent_sha256, batch_id, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?)""",
            (job_id, rule_id, version, status, parent_sha256, batch_id, now, now),
        )
        self.conn.commit()
        return job_id

    def update_job(self, job_id: str, **fields: Any) -> None:
        if not fields:
            return
        fields = dict(fields)
        fields["updated_at"] = _now()
        cols = ", ".join(f"{k}=?" for k in fields)
        self.conn.execute(f"UPDATE build_jobs SET {cols} WHERE job_id=?", (*fields.values(), job_id))
        self.conn.commit()

    def get_job(self, job_id: str) -> Optional[dict]:
        row = self.conn.execute("SELECT * FROM build_jobs WHERE job_id=?", (job_id,)).fetchone()
        return dict(row) if row else None

    def list_jobs(self, status: str | None = None, batch_id: str | None = None, failed_only: bool = False) -> list[dict]:
        q = "SELECT * FROM build_jobs WHERE 1=1"
        args: list[Any] = []
        if status:
            q += " AND status=?"
            args.append(status)
        if batch_id:
            q += " AND batch_id=?"
            args.append(batch_id)
        if failed_only:
            q += " AND status='failed'"
        q += " ORDER BY created_at, job_id"
        return [dict(r) for r in self.conn.execute(q, args).fetchall()]

    def job_status_counts(self, batch_id: str | None = None) -> dict:
        q = "SELECT status, COUNT(*) AS c FROM build_jobs"
        args: list[Any] = []
        if batch_id:
            q += " WHERE batch_id=?"
            args.append(batch_id)
        q += " GROUP BY status"
        out = {"built": 0, "failed": 0, "pending": 0, "interrupted": 0, "running": 0}
        for r in self.conn.execute(q, args):
            out[r["status"]] = r["c"]
        out["total"] = sum(out.values())
        return out

    def add_artifact(self, job_id: str, artifact_dir: str, artifact_sha256: str, parent_sha256: str | None = None, is_active: int = 0) -> str:
        aid = new_id("art_")
        self.conn.execute(
            "INSERT INTO artifacts(artifact_id, job_id, artifact_dir, artifact_sha256, parent_sha256, is_active, created_at) VALUES (?,?,?,?,?,?,?)",
            (aid, job_id, artifact_dir, artifact_sha256, parent_sha256, is_active, _now()),
        )
        self.conn.commit()
        return aid

    def set_active_artifact(self, artifact_sha256: str, artifact_dir: str) -> None:
        self.conn.execute("UPDATE artifacts SET is_active=0")
        self.conn.execute("UPDATE build_jobs SET is_active=0")
        self.conn.execute(
            "UPDATE artifacts SET is_active=1 WHERE artifact_sha256=? AND artifact_dir=?",
            (artifact_sha256, artifact_dir),
        )
        self.conn.execute(
            "UPDATE build_jobs SET is_active=1 WHERE artifact_sha256=?",
            (artifact_sha256,),
        )
        self.conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES ('active_artifact', ?)",
            (json.dumps({"artifact_sha256": artifact_sha256, "artifact_dir": artifact_dir}, ensure_ascii=False),),
        )
        self.conn.commit()

    def get_active_artifact(self) -> Optional[dict]:
        row = self.conn.execute("SELECT value FROM meta WHERE key='active_artifact'").fetchone()
        return json.loads(row["value"]) if row else None

    # ---- audit ----
    def create_run(self, artifact_sha256: str, input_path: str, artifact_dir: str | None = None, artifact_id: str | None = None, note: str | None = None) -> str:
        run_id = new_id("run_")
        self.conn.execute(
            "INSERT INTO audit_runs(run_id, artifact_id, artifact_sha256, artifact_dir, input_path, created_at, note) VALUES (?,?,?,?,?,?,?)",
            (run_id, artifact_id, artifact_sha256, artifact_dir, input_path, _now(), note),
        )
        self.conn.commit()
        return run_id

    def add_prediction(self, run_id: str, pred: dict) -> None:
        unit_id = pred.get("audit_unit_id") or pred.get("unit_id")
        self.conn.execute(
            """INSERT OR REPLACE INTO predictions(run_id, unit_id, rule_id, rule_version, label, applicability, reason_code, evidence_json, raw_json)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (
                run_id,
                unit_id,
                pred.get("rule_id"),
                pred.get("rule_version"),
                pred.get("label"),
                pred.get("applicability"),
                pred.get("reason_code"),
                json.dumps(pred.get("evidence") or [], ensure_ascii=False),
                json.dumps(pred, ensure_ascii=False),
            ),
        )

    def commit(self) -> None:
        self.conn.commit()

    def list_runs(self) -> list[dict]:
        rows = self.conn.execute(
            """
            SELECT r.*, (
                SELECT COUNT(*) FROM predictions p WHERE p.run_id = r.run_id
            ) AS prediction_count
            FROM audit_runs r
            ORDER BY r.created_at DESC
            """
        ).fetchall()
        return [dict(r) for r in rows]

    def get_run(self, run_id: str) -> Optional[dict]:
        row = self.conn.execute("SELECT * FROM audit_runs WHERE run_id=?", (run_id,)).fetchone()
        return dict(row) if row else None

    def list_predictions(self, run_id: str, rule_id: str | None = None, label: str | None = None) -> list[dict]:
        q = "SELECT * FROM predictions WHERE run_id=?"
        args: list[Any] = [run_id]
        if rule_id:
            q += " AND rule_id=?"
            args.append(rule_id)
        if label:
            q += " AND label=?"
            args.append(label)
        q += " ORDER BY unit_id"
        out = []
        for r in self.conn.execute(q, args):
            d = dict(r)
            d["evidence"] = json.loads(d.pop("evidence_json") or "[]")
            d["raw"] = json.loads(d.pop("raw_json") or "{}")
            out.append(d)
        return out

    def get_prediction(self, run_id: str, unit_id: str) -> Optional[dict]:
        row = self.conn.execute("SELECT * FROM predictions WHERE run_id=? AND unit_id=?", (run_id, unit_id)).fetchone()
        if not row:
            return None
        d = dict(row)
        d["evidence"] = json.loads(d.pop("evidence_json") or "[]")
        d["raw"] = json.loads(d.pop("raw_json") or "{}")
        return d

    # ---- plugins ----
    def list_plugins(self) -> list[dict]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM plugin_configs ORDER BY plugin_id").fetchall()]

    def set_plugin_enabled(self, plugin_id: str, enabled: bool) -> None:
        self.conn.execute(
            "UPDATE plugin_configs SET enabled=?, updated_at=? WHERE plugin_id=?",
            (1 if enabled else 0, _now(), plugin_id),
        )
        self.conn.commit()

    def bump_plugin_calls(self, plugin_id: str, n: int = 1) -> None:
        self.conn.execute(
            "UPDATE plugin_configs SET call_count=call_count+?, updated_at=? WHERE plugin_id=?",
            (n, _now(), plugin_id),
        )
        self.conn.commit()

    def reset_plugin_calls(self, plugin_id: str | None = None) -> None:
        if plugin_id:
            self.conn.execute("UPDATE plugin_configs SET call_count=0, updated_at=? WHERE plugin_id=?", (_now(), plugin_id))
        else:
            self.conn.execute("UPDATE plugin_configs SET call_count=0, updated_at=?", (_now(),))
        self.conn.commit()

    def add_eval_report(self, plugin_id: str, status: str, report: dict) -> str:
        rid = new_id("evr_")
        self.conn.execute(
            "INSERT INTO eval_reports(report_id, plugin_id, created_at, status, report_json) VALUES (?,?,?,?,?)",
            (rid, plugin_id, _now(), status, json.dumps(report, ensure_ascii=False)),
        )
        self.conn.commit()
        return rid

    def list_eval_reports(self, limit: int = 50) -> list[dict]:
        rows = self.conn.execute("SELECT * FROM eval_reports ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["report"] = json.loads(d.pop("report_json"))
            out.append(d)
        return out

    def persistence_snapshot(self) -> dict:
        return {
            "rules": [r["rule_id"] + "@" + r["version"] for r in self.list_rules()],
            "rule_count": len(self.list_rules()),
            "unique_rule_ids": self.unique_rule_id_count(),
            "build_job_ids": [j["job_id"] for j in self.list_jobs()],
            "artifact_ids": [dict(r)["artifact_id"] for r in self.conn.execute("SELECT artifact_id FROM artifacts ORDER BY artifact_id")],
            "run_ids": [r["run_id"] for r in self.list_runs()],
            "prediction_keys": [
                f"{r['run_id']}:{r['unit_id']}"
                for r in self.conn.execute("SELECT run_id, unit_id FROM predictions ORDER BY run_id, unit_id")
            ],
            "plugins": {p["plugin_id"]: {"enabled": p["enabled"], "call_count": p["call_count"]} for p in self.list_plugins()},
            "eval_report_ids": [r["report_id"] for r in self.list_eval_reports(500)],
        }
