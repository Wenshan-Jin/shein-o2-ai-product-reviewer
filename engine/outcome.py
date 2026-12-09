"""裁决结果小工具。"""
from __future__ import annotations


def ok(reason, evidence=None, reason_code="rule_satisfied"):
    return {
        "execution_status": "completed",
        "label": "pass",
        "applicability": "applicable",
        "reason_code": reason_code,
        "reason": reason,
        "evidence": evidence or [],
    }


def bad(reason, evidence=None, reason_code="rule_violated"):
    return {
        "execution_status": "completed",
        "label": "reject",
        "applicability": "applicable",
        "reason_code": reason_code,
        "reason": reason,
        "evidence": evidence or [],
    }


def amb(reason, evidence=None, reason_code="evidence_insufficient"):
    return {
        "execution_status": "completed",
        "label": "ambiguous",
        "applicability": "applicable",
        "reason_code": reason_code,
        "reason": reason,
        "evidence": evidence or [],
    }


def na(reason, evidence=None):
    return {
        "execution_status": "completed",
        "label": "pass",
        "applicability": "not_applicable",
        "reason_code": "rule_not_applicable",
        "reason": reason,
        "evidence": evidence or [],
    }


def unk_app(reason, evidence=None):
    return {
        "execution_status": "completed",
        "label": "ambiguous",
        "applicability": "unknown",
        "reason_code": "applicability_unknown",
        "reason": reason,
        "evidence": evidence or [],
    }


def err(reason, error_code="material_unreadable_path"):
    return {
        "execution_status": "error",
        "label": None,
        "applicability": None,
        "reason_code": "execution_error",
        "reason": reason,
        "error_code": error_code,
        "evidence": [],
    }


def decide_bool(flag, reason, evidence=None):
    if flag is True:
        return ok(reason, evidence)
    if flag is False:
        return bad(reason, evidence)
    return amb(reason, evidence)

