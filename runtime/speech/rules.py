"""Voice activation rules — normalization, matching and validation.

Pure functions over data — no I/O, no threads, no provider imports;
directly unit-testable. Rules are declarative JSON (Studio-editable,
persisted on-device) — nothing here is Santa-specific; the bundled
default rules are a starting configuration, not embedded behavior.
"""

import re
import unicodedata
from difflib import SequenceMatcher

from .sequencer import validate_group

# Word-boundary substring matching needs padding spaces on both sides.
_WS = re.compile(r"\s+")


def normalize_text(text):
    """Canonicalize a transcript (or configured phrase) for matching:
    NFKD fold, lowercase, punctuation->space, collapse whitespace.
    'Mirror,  MIRROR — shining BRIGHT!' -> 'mirror mirror shining bright'"""
    if not text:
        return ""
    t = unicodedata.normalize("NFKD", str(text)).lower()
    t = re.sub(r"[^a-z0-9\s]", " ", t)
    return _WS.sub(" ", t).strip()


MATCH_STRATEGIES = ("exact", "contains", "fuzzy")

RULE_DEFAULTS = {
    "enabled": True,
    "phrases": [],
    "match": "exact",
    "fuzzy_threshold": 0.8,
    "confidence_min": None,
    "cooldown_s": 0,
    "required_state": None,        # None/"any" or state name(s)
    "scene_id": None,
    "allow_partial": False,        # partials never activate by default
    "priority": 0,
    "group": None,                 # optional experience-sequence spec —
                                   # {id, members[], mode, wrap,
                                   #  cooldown_s, unavailable_*}
    "target_type": "experience",   # experience | sequence
    "sequence_id": None,           # standalone summoning sequence ref —
                                   # resolves through the sequence
                                   # store at activation time
}

_RULE_BOUNDS = {
    "fuzzy_threshold": (0.3, 1.0, float),
    "confidence_min": (0.0, 1.0, float),
    "cooldown_s": (0, 86400, int),
    "priority": (-100, 100, int),
}


def _norm_phrases(rule):
    """All configured phrases for a rule, normalized, primary first."""
    out = []
    for p in [rule.get("phrase")] + list(rule.get("phrases") or []):
        n = normalize_text(p)
        if n and n not in out:
            out.append(n)
    return out


def match_transcript(rule, normalized_transcript):
    """Score one normalized transcript against a rule's phrases.
    Returns {"matched", "score", "phrase"} — phrase is the normalized
    phrase that produced the best score."""
    transcript = normalized_transcript or ""
    if not transcript:
        return {"matched": False, "score": 0.0, "phrase": None}
    phrases = _norm_phrases(rule)
    strategy = rule.get("match", "exact")
    best, best_phrase = 0.0, None
    padded = f" {transcript} "
    for ph in phrases:
        if strategy == "exact":
            score = 1.0 if transcript == ph else 0.0
        elif strategy == "contains":
            score = 1.0 if f" {ph} " in padded else 0.0
        else:  # fuzzy — whole-utterance similarity
            score = SequenceMatcher(None, transcript, ph).ratio()
        if score > best:
            best, best_phrase = score, ph
    threshold = rule.get("fuzzy_threshold", 0.8) \
        if strategy == "fuzzy" else 1.0
    return {"matched": bool(phrases) and best >= threshold,
            "score": round(best, 3), "phrase": best_phrase}


def validate_rule(rule):
    """Normalize + validate one rule dict. Returns (clean, [errors]) —
    mirrors validate_interaction_config's contract."""
    errors = []
    rule = dict(rule or {})
    rid = str(rule.get("id") or "").strip()
    if not rid:
        errors.append("rule.id required")
        rid = "rule"
    clean = dict(RULE_DEFAULTS)
    clean["id"] = rid
    clean["name"] = str(rule.get("name") or rid)
    clean["enabled"] = bool(rule.get("enabled", True))
    phrase = normalize_text(rule.get("phrase"))
    if not phrase:
        errors.append(f"rule '{rid}' needs a primary phrase")
    clean["phrase"] = phrase
    clean["phrases"] = [p for p in (
        normalize_text(x) for x in (rule.get("phrases") or [])) if p]
    m = rule.get("match", RULE_DEFAULTS["match"])
    if m not in MATCH_STRATEGIES:
        errors.append(f"rule '{rid}': match must be one of "
                      f"{MATCH_STRATEGIES}, got {m!r}")
        m = RULE_DEFAULTS["match"]
    clean["match"] = m
    for k, (lo, hi, cast) in _RULE_BOUNDS.items():
        v = rule.get(k, RULE_DEFAULTS[k])
        if v is None and k == "confidence_min":
            clean[k] = None
            continue
        try:
            v = cast(v)
        except (TypeError, ValueError):
            errors.append(f"rule '{rid}': {k} must be numeric, got {v!r}")
            v = RULE_DEFAULTS[k]
        if v is not None and not (lo <= v <= hi):
            errors.append(f"rule '{rid}': {k} out of range "
                          f"{lo}..{hi}, got {v}")
            v = RULE_DEFAULTS[k]
        clean[k] = v
    rs = rule.get("required_state")
    if rs in (None, "", "any"):
        clean["required_state"] = None
    elif isinstance(rs, str):
        clean["required_state"] = [rs.lower()]
    elif isinstance(rs, (list, tuple)) and rs:
        clean["required_state"] = [str(s).lower() for s in rs]
    else:
        errors.append(f"rule '{rid}': required_state must be a state "
                      f"name, list, 'any' or null")
        clean["required_state"] = None
    seq_id = rule.get("sequence_id")
    seq_id = str(seq_id).strip() if seq_id else None
    clean["sequence_id"] = seq_id or None
    # target type is derived, not freeform — a sequence ref makes the
    # rule sequence-targeted; everything else stays an experience rule
    # (a legacy inline `group` spec still overrides at activation time)
    clean["target_type"] = "sequence" if seq_id else "experience"
    exp = rule.get("experience_id") or rule.get("target")
    if not exp and not seq_id:
        # sequence-targeted rules resolve their member at activation;
        # every other target shape still needs an experience id —
        # same requirement the pre-sequence rules enforced
        errors.append(f"rule '{rid}' needs an experience_id target")
    clean["experience_id"] = str(exp or "")
    sc = rule.get("scene_id")
    clean["scene_id"] = str(sc) if sc else None
    clean["allow_partial"] = bool(rule.get("allow_partial", False))
    grp, gerrs = validate_group(rule.get("group"), rid)
    errors.extend(gerrs)
    clean["group"] = grp
    return clean, errors


def validate_rules(rules):
    """Validate a rule list — deduplicates ids (first wins), drops
    phrase-less rules. Returns (clean_list, [errors])."""
    clean, errors, seen = [], [], set()
    for i, r in enumerate(rules or []):
        c, errs = validate_rule(r)
        errors.extend(errs)
        if c["id"] in seen:
            errors.append(f"duplicate rule id '{c['id']}'")
            continue
        if errs:
            continue                       # invalid rules never arm
        seen.add(c["id"])
        clean.append(c)
    return clean, errors


def grammar_phrases(rules):
    """Recognition-grammar word list: every normalized phrase of every
    enabled rule (Vosk grammars take lowercase space-separated text)."""
    out = []
    for r in rules or []:
        if not r.get("enabled"):
            continue
        for p in _norm_phrases(r):
            if p not in out:
                out.append(p)
    return out


def default_rules():
    """Seed rule set — the Operation North Pole summoning. Shipped as
    data (persisted on first boot), not code: operators edit freely."""
    return [{
        "id": "santa-summoning",
        "name": "Santa Summoning",
        "enabled": True,
        "phrase": "mirror mirror shining bright bring us santa claus "
                  "tonight",
        "phrases": ["magic mirror bring us santa claus"],
        "match": "fuzzy",
        "fuzzy_threshold": 0.8,
        "confidence_min": None,
        "cooldown_s": 20,
        "required_state": ["dormant"],
        "experience_id": "onp-001",
        "scene_id": None,
        "allow_partial": False,
        "priority": 0,
    }]
