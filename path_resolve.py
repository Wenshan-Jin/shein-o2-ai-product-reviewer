"""Shared path resolution for standalone or official data-package execution."""
from __future__ import annotations

import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent


def find_data_root(explicit: str | Path | None = None) -> Path | None:
    """Locate the O2 data package root if present (explicit arg, O2_DATA_ROOT, or ancestor dirs)."""
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit).expanduser().resolve())
    env_root = os.environ.get("O2_DATA_ROOT")
    if env_root:
        candidates.append(Path(env_root).expanduser().resolve())
    candidates.extend([HERE, HERE.parent, HERE.parent.parent, HERE.parent.parent.parent])
    for c in candidates:
        if (c / "01_规则包").is_dir() or (c / "03_公开开发集").is_dir() or (c / "02_协议与评分" / "校验工具").is_dir():
            return c
    return None


def resolve_validator_dir(explicit: str | Path | None = None, data_root: str | Path | None = None) -> Path:
    """Resolve official validator directory: explicit arg / O2_VALIDATOR_DIR -> data_root -> bundled official/."""
    if explicit:
        p = Path(explicit).expanduser().resolve()
        if p.is_dir():
            return p
    env_val = os.environ.get("O2_VALIDATOR_DIR")
    if env_val:
        p = Path(env_val).expanduser().resolve()
        if p.is_dir():
            return p
    root = find_data_root(data_root)
    if root and (root / "02_协议与评分" / "校验工具").is_dir():
        return root / "02_协议与评分" / "校验工具"
    return HERE / "official"


def ensure_validator_on_path(explicit: str | Path | None = None, data_root: str | Path | None = None) -> Path:
    vdir = resolve_validator_dir(explicit, data_root)
    s = str(vdir)
    if s not in sys.path:
        sys.path.insert(0, s)
    return vdir


def resolve_rule_dir(explicit: str | Path | None = None, data_root: str | Path | None = None) -> Path | None:
    if explicit:
        return Path(explicit).expanduser().resolve()
    env_dir = os.environ.get("O2_RULE_DIR")
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    root = find_data_root(data_root)
    if root and (root / "01_规则包").is_dir():
        return root / "01_规则包"
    return None
