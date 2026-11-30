"""Shared API schema helpers used by both Studio and Runtime.

Structured response envelope:

    success: {"ok": true,  "data": {...}, "correlation_id": "..."}
    failure: {"ok": false, "error": {"code": "...", "message": "..."},
              "correlation_id": "..."}
"""

import uuid


def new_correlation_id():
    return uuid.uuid4().hex[:12]


def ok(data=None, correlation_id=None):
    body = {"ok": True, "data": data if data is not None else {}}
    if correlation_id:
        body["correlation_id"] = correlation_id
    return body


def err(code, message, correlation_id=None):
    body = {
        "ok": False,
        "error": {"code": code, "message": message},
    }
    if correlation_id:
        body["correlation_id"] = correlation_id
    return body


def require_fields(payload, fields):
    """Return list of missing/empty field names (empty list = valid)."""
    if not isinstance(payload, dict):
        return list(fields)
    missing = []
    for f in fields:
        v = payload.get(f)
        if v is None or (isinstance(v, str) and not v.strip()):
            missing.append(f)
    return missing


def clamp_int(value, lo, hi, default=None):
    try:
        return max(lo, min(hi, int(value)))
    except (TypeError, ValueError):
        return default
