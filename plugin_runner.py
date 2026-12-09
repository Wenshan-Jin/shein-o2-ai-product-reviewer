"""强隔离插件运行器：独立子进程 + 临时沙箱文件副本 + 原文件 SHA-256 前后校验。
比 04 的 plugin_runner 多了文件沙箱与文件哈希；仍不做容器网络隔离声明。"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import traceback
from pathlib import Path


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _copy_into_sandbox(src: Path, sandbox: Path, name: str) -> Path:
    dst = sandbox / name
    shutil.copy2(src, dst)
    return dst


def run_plugin_files(
    entry: str,
    inputs_path: Path,
    outputs_path: Path,
    references_path: Path,
    context: dict,
    timeout: float | None = None,
    workdir: Path | None = None,
) -> dict:
    """对原始输入文件做前后 SHA-256；插件只读沙箱副本。"""
    inputs_path = Path(inputs_path).resolve()
    outputs_path = Path(outputs_path).resolve()
    references_path = Path(references_path).resolve()
    paths = {
        "inputs": inputs_path,
        "outputs": outputs_path,
        "references": references_path,
    }
    before = {k: file_sha256(p) for k, p in paths.items()}

    sandbox = Path(tempfile.mkdtemp(prefix="o2_plugin_sandbox_"))
    try:
        sand = {
            "inputs": _copy_into_sandbox(inputs_path, sandbox, "inputs.jsonl"),
            "outputs": _copy_into_sandbox(outputs_path, sandbox, "outputs.jsonl"),
            "references": _copy_into_sandbox(references_path, sandbox, "references.jsonl"),
        }
        payload = {
            "entry": entry,
            "inputs_path": str(sand["inputs"]),
            "outputs_path": str(sand["outputs"]),
            "references_path": str(sand["references"]),
            "context": context,
            "sandbox": str(sandbox),
        }
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        # 保证能 import 本包 plugins / official
        here = str(Path(__file__).resolve().parent)
        env["PYTHONPATH"] = here + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")

        cmd = [sys.executable, "-B", str(Path(__file__).resolve()), "--worker-files"]
        try:
            r = subprocess.run(
                cmd,
                input=json.dumps(payload, ensure_ascii=False),
                text=True,
                encoding="utf-8",
                capture_output=True,
                timeout=timeout,
                cwd=str(workdir or here),
                env=env,
            )
        except subprocess.TimeoutExpired:
            after = {k: file_sha256(p) for k, p in paths.items()}
            return {
                "plugin_id": entry,
                "plugin_version": None,
                "input_schema_version": "1.3.1",
                "metrics": {},
                "diagnostics": [],
                "errors": [{"code": "plugin_timeout", "detail": f"timeout={timeout}"}],
                "isolation": {
                    "sandbox": str(sandbox),
                    "file_sha256_before": before,
                    "file_sha256_after": after,
                    "original_files_unchanged": before == after,
                },
            }

        after = {k: file_sha256(p) for k, p in paths.items()}
        isolation = {
            "sandbox": str(sandbox),
            "file_sha256_before": before,
            "file_sha256_after": after,
            "original_files_unchanged": before == after,
            "returncode": r.returncode,
            "stderr_tail": (r.stderr or "")[-2000:],
        }

        if r.returncode != 0:
            return {
                "plugin_id": entry,
                "plugin_version": None,
                "input_schema_version": "1.3.1",
                "metrics": {},
                "diagnostics": [],
                "errors": [{"code": "plugin_failed", "detail": (r.stderr or r.stdout or "")[-2000:]}],
                "isolation": isolation,
            }
        try:
            obj = json.loads(r.stdout)
        except json.JSONDecodeError as e:
            return {
                "plugin_id": entry,
                "plugin_version": None,
                "input_schema_version": "1.3.1",
                "metrics": {},
                "diagnostics": [],
                "errors": [{"code": "plugin_invalid_output", "detail": str(e), "stdout_tail": (r.stdout or "")[-1000:]}],
                "isolation": isolation,
            }
        if not isinstance(obj, dict) or not isinstance(obj.get("metrics"), dict):
            return {
                "plugin_id": entry,
                "plugin_version": None,
                "input_schema_version": "1.3.1",
                "metrics": {},
                "diagnostics": [],
                "errors": [{"code": "plugin_invalid_output", "detail": "report missing metrics dict"}],
                "isolation": isolation,
            }
        obj.setdefault("isolation", isolation)
        # 合并 isolation（插件不应伪造文件哈希）
        obj["isolation"] = isolation
        return obj
    finally:
        shutil.rmtree(sandbox, ignore_errors=True)


def worker_files():
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    payload = json.load(sys.stdin)
    # 只读沙箱路径
    def rows(p):
        return [json.loads(x) for x in Path(p).read_text(encoding="utf-8").splitlines() if x.strip()]

    inputs = rows(payload["inputs_path"])
    outputs = rows(payload["outputs_path"])
    references = rows(payload["references_path"])
    context = payload.get("context") or {}
    # 对象变更检测（与 04 一致）
    before = json.dumps([inputs, outputs, references], sort_keys=True, ensure_ascii=False)

    entry = payload["entry"]
    module, name = entry.rsplit(":", 1)
    import importlib
    fn = getattr(importlib.import_module(module), name)
    result = fn(inputs, outputs, references, context)
    after = json.dumps([inputs, outputs, references], sort_keys=True, ensure_ascii=False)
    if after != before:
        raise ValueError("Plugin mutated read-only input objects")
    if not isinstance(result, dict):
        raise ValueError("Plugin must return dict")
    print(json.dumps(result, ensure_ascii=False, allow_nan=False))


if __name__ == "__main__":
    if "--worker-files" in sys.argv:
        try:
            worker_files()
        except Exception:
            traceback.print_exc()
            sys.exit(1)
    else:
        print("Use run_plugin_files() from evaluate CLI", file=sys.stderr)
        sys.exit(2)
