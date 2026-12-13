# Magic Mirror Experience Package — Authoring Guide

**Format version 1.0.0 · Studio/Runtime ≥ v0.7.0**

An Experience Package is a single JSON file describing a complete
directed experience — metadata, scenes, cues, transitions, asset
references, capability requirements and production notes — portable
between Studio installs and suitable for authoring outside Studio
(e.g. collaboratively with an AI assistant).

This document is written to be sufficient on its own: you do not need
access to Studio internals to produce a valid package.

---

## 1. Package anatomy

```jsonc
{
  "package": "magicmirror/experience-package",   // required marker
  "package_version": "1.0.0",                    // required semver
  "exported_at": "2026-12-07T00:00:00Z",          // informational

  "experience": {                                 // required
    "id": "onp-001",                              // logical id (optional)
    "name": "Operation North Pole — Nice List Check",  // required
    "description": "...",
    "character_id": "santa",                      // must exist in Studio,
                                                 // else imported unbound
    "kind": "directed",
    "tags": ["holiday", "reference"],
    "intensity": "family"                         // family|standard|intense
  },

  "character": {"id": "santa", "name": "Santa Claus"},  // optional ref

  "requirements": {
    "capabilities_required": ["media", "interaction"],
    "capabilities_optional": ["lighting", "audio"]
  },

  "assets": [                    // advisory manifest — the real refs
    {"asset_id": "santa-question-01", "name": "Santa asks the question",
     "asset_type": "video", "required": true},
    {"name": "tinsel_offscreen", "kind": "clip_name", "required": true},
    {"category": "listening", "kind": "media_category", "required": false}
  ],

  "definition": { /* scenes — section 3 */ },
  "notes": {"creative": "...", "production": "..."}   // optional, free-form
}
```

**Version compatibility**: `package_version` major must equal `1`
(current importer accepts `1.x.y`); a `2.x` package is rejected with a
clear message. Extra unknown keys are ignored, so packages stay
forward-compatible.

---

## 2. Logical asset references — never file paths

Packages reference media **logically**:

| Reference | Where used | Resolution at import |
|---|---|---|
| `asset_id` | `media.play`, `audio.play` params | exact registry match → resolved; name match → rewritten to local id; else **unresolved** |
| `clip` name | `audio.play` params | asset name match; else unresolved |
| `category` | `media.play_category` | advisory — resolved at runtime from the device's deployed asset library; never blocks import |
| `group` | `audio.play_group` | must appear in `definition.audio_groups` (warning if not) |

The `assets` manifest is advisory metadata for reviewers and the
name-fallback resolver — cues carry the authoritative references.

Unresolved assets/capabilities are allowed: the experience imports as
a **draft flagged `_import_unresolved`**, editable in the Lab, but
**publish is blocked** until the dependencies exist.

---

## 3. The definition

`definition` is the same shape Studio stores as the draft (the runtime
wrapper is rebuilt at publish — do not include it).

```jsonc
"definition": {
  "entry_scene": "dormant",                    // required — must match a scene id
  "activation": {
    "auto": true, "trigger": "presence_confirmed",
    "confirm_ms": 800, "debounce_ms": 250,
    "departure_delay_ms": 4000, "cooldown_s": 60
  },
  "capabilities_required": ["media"],
  "capabilities_optional": ["lighting", "audio", "interaction"],
  "max_duration_s": 300, "cooldown_s": 60,
  "vars": {"guest_name": ""},                  // template vars
  "audio_groups": {"santa_reactions": ["clip-a", "clip-b"]},
  "audio_ducking": {"enabled": true, "amount_pct": 60},
  "scenes": [ /* ... */ ]
}
```

### 3.1 Scenes

```jsonc
{
  "id": "listen",              // required, unique, referenced by transitions
  "name": "Listening",
  "stage": "engagement",       // dormant|anticipation|manifestation|
                               // engagement|departure|recovery
  "completion": "manual",      // manual|all_cues_done|first_cue_done
  "next": "responded",         // default advance on scene completion
  "timeout_s": 45,
  "timeout_behavior": "departure",  // next|abort|departure|hold
  "cues": [ ... ],
  "transitions": [ ... ]
}
```

### 3.2 Cues

```jsonc
{"id": "l_loop", "type": "media.play_category",
 "params": {"category": "listening", "character_id": "santa",
            "loop": true},
 "required": false,            // failure fails the scene when true
 "shared": false,
 "completion": {"type": "adapter"},   // default: instant ack
 "trigger": {"type": "offset_ms", "offset_ms": 1500},
 "condition": {"field": "interaction_state", "equals": "listening"}}
```

**Cue types** (`<subsystem>.<action>`):

| Subsystem | Types |
|---|---|
| `media` | `black`, `play`, `play_loop`, `play_category`, `stop`, `animation_state` |
| `lighting` | `effect`, `zone`, `transition`, `set`, `fade`, `off` |
| `audio` | `play`, `loop`, `fade`, `stop`, `pause`, `resume`, `volume`, `set_volume`, `set_mute`, `play_group`, `apply_preset`, `stop_all` |
| `interaction` | `arm`, `await`, `cancel` (v0.7 Guest Interaction Engine) |
| `voice` | `dialogue`, `listen`, `think`, `speak` (simulated stub) |
| `physical` | `effect`, `stop`, `reset` |
| `control` | `wait_event`, `wait_cues`, `branch`, `random`, `transition`, `complete` |

Useful params: media — `asset_id`, `category`, `character_id`, `loop`,
`dialogue`, `selection`; audio — `asset_id`/`clip`/`group`, `bus`
(`character_media|voice|media|ambience|sound_effects|music|master`),
`gain` 0-100, `duration_s`, `fade_in_ms`, `fade_out_ms`, `dialogue`;
lighting — `effect`, `zone`, `color` `#rrggbb`, `duration_ms`;
interaction — no required params (timing lives in runtime config);
`arm`/`await` accept an optional `responses` classification spec
(section 4.1); control.wait_event — `event`, `timeout_s`;
control.branch — `condition`; control.transition — `to_scene`;
control.random — `options`.

**Triggers** (when a cue dispatches): `immediate` (default),
`offset_ms`, `on_cue` (`cue` id), `on_event` (`event` name),
`on_condition` (`condition`), `timeout` (scene timeout).

### 3.3 Transitions & events

```jsonc
"transitions": [
  {"event": "interaction.response_complete", "to_scene": "responded"},
  {"event": "interaction.timeout", "to_scene": "no_response",
   "condition": {"field": "var", "value": {"name": "asked", "equals": 1}}}
]
```

**Scene references must be canonical scene `id`s.** As of v0.7.3 the
importer also accepts unique scene **names** (or differently-cased ids)
and rewrites them to ids with a warning — e.g. `to_scene: "Manifestation"`
against `{"id": "manifestation", "name": "Manifestation"}` resolves to
`manifestation`. A name shared by two scenes is rejected as ambiguous;
a ref matching nothing fails validation. This applies to every ref
surface: `entry_scene`, `next`, `transitions[].to_scene`,
`timeout_behavior: "scene:<id>"`, and `to_scene`/branch legs/random
options in control cues.

Common events: `presence_detected`, `presence_confirmed`,
`presence_lost`, `visitor_departing`, `manual_farewell`,
`playback_started`, `playback_completed`, `playback_stopped`,
`playback_failed`, `audio_completed`, `cue_failed`, and the **GIE
events**: `interaction.armed`, `interaction.listening`,
`interaction.speech_started`, `interaction.speech_ended`,
`interaction.response_complete`, `interaction.classified` (`data`:
`category`, `text`, `confidence`, `score`), `interaction.unrecognized`,
`interaction.timeout`
(`data.reason`: `no_response`|`max_duration`), `interaction.cancelled`,
`interaction.error`.

Condition fields for `branch`/`on_condition`/transition `condition`:
`presence`, `proximity`, `presence_ms`, `scene_elapsed_ms`,
`elapsed_ms`, `active_cues`, `completed_cues`, `cue_completed`, `var`
(`{name,equals}`), `random_pct`, `interaction_state`,
`interaction_result`, and for classified sessions
`interaction_category` (the category name that matched),
`interaction_text`, `interaction_confidence`.

---

## 4. The listening pattern (GIE)

The canonical ask-and-listen choreography:

```jsonc
{"id": "listen", "completion": "manual", "timeout_s": 45,
 "timeout_behavior": "departure",
 "cues": [
   {"id": "l_arm", "type": "interaction.arm"},
   {"id": "l_await", "type": "interaction.await"},
   {"id": "l_loop", "type": "media.play_category",
    "params": {"category": "listening", "loop": true}}
 ],
 "transitions": [
   {"event": "interaction.response_complete", "to_scene": "responded"},
   {"event": "interaction.timeout", "to_scene": "no_response"}
 ]}
```

`arm` opens a detection session once playback is quiescent; `await`
completes when the session reaches any terminal state; the listening
media loops until the *next scene's* media cue seamlessly replaces it
— do not stop it manually. Scene-exit always cancels the session, so
abort/departure paths need no cleanup cues.

### 4.1 The classified listening pattern (interaction contract 1.1)

Give `interaction.arm` a `responses` spec and the same scene branches
on what the guest *said* — the offline speech recognizer transcribes
inside the session and classifies each final transcript against the
category vocabularies:

```jsonc
{"id": "listen", "completion": "manual", "timeout_s": 45,
 "timeout_behavior": "departure",
 "cues": [
   {"id": "l_arm", "type": "interaction.arm",
    "params": {"responses": {
      "match": "contains",          // word-boundary contains (default)
                                    // | exact | fuzzy
      "fuzzy_threshold": 0.8,       // fuzzy only
      "confidence_min": 0.5,        // recognizer confidence gate
      "timeout_s": 10,              // response window (defaults to the
                                    // runtime's response_timeout_s)
      "categories": {
        "affirmative": ["yes", "yep", "yeah", "i have", "of course"],
        "negative": ["no", "nope", "not really", "i haven't",
                     "i have not"]
      }}}},
   {"id": "l_await", "type": "interaction.await",
    "completion": {"type": "adapter"}},
   {"id": "l_loop", "type": "media.play_category",
    "params": {"category": "listening", "loop": true}}
 ],
 "transitions": [
   {"event": "interaction.classified",
    "condition": {"field": "interaction_category", "op": "eq",
                  "value": "affirmative"},
    "to_scene": "respond_yes"},
   {"event": "interaction.classified",
    "condition": {"field": "interaction_category", "op": "eq",
                  "value": "negative"},
    "to_scene": "respond_no"},
   {"event": "interaction.unrecognized", "to_scene": "respond_unsure"},
   {"event": "interaction.timeout",      "to_scene": "respond_unsure"}
 ]}
```

Semantics, all enforced by the runtime — nothing Santa-specific lives
in code:

- **Classified** — a transcript matched exactly one category with
  confidence ≥ `confidence_min` → `interaction.classified` with
  `interaction_category` set; the scene branches on the condition.
- **Unrecognized** — speech was heard but no category matched (or the
  best match tied across categories, or fell below the confidence
  gate) → the session keeps listening until the window closes, then
  emits `interaction.unrecognized`. Ambiguous and low-confidence
  answers never pick a branch by accident.
- **Timeout** — silence for the whole window → `interaction.timeout`
  (`no_response`) — a *distinct* event from `unrecognized` even when
  both route to the same scene, so the run report can tell "guest was
  quiet" from "guest said something we couldn't place".
- **Negation safety** — matching is word-boundary aware and the
  longest matching phrase wins: `"i have not"` classifies negative,
  never affirmative. List negated forms explicitly.
- **Self-dialogue** — the recognizer only accepts frames while the
  session is listening (post-playback suppression + settle windows
  still apply), so the character's own question can't trigger a
  classification; a silent looping listening video does not inhibit
  recognition.
- **Restoration** — when the session ends (any outcome) or the scene
  exits/aborts, the speech engine restores the previous mode and the
  global voice-activation grammar automatically.

While a session runs, the recognizer grammar is constrained to the
category phrases, so off-vocabulary answers classify as `unrecognized`
rather than being forced into the nearest branch.

---

## 5. Import behaviour

- Imports **always** land as unpublished drafts — nothing plays,
  publishes or touches hardware.
- Structural errors (bad JSON, wrong marker, major-version mismatch,
  contract violations) reject the import with the full error list.
- Unresolved assets/capabilities import as a flagged draft; the flag
  re-verifies at publish time.
- Conflicts (existing experience id or name) present options: import
  as new, replace an existing **draft**, or cancel. Published
  experiences are never overwritten.
- Round-trip: export → reimport preserves scenes, cues, transitions,
  activation, vars, audio groups and capabilities.

See `examples/minimal-package.json` and
`examples/onp-001-nice-list-check.json` for complete working packages;
`schema/experience-package.schema.json` is the machine-readable schema
(also served at `/experiences/api/package/schema`).
