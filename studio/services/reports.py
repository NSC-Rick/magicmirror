"""Production Reports — Studio-side builder glue.

Resolves asset references against the Media Library, deployed status
against the target runtime's asset index (metadata only — report
generation never transfers media), and wraps the pure
shared.production_report builder.
"""

from datetime import datetime, timezone

from shared.production_report import (
    LAYOUTS, PAPERS, REPORT_TYPES, build_report)

from ..extensions import db
from ..models import Character, MediaAsset
from ..services.adapter import selected_device, get_adapter
from ..services.device_client import DeviceError


def _asset_dict(a):
    d = a.to_dict()
    d["asset_id"] = a.id
    return d


def _resolvers():
    def asset(aid):
        a = db.session.get(MediaAsset, aid)
        return _asset_dict(a) if a else None

    def asset_by_name(name):
        if not name:
            return None
        m = MediaAsset.query.filter_by(name=name).first() \
            or db.session.get(MediaAsset, name)
        return _asset_dict(m) if m else None

    def assets_by_category(cat, character_id=None):
        q = MediaAsset.query.filter_by(category=cat, enabled=True)
        if character_id:
            q = q.filter_by(character_id=character_id)
        return [_asset_dict(a) for a in
                q.order_by(MediaAsset.uploaded_at.desc()).all()]

    def duration(cue):
        p = cue.get("params") or {}
        if p.get("asset_id"):
            a = db.session.get(MediaAsset, p["asset_id"])
            if a and a.duration_sec:
                return float(a.duration_sec)
        return None

    return {"asset": asset, "asset_by_name": asset_by_name,
            "assets_by_category": assets_by_category,
            "duration": duration}


def _deployed_ids(device=None):
    """asset_ids present on the runtime's index, or None when the
    runtime is unreachable (deployed status unknown, not absent)."""
    device = device or selected_device()
    if not device:
        return None
    try:
        return {e.get("asset_id") for e in
                get_adapter(device).assets()
                .get("data", {}).get("assets", [])}
    except (DeviceError, AttributeError):
        return None


def definition_for(exp, which="auto"):
    """Resolve which definition to report on.
    Returns (defn, which_resolved) — 'draft' | 'published'."""
    pub = exp.published_dict or {}
    if which == "published" or (which == "auto" and pub.get("scenes")):
        return (pub if pub.get("scenes") else exp.definition_dict,
                "published" if pub.get("scenes") else "draft")
    return exp.definition_dict or {}, "draft"


def report_for(exp, which="auto"):
    """Build the full report model for an experience."""
    defn, resolved = definition_for(exp, which)
    char = None
    if exp.character_id:
        c = db.session.get(Character, exp.character_id)
        if c:
            char = {"id": c.id, "name": c.name,
                    "title": getattr(c, "title", "") or ""}
    meta = {
        "id": exp.id,
        "name": exp.name,
        "description": exp.description or "",
        "version": exp.version or 0,
        "status": exp.status or "draft",
        "kind": exp.kind or "directed",
        "which": resolved,
        "character": char,
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }
    report = build_report(defn, meta, res=_resolvers())
    deployed = _deployed_ids()
    if deployed is not None:
        for s in report["scenes"]:
            for r in s["cues"]:
                a = r.get("asset")
                if a:
                    a["deployed"] = a.get("asset_id") in deployed
    return report
