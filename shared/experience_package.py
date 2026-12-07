"""Experience Package — portable, versioned JSON export/import format.

A package wraps a *draft* directed definition (the same dict
`Experience.definition` stores) plus metadata, a character reference,
an asset manifest (logical references — asset_ids, clip names and
media categories; never filesystem paths), capability requirements and
free-form production notes.

Format marker: {"package": "magicmirror/experience-package",
               "package_version": "1.0.0"}

Compatibility: major version must match PACKAGE_VERSION_MAJOR; minor
is additive only. Unknown extra keys are preserved on the package but
ignored by importers — forward-compatible authoring outside Studio.

No credentials, device ids, URLs or absolute paths are ever emitted —
exports are safe to share and reimport elsewhere.
"""

import json
import re
from datetime import datetime, timezone

from .experience_contract import validate_definition, SUBSYSTEMS

PACKAGE_FORMAT = "magicmirror/experience-package"
PACKAGE_VERSION = "1.0.0"
PACKAGE_VERSION_MAJOR = 1

# Draft-definition keys carried in the package (the compiled runtime
# wrapper — experience metadata + published_at — is rebuilt at publish).
DEFINITION_KEYS = [
    "entry_scene", "activation", "capabilities_required",
    "capabilities_optional", "max_duration_s", "cooldown_s", "vars",
    "audio_groups", "audio_ducking", "scenes", "seed_rev", "notes",
]

# cue params that hold logical asset references
_ASSET_ID_PARAMS = ("asset_id",)
_CLIP_PARAM = "clip"
_GROUP_PARAM = "group"
_CATEGORY_PARAM = "category"

EXPERIENCE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


# ---------------------------------------------------------------------------
# Export
# ---------------------------------------------------------------------------

def collect_asset_refs(definition):
    """Walk cues; return logical asset references:
    {asset_ids: set, clips: set, groups: set, categories: set}."""
    refs = {"asset_ids": set(), "clips": set(),
            "groups": set(), "categories": set()}
    for scene in (definition or {}).get("scenes") or []:
        for cue in scene.get("cues") or []:
            p = cue.get("params") or {}
            for k in _ASSET_ID_PARAMS:
                if p.get(k):
                    refs["asset_ids"].add(p[k])
            if p.get(_CLIP_PARAM):
                refs["clips"].add(p[_CLIP_PARAM])
            if p.get(_GROUP_PARAM):
                refs["groups"].add(p[_GROUP_PARAM])
            if p.get(_CATEGORY_PARAM):
                refs["categories"].add(p[_CATEGORY_PARAM])
    for members in (definition.get("audio_groups") or {}).values():
        for m in members or []:
            if isinstance(m, dict) and m.get("asset_id"):
                refs["asset_ids"].add(m["asset_id"])
            elif isinstance(m, str):
                refs["asset_ids"].add(m)
    return refs


def build_package(exp_dict, definition, character=None,
                  asset_lookup=None, notes=None, version=None):
    """Compose the portable package.

    exp_dict: {name, description, character_id, tags, intensity} (+id)
    definition: the draft definition dict (scenes, entry_scene, ...)
    asset_lookup: optional callable asset_id -> {name, asset_type, ...}
    """
    refs = collect_asset_refs(definition)
    manifest = []
    for aid in sorted(refs["asset_ids"]):
        meta = asset_lookup(aid) if asset_lookup else None
        manifest.append({
            "asset_id": aid,
            "name": (meta or {}).get("name"),
            "asset_type": (meta or {}).get("asset_type"),
            "required": True})
    for clip in sorted(refs["clips"]):
        manifest.append({"name": clip, "kind": "clip_name",
                         "required": True})
    for cat in sorted(refs["categories"]):
        manifest.append({"category": cat, "kind": "media_category",
                         "required": False})
    pkg = {
        "package": PACKAGE_FORMAT,
        "package_version": PACKAGE_VERSION,
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "experience": {
            "id": exp_dict.get("id"),
            "name": exp_dict.get("name"),
            "description": exp_dict.get("description") or "",
            "character_id": exp_dict.get("character_id"),
            "kind": exp_dict.get("kind") or "directed",
            "version": version or exp_dict.get("version") or 0,
            "tags": exp_dict.get("tags") or [],
            "intensity": exp_dict.get("intensity") or "standard",
        },
        "character": character,
        "requirements": {
            "capabilities_required":
                definition.get("capabilities_required") or [],
            "capabilities_optional":
                definition.get("capabilities_optional") or [],
        },
        "assets": manifest,
        "definition": {k: definition[k] for k in DEFINITION_KEYS
                       if k in definition},
        "notes": notes or {},
    }
    return pkg


# ---------------------------------------------------------------------------
# JSON Schema (served to external authors + downloadable from the Lab)
# ---------------------------------------------------------------------------

PACKAGE_JSON_SCHEMA = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "$id": "https://magicmirror/schemas/experience-package-1.0.0.json",
    "title": "Magic Mirror Experience Package",
    "type": "object",
    "required": ["package", "package_version", "experience",
                 "definition"],
    "properties": {
        "package": {"const": PACKAGE_FORMAT},
        "package_version": {"type": "string",
                            "pattern": "^\\d+\\.\\d+\\.\\d+$"},
        "exported_at": {"type": "string"},
        "experience": {
            "type": "object",
            "required": ["name"],
            "properties": {
                "id": {"type": "string"},
                "name": {"type": "string", "minLength": 1},
                "description": {"type": "string"},
                "character_id": {"type": ["string", "null"]},
                "kind": {"const": "directed"},
                "tags": {"type": "array", "items": {"type": "string"}},
                "intensity": {"type": "string"},
            },
        },
        "character": {"type": ["object", "null"]},
        "requirements": {
            "type": "object",
            "properties": {
                "capabilities_required":
                    {"type": "array", "items": {"type": "string"}},
                "capabilities_optional":
                    {"type": "array", "items": {"type": "string"}},
                "runtime_min": {"type": "string"},
            },
        },
        "assets": {
            "type": "array",
            "items": {"type": "object"},
        },
        "definition": {
            "type": "object",
            "required": ["entry_scene", "scenes"],
            "properties": {
                "entry_scene": {"type": "string"},
                "activation": {"type": "object"},
                "capabilities_required":
                    {"type": "array", "items": {"type": "string"}},
                "capabilities_optional":
                    {"type": "array", "items": {"type": "string"}},
                "max_duration_s": {"type": ["number", "null"]},
                "cooldown_s": {"type": "number"},
                "vars": {"type": "object"},
                "audio_groups": {"type": "object"},
                "audio_ducking": {"type": ["object", "null"]},
                "notes": {"type": ["object", "string"]},
                "scenes": {
                    "type": "array", "minItems": 1,
                    "items": {
                        "type": "object",
                        "required": ["id", "cues"],
                        "properties": {
                            "id": {"type": "string"},
                            "name": {"type": "string"},
                            "stage": {"type": "string"},
                            "completion": {"type": "string"},
                            "next": {"type": "string"},
                            "timeout_s": {"type": "number"},
                            "timeout_behavior": {"type": "string"},
                            "cues": {"type": "array",
                                     "items": {"type": "object"}},
                            "transitions": {"type": "array",
                                            "items": {"type": "object"}},
                        },
                    },
                },
            },
        },
        "notes": {"type": ["object", "null"]},
    },
    "additionalProperties": True,
}


def _schema_check(pkg):
    """Structural schema validation (dependency-free subset of the JSON
    Schema above — the .schema.json document is the published form)."""
    errors = []
    if not isinstance(pkg, dict):
        return ["package must be a JSON object"]
    if pkg.get("package") != PACKAGE_FORMAT:
        errors.append(f"package must be '{PACKAGE_FORMAT}', got "
                      f"{pkg.get('package')!r}")
    ver = str(pkg.get("package_version", ""))
    if not re.match(r"^\d+\.\d+\.\d+$", ver):
        errors.append(f"package_version must be semver, got {ver!r}")
    elif int(ver.split(".")[0]) != PACKAGE_VERSION_MAJOR:
        errors.append(f"package_version {ver} is incompatible — this "
                      f"Studio accepts major {PACKAGE_VERSION_MAJOR}.x")
    exp = pkg.get("experience")
    if not isinstance(exp, dict) or not (exp or {}).get("name"):
        errors.append("experience.name is required")
    d = pkg.get("definition")
    if not isinstance(d, dict):
        errors.append("definition object is required")
    else:
        if not d.get("entry_scene"):
            errors.append("definition.entry_scene is required")
        scenes = d.get("scenes")
        if not isinstance(scenes, list) or not scenes:
            errors.append("definition.scenes must be a non-empty list")
    return errors


# ---------------------------------------------------------------------------
# Import analysis
# ---------------------------------------------------------------------------

def analyze_package(pkg, resolve=None):
    """Validate + analyse a package WITHOUT touching the DB.

    resolve: optional {asset: fn(aid)->asset|None,
                       asset_by_name: fn(name)->asset|None,
                       effect: fn(name)->bool,
                       capability: fn(cap)->bool}
    Returns {errors, warnings, summary, unresolved, resolutions,
             definition, meta} — errors block import; unresolved
    dependencies import as flagged draft.
    """
    errors = _schema_check(pkg)
    report = {"errors": errors, "warnings": [],
              "summary": {}, "unresolved": {"assets": [],
                                            "capabilities": []},
              "resolutions": {}, "definition": None, "meta": {}}
    if errors:
        return report
    d = dict(pkg["definition"])
    res = resolve or {}

    # -- scene reference canonicalization --------------------------------
    # External authors commonly write display names or differently-cased
    # ids in transition targets — resolve them to canonical ids before
    # choreography validation so name refs don't false-report missing.
    cref = canonicalize_scene_refs(d)
    for label, old, new in cref["rewrites"]:
        report["warnings"].append(
            f"{label}: scene ref '{old}' resolved to '{new}'")
    for label, ref in cref["ambiguous"]:
        errors.append(
            f"{label}: scene ref '{ref}' is ambiguous — matches "
            f"multiple scene names; use the canonical scene id")
    # missing refs are left unrewritten — validate_definition reports
    # them below with per-site "transition to missing scene" errors.

    # -- choreography validation -----------------------------------------
    # validate_definition expects the compiled shape — wrap the draft
    # with the package's experience metadata.
    exp_meta = pkg.get("experience") or {}
    compiled = {"experience": {
        "id": exp_meta.get("id") or "package-import",
        "name": exp_meta.get("name") or "package",
        "character_id": exp_meta.get("character_id"),
        "entry_scene": d.get("entry_scene"),
        "activation": d.get("activation") or {},
        "capabilities_required": d.get("capabilities_required") or [],
        "capabilities_optional": d.get("capabilities_optional") or [],
        "max_duration_s": d.get("max_duration_s"),
        "cooldown_s": d.get("cooldown_s", 30),
        "vars": d.get("vars") or {},
        "audio_groups": d.get("audio_groups") or {},
    }, "scenes": d.get("scenes") or []}
    # Lenient resolvers for choreography validation — missing assets and
    # unavailable capabilities are reported under `unresolved` below
    # (importable-as-draft), not as hard errors.
    vres = dict(res)
    vres["asset"] = lambda aid: True
    vres["capability"] = lambda c: True
    v = validate_definition(compiled, resolve=vres) \
        if vres else validate_definition(compiled)
    errors.extend(v["errors"])
    report["warnings"].extend(v["warnings"])

    # -- asset resolution -------------------------------------------------
    refs = collect_asset_refs(d)
    asset_fn = res.get("asset") or (lambda aid: None)
    by_name = res.get("asset_by_name") or (lambda name: None)
    for aid in sorted(refs["asset_ids"]):
        if asset_fn(aid):
            report["resolutions"][aid] = aid
            continue
        # name-based fallback: the package manifest may carry a name for
        # this id that exists locally under a different id — rewrite.
        entry = next((a for a in (pkg.get("assets") or [])
                      if a.get("asset_id") == aid), {})
        local = by_name(entry.get("name")) if entry.get("name") else None
        if local:
            new_id = local.get("asset_id") or local.get("id")
            report["resolutions"][aid] = new_id
            _rewrite_asset_refs(d, aid, new_id)
            report["warnings"].append(
                f"asset '{entry.get('name')}' resolved by name to "
                f"local id {new_id}")
        else:
            report["unresolved"]["assets"].append(
                aid if not entry.get("name")
                else f"{aid} ({entry['name']})")
    for clip in sorted(refs["clips"]):
        if not by_name(clip):
            report["unresolved"]["assets"].append(f"clip:{clip}")
    groups_defined = set((d.get("audio_groups") or {}).keys())
    for g in sorted(refs["groups"] - groups_defined):
        report["warnings"].append(
            f"audio group '{g}' has no audio_groups definition")

    # -- capability requirements -----------------------------------------
    cap_fn = res.get("capability") or (lambda c: True)
    req = (pkg.get("requirements") or {}).get("capabilities_required") \
        or d.get("capabilities_required") or []
    for cap in req:
        base = str(cap).split(":")[0]
        if base not in SUBSYSTEMS:
            report["unresolved"]["capabilities"].append(cap)
            continue
        if not cap_fn(cap):
            report["unresolved"]["capabilities"].append(cap)

    # -- summary ----------------------------------------------------------
    scenes = d.get("scenes") or []
    cue_count = sum(len(s.get("cues") or []) for s in scenes)
    report["summary"] = {
        "name": (pkg.get("experience") or {}).get("name"),
        "package_version": pkg.get("package_version"),
        "scenes": len(scenes), "cues": cue_count,
        "scene_ids": [s.get("id") for s in scenes],
        "character_id": (pkg.get("experience") or {})
        .get("character_id"),
        "capabilities_required": req,
        "assets_referenced": len(refs["asset_ids"] | refs["clips"]),
        "unresolved_count":
            len(report["unresolved"]["assets"]) +
            len(report["unresolved"]["capabilities"]),
    }
    report["meta"] = {
        "experience_id": (pkg.get("experience") or {}).get("id"),
        "exported_at": pkg.get("exported_at"),
    }
    report["errors"] = errors
    report["definition"] = d if not errors else None
    return report


def _scene_lookup(scenes):
    """Build resolution maps for canonicalizing scene references.

    Returns (by_id, by_id_ci, by_name, ambiguous_names): exact ids,
    case-insensitive ids, unambiguous lowercased display names, and
    names shared by more than one scene (never resolvable)."""
    by_id = {}
    by_id_ci = {}
    by_name = {}
    ambiguous_names = set()
    for s in scenes:
        sid = s.get("id")
        if sid:
            by_id[sid] = sid
            by_id_ci.setdefault(sid.lower(), sid)
        name = (s.get("name") or "").strip().lower()
        if not name:
            continue
        if name in ambiguous_names:
            continue
        if name in by_name and by_name[name] != sid:
            ambiguous_names.add(name)
            del by_name[name]
        else:
            by_name[name] = sid
    return by_id, by_id_ci, by_name, ambiguous_names


def _scene_ref_slots(definition):
    """Yield (label, ref, setter) for every scene reference in a draft
    definition: entry scene, automatic progression (next), conditional
    transitions, timeout destinations (scene:<id>) and transition cues
    (control.transition / control.branch / control.random)."""
    d = definition
    yield ("entry_scene", d.get("entry_scene"),
           lambda v: d.__setitem__("entry_scene", v))
    for s in d.get("scenes") or []:
        sid = s.get("id")
        yield (f"scene {sid}.next", s.get("next"),
               lambda v, s=s: s.__setitem__("next", v))
        tb = s.get("timeout_behavior")
        if isinstance(tb, str) and tb.startswith("scene:"):
            yield (f"scene {sid}.timeout_behavior",
                   tb.split(":", 1)[1],
                   lambda v, s=s: s.__setitem__(
                       "timeout_behavior", f"scene:{v}"))
        for i, tr in enumerate(s.get("transitions") or []):
            yield (f"scene {sid}.transitions[{i}]",
                   tr.get("to_scene"),
                   lambda v, tr=tr: tr.__setitem__("to_scene", v))
        for i, cue in enumerate(s.get("cues") or []):
            cid = cue.get("id")
            p = cue.get("params") or {}
            t = cue.get("type")
            if t == "control.transition":
                yield (f"scene {sid} cue[{i}] '{cid}'.to_scene",
                       p.get("to_scene"),
                       lambda v, p=p: p.__setitem__("to_scene", v))
            elif t == "control.branch":
                for leg in ("then", "else"):
                    legd = p.get(leg)
                    if isinstance(legd, dict):
                        yield (f"scene {sid} cue[{i}] '{cid}'.{leg}",
                               legd.get("to_scene"),
                               lambda v, legd=legd: legd.__setitem__(
                                   "to_scene", v))
            elif t == "control.random":
                for j, opt in enumerate(p.get("options") or []):
                    yield (f"scene {sid} cue[{i}] '{cid}'.options[{j}]",
                           opt,
                           lambda v, p=p, j=j: p["options"].__setitem__(
                               j, v))


def canonicalize_scene_refs(definition):
    """Resolve every scene reference to a canonical scene id.

    Order per reference: exact id (kept) → case-insensitive id →
    unique display-name match → ambiguous name → unresolved.

    Returns {"rewrites": [(label, old, new)], "ambiguous": [(label,
    ref)], "missing": [(label, ref)]}. Only unambiguous refs are
    rewritten — missing/ambiguous are reported for the caller to turn
    into actionable validation or repair output."""
    scenes = (definition or {}).get("scenes") or []
    by_id, by_id_ci, by_name, ambiguous_names = _scene_lookup(scenes)
    out = {"rewrites": [], "ambiguous": [], "missing": []}
    for label, ref, setter in _scene_ref_slots(definition or {}):
        if ref is None or ref in by_id:
            continue
        key = str(ref).lower()
        if key in by_id_ci:
            setter(by_id_ci[key])
            out["rewrites"].append((label, ref, by_id_ci[key]))
        elif key in by_name:
            setter(by_name[key])
            out["rewrites"].append((label, ref, by_name[key]))
        elif key in ambiguous_names:
            out["ambiguous"].append((label, ref))
        else:
            out["missing"].append((label, ref))
    return out


def _rewrite_asset_refs(definition, old_id, new_id):
    for scene in (definition.get("scenes") or []):
        for cue in scene.get("cues") or []:
            p = cue.get("params") or {}
            if p.get("asset_id") == old_id:
                p["asset_id"] = new_id
    for members in (definition.get("audio_groups") or {}).values():
        for i, m in enumerate(members or []):
            if isinstance(m, dict) and m.get("asset_id") == old_id:
                m["asset_id"] = new_id
            elif m == old_id:
                members[i] = new_id


def parse_package(text):
    """Parse raw package text -> (pkg, error)."""
    try:
        pkg = json.loads(text)
    except ValueError as e:
        return None, f"invalid JSON: {e}"
    return pkg, None
