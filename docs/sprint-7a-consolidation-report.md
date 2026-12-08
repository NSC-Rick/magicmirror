# Sprint 7A — Architectural Consolidation Report

Read-only audit of Magic Mirror v0.7.4 (`b241a1e`), 558 tests.
No code, configuration, or experience changes were made.

Status legend: **CONFIRMED** (verified in source) ·
**HYPOTHESIS** (consistent with evidence, needs runtime data) ·
**RISK** (latent, not yet observed as a defect).

---

## 1. Executive summary

The platform's subsystems are individually sound, and 550+ tests prove
the contracts under simulation. The live-commissioning pain is not
feature depth — it is that **several controls write to different
authorities (or none), and a few write paths silently fight each
other**.

Three findings account for the observed behavior:

1. **Audio (CONFIRMED DEFECT)** — A `dialogue:true` video cue calls
   `audio.duck_hold(cue.id)`. The default duck policy's `targets`
   includes `character_media`, so the clip ducks *its own* embedded
   audio ~60% for its full duration. Dashboard plays never raise a
   hold → full volume. This fully explains "Dashboard audible /
   Experience barely audible" under identical ALSA settings.
2. **Scene completion (CONFIRMED SEMANTICS + HYPOTHESIS)** — ONP's
   engagement scene is `completion:"manual"`: it *cannot* finish on
   cues — only an event transition or `timeout_s` exits it. That is
   correct intent (it's a hold scene) but the model has no
   "foreground done + background cancelled" policy. The 120→15/30s
   observation points at `max_duration_s:300`, which `tick()` checks
   **before** scene timeouts — long engagements push the run past 300s
   and `experience_aborted` kills the exec, possibly *while entering
   or playing* farewell.
3. **Persistence gaps (CONFIRMED)** — Audio mixer state and
   interaction config are memory-only on the runtime. Every restart
   silently returns to defaults; Studio has no indicator that live
   state differs from the last-applied preset.

## 2. Current architecture and execution-path findings

```
Studio (authoring/ops)                    Runtime (Pi)
─────────────────────────                 ─────────────────────────
Designer → publish → POST /experiences/deploy → .experiences.json
Control Ctr → POST /animation/category  → animation_engine → media.play
Dashboard → POST /playback/play         → play_media(internal=False)
Experience run → director → cue.execute → MediaSubsystem
                                          → ctx.play_media(internal=True)
                                          → media.play  (+duck_hold)
Audio Lab → /audio/* (mixer, play, test)  → AudioEngine (memory-only)
Interaction Lab → /interaction/*          → InteractionEngine (memory-only)
Display page → POST /display/config       → .display.json (persisted)
Devices → token/reachability              → config.yaml (ops-owned)
```

All playback funnels to `LibVlcBackend.play` — good. The divergence is
in *what surrounds* the call: `internal` (director-vs-manual
arbitration) and `dialogue` (duck_hold) exist only on the cue path,
and `is_done` reads a single global playback tracker rather than a
per-cue session.

## 3. Configuration ownership matrix

| Parameter | Purpose | Authoritative owner | Persistence | UI surfaces | Runtime consumer | Conflicts |
|---|---|---|---|---|---|---|
| `display.*` (scaling, offsets, positioning_mode, transition, underlay, seamless) | surface geometry + transitions | Runtime (`.display.json`) | persisted, survives restart | Studio Display page (writes POST /display/config); config.yaml `display:` seeds first boot | DisplayEngine, LibVlcBackend | config.yaml vs .display.json precedence ambiguous — which wins on conflicting boot? |
| `audio.master_volume`, bus volumes, mute, solo, ducking | mixer state | Runtime engine **in memory only** | **none** | Studio Audio Lab mixer; `experience.audio_ducking` (deploy-time override); cue `gain`/`bus` | AudioEngine → VLC `audio_set_volume` | three writers (mixer, /playback/volume, config `volume:`) to the same VLC volume, no precedence, no persistence |
| `volume` (config.yaml) | VLC base volume at boot | config.yaml | file | none in Studio | LibVlcBackend._ensure_player | overwritten at runtime by mixer pushes; label misleading |
| `interaction.*` (sensitivity, margins, EOS, timeouts, device) | GIE detection | Runtime engine **in memory only** | **none** | Studio Interaction Lab | InteractionEngine/provider | POST /interaction/config validated + readback ✓ but lost on restart |
| `experiences` (deployed defs) | orchestration | Runtime `.experiences.json` | persisted | Designer publishes; Control Ctr triggers | Director | deploy-vs-draft boundary clean ✓ |
| `profiles` (looping/character maps) | animation content | Runtime `.profiles.json` | persisted | Character Ctr | AnimationEngine | — |
| `api_token`, `player`, `media_dir`, `display_env`, `state_timeouts`, `esp32.transport` | ops/identity | config.yaml | file | Device Manager shows reachability only | runtime boot | correct — Studio read-only is right |
| ALSA mixer | OS output level | OS (amixer) | OS | **none** | all audio | invisible to Studio; commissioning requires SSH |
| cue `gain`, `bus`, `dialogue` | per-cue audio intent | published experience | in `.experiences.json` | Designer cue editor | AudioEngine/duck_hold | `dialogue` has hidden side-effect (duck hold on own bus — defect) |
| `sensor_cfg` (confirm_ms, debounce, departure_delay, cooldown) | presence timing | experience def `activation` | `.experiences.json` | Designer | Director tick | `_sensor_cfg.update` at deploy mutates director-global state — survives into *other* experiences |

Orphaned/ambiguous: config `volume:` (superseded by mixer pushes at
runtime but still applied at player init); `audio_ducking` deploy-time
override (invisible in Audio Lab — policy changes under a running
mixer with no provenance marker).

## 4. Duplicate / conflicting control inventory

| # | Finding | Severity |
|---|---|---|
| D1 | Two writers to VLC player volume: mixer `media_volume_cb` (continuous) vs `POST /playback/volume` (instant). Value-diffed push means manual set is overwritten on next mixer change; mixer change never reports that it clobbered a manual level. | High |
| D2 | Duck `targets` statically includes `character_media`; `duck_hold` sources from `character_media` therefore duck themselves. | **Critical (defect)** |
| D3 | Audio mixer + interaction config: memory-only, reset on restart, no "differs from saved" indicator. | High |
| D4 | `experience.audio_ducking` deploy-time override mutates live policy with no provenance/revert. | Medium |
| D5 | `display:` config.yaml block vs `.display.json` — two seed sources, precedence undocumented. | Medium |
| D6 | Director `_sensor_cfg` is per-runtime-global but updated from per-experience `activation` at deploy — one experience's tuning leaks to others. | Medium |
| D7 | `sync_state` vs `deployed` — *resolved in v0.7.3* (`a7f9368`): both now derive from runtime asset index. | — closed |

## 5. Audio root-cause analysis (CONFIRMED DEFECT)

### Symptom
Same asset, same Pi, same ALSA: Dashboard play audible; directed
experience play barely audible.

### The gain chain (all video audio flows through it)

```
ALSA device level        ← OS, invisible to Studio
   ↓
AudioEngine master       (default 60, AUDIO_DEFAULT_MASTER)
   × character_media bus (default 80)
   × duck factor         (1.0, or 0.4 while a duck source is live)
   = _media_effective()  → _push_media_volume()
   ↓                     media_volume_cb → media.set_volume()
VLC player volume        audio_set_volume on ALL slots
   ↓
speaker
```

Dashboard: `/playback/play` → `play_media(internal=False)` → no
`dialogue` concept → no duck hold → effective ≈ `60×80/100` = **48**.

Directed cue: `MediaSubsystem.execute` (`runtime/subsystems.py:47,55`)
— `params.dialogue:true` → `ctx.audio.duck_hold(cue["id"])`. Every ONP
clip cue sets `dialogue:true`. The hold lasts the cue's whole life
(`is_done`/`cancel` release it).

`_duck_sources()` non-empty → `_apply_ducking` ramps `_bus_duck_pct`
to `amount_pct` (60) on **every bus in `targets`** —
`AUDIO_DUCKABLE_BUSES = [ambience, music, sound_effects,
character_media]` (`shared/constants:524`). `character_media` is in
the target list, so:

```
60 × 80 × (1 − 0.60) / 100 = 19.2 → player volume ≈ 19  (vs 48)
```

A ~60% gain cut for the entire clip — "barely audible."

### Design intent vs implementation
`duck_hold` exists so embedded dialogue ducks *background* buses
(ambience/music/sfx). The target list is static and includes the bus
the dialogue itself lives on — the hold has no notion of "source bus,
exempt it." When the trigger is a `character_voice` instance, ducking
`character_media` is correct; when the trigger is `duck_hold` from a
media cue, it is self-defeating.

### Secondary findings
- `duck_release` in `MediaSubsystem.is_done` fires on the *global*
  tracker's terminal status — could release early/late around
  transitions (same global-anchoring fragility as the farewell bug,
  lower stakes).
- `effective_volume` for standalone audio instances divides by 1e4 and
  `_media_effective` by 1e2 — correct per their domains, but the two
  scales side-by-side are a maintenance hazard (the v0.6.2 comment
  documents a past bug of exactly this class).
- `experience.audio_ducking` (`experience_director.py:165`) lets a
  published def override the mixer policy silently.
- No persistence → the "configured once" principle fails for audio.

## 6. Scene completion root-cause analysis

### Semantics inventory (from `experience_director.py`)

| `completion` value | Behavior |
|---|---|
| `all_cues_done` / absent | waits for ALL cues terminal, incl. `on_event` cues that may never fire and `loop:true` media/audio that never terminate |
| `manual` | **never** evaluates cues — exits only via event transitions, condition transitions, or `timeout_s` |
| `first_cue_done` | documented in package format; not seen in `_eval_transitions` — verify coverage |

Cue blocking set: status in `PENDING|SCHEDULED|DISPATCHED`. A looping
or unfired cue stays live forever → `all_cues_done` unreachable. ONP's
engagement scene correctly chooses `manual` — its cues are `loop:true`
idle media, `audio.loop` ambience, and an `on_event` reaction — but
that forces *every* exit through events/timeout.

### Why 120→15/30s made farewell play — ranked hypotheses

**H1 (strongest): `max_duration_s:300` checked before scene timeout.**
`tick()` order: max-duration → scene timeout → pump
(`experience_director.py:522-533`). If cumulative elapsed crosses
300s during engagement's 120s hold, `experience_aborted` fires first
— the departure transition never runs, or farewell is entered then
aborted within ~a tick. Earlier scenes hitting their own timeouts
(e.g., listen waiting its full window when no speech arrives, since
GIE arm/listen cycles add 45s) makes 300s reachable. At 15/30s
engagement the total stays comfortably under 300 → farewell plays.
*Journal signature*: `experience_aborted: max duration exceeded`, or
farewell entered → `aborted` within ~0.5s.

**H2: `departure` stage-jump fragility.** `timeout_behavior:"departure"`
→ `_goto_stage_scene` returns the **first** scene with
`stage=="departure"` (`:550`). If the live def has a second
departure-staged scene earlier in the array, or farewell's tag was
dropped in editing, the jump lands wrong or → `_finish("aborted")`.
Check deployed `.experiences.json` (requested in the runbook, pending).

**H3: second `presence_lost` during farewell.** Engagement exits early
on `presence_lost → farewell`; if the *live* farewell scene retains a
`presence_lost → recovery` transition (the docs example showed one),
a re-present + re-drop inside the 8s clip → instant skip. Seed rev 3
farewell has only `playback_completed → recovery` — the deployed def
decides.

**H4: b241a1e not deployed on the Pi.** The stale-Stopped race (same-
slot event clobbering `STARTING`) is unverified on hardware — the
trace will show `playback.starting→stopped` + early `cue_completed`
if it persists.

### Structural findings (independent of which hypothesis wins)

- Scene timeout conflates two roles: intentional duration vs safety
  cap. `timeout_behavior` has no "this timeout IS the scene design"
  marker.
- `max_duration_s` is silent — `experience_aborted` at warning level;
  a "skipped farewell" looks identical to a "budget exceeded" abort in
  casual observation.
- `all_cues_done` has no "required subset" or "foreground vs
  background" distinction — looping/ambient cues can never coexist
  with natural completion.
- `departure` is a *stage scan*, not a pointer — name-fragile.
- Required-cue failure falls through to `all_cues_done → next` —
  "required" does not mean "blocks progression" unless `on_failure`
  is set. Surprising semantics, invisible in the Designer.

## 7. Proposed target architecture

**Audio** — Runtime AudioEngine is sole owner of gain/routing/ducking:

- Duck policy gains source awareness: `targets` evaluated per-source;
  a `character_media`-sourced hold/duck exempts `character_media`
  (or: duck_hold carries `except_buses`).
- Mixer state persisted (`.audio.json` alongside `.display.json`),
  restored at boot; `experience.audio_ducking` becomes a *scoped
  override* reverted on experience end, shown with provenance.
- `/playback/volume` becomes a mixer write (`character_media` bus), or
  is deprecated — one writer.
- Audio Lab = persistent config surface; Dashboard shows effective
  volume read-only.

**Scene completion** — explicit policies:

- `completion: "all_required_done"` — terminal when required +
  non-`persistent` cues finish; `persistent: true` cues exempt and
  cancelled at exit.
- `timeout_behavior` gains `role: "design"|"safety"` so a designed
  120s wait is distinguishable from a forgotten cap.
- `departure` resolves by explicit scene id, not stage scan (or
  `_goto_stage_scene` warns on multiple matches).
- `max_duration_s` emits a distinct `experience_budget_exceeded` at
  error level with per-scene elapsed attribution.

**Config provenance** — every runtime-mutable parameter reports
`{value, source: config|persisted|studio|experience|default,
set_at}` in diagnostics/snapshot.

## 8. Recommended Studio UX simplifications

- **Audio Lab** → sole audio configuration surface; add "saved vs
  live" badge + "persist to runtime" + preset auto-apply on boot.
- **Dashboard** → playback controls + *read-only* effective volume;
  drop any live mixer duplication.
- **Designer** → surface per-cue `dialogue` effect honestly ("ducks
  other buses"); flag scenes whose `completion` can never be reached
  (looping-only + `all_cues_done`); show `stage` tag clearly.
- **Display page** → keep as calibration surface; mark which fields
  persist vs session-only.
- **Interaction Lab** → persist config (`.interaction.json`) +
  "differs from saved" indicator.
- **Control Center / Media Library** → keep (now consistent post-
  `a7f9368`).
- One **System State** view: effective config w/ provenance for every
  parameter — the single answer to "what is the mirror doing and
  why."

## 9. Prioritized remediation backlog

| # | Priority | Item | Type |
|---|---|---|---|
| 1 | Critical | Source-aware duck targets — media-sourced holds don't duck `character_media` | defect fix |
| 2 | Critical | Collect + act on Pi evidence for farewell skip (runbook delivered; pending) — verify H1–H4 against journal | investigation |
| 3 | High | Persist audio mixer + interaction config; restore on boot | architecture |
| 4 | High | Single writer for VLC volume; `/playback/volume` → mixer or removed | architecture |
| 5 | High | Scene completion policy: `all_required_done` + `persistent` cue flag; timeout role marker | architecture |
| 6 | High | `experience_aborted` visibility (error level, elapsed attribution); departure→explicit target | defect-adjacent |
| 7 | Medium | Provenance fields in diagnostics/snapshot for every mutable param | observability |
| 8 | Medium | `audio_ducking` deploy override → scoped + reverted + surfaced in Audio Lab | architecture |
| 9 | Medium | `display:` yaml vs `.display.json` precedence documented/enforced | docs+code |
| 10 | Medium | `_sensor_cfg` deploy-time mutation → per-exec scope | defect-adjacent |
| 11 | Medium | `is_done` global tracker → per-cue session anchor (media + audio release paths) | hardening |
| 12 | Low | Audio Lab "saved vs live" diff; ALSA level surfaced in diagnostics readout | UX |
| 13 | Low | Designer validations: unreachable completion, multi-departure stages, dialogue-side-effect hint | UX |
| 14 | Low | `volume:` config key → rename/deprecate in favor of mixer boot state | cleanup |

## 10. Migration & backward compatibility

- `.audio.json` / `.interaction.json`: additive files; absent →
  today's defaults — zero migration.
- Duck fix changes *audible* behavior of `dialogue:true` cues (they
  become loud) — intentional; commissioning must re-verify levels.
- `timeout_behavior`/`departure` handling unchanged in shape; new
  fields optional → old defs still valid.
- `audio_ducking` scoped-override: keep key, change lifetime — must
  not break v0.7 defs that rely on it.
- Publish/deploy boundary, `.experiences.json` schema, and the v0.7.4
  media-engine transition machinery are untouched.

## 11. Regression risks

| Change | Risk | Mitigation |
|---|---|---|
| Duck target fix | dialogue clips now louder than commissioned mix | re-run audio commissioning; tests for duck-of-own-bus |
| Mixer persistence | stale persisted state surprises after long uptime | "reset to defaults" + provenance; boot logs loaded values |
| Volume single-writer | Dashboard slider users lose instant control | keep endpoint, route through mixer (same visible behavior) |
| `persistent` cue flag | existing defs lack it → default must equal current semantics | default `persistent:false` + loops keep current behavior via explicit flag |
| Completion policy | a def relying on `all_cues_done`+loop quirk could exit early | classify: only new policy opts in; old values unchanged |
| `_sensor_cfg` scoping | an experience depending on leaked tuning regresses | note in changelog; ONP is the only commissioned def |

## 12. Proposed acceptance criteria

### Sprint 7B — Correctness (defects + immediate consistency)

1. `dialogue:true` clip in a directed run measures within ±3 dB of the
   same asset via `/playback/play` (VLC `audio_set_volume` value
   asserted in trace + audible on Pi).
2. A `character_media`-sourced duck hold produces 0% duck on
   `character_media`; ducking still applies to ambience/music/sfx.
3. Farewell completes end-to-end in 10 consecutive ONP runs on the Pi
   (per existing acceptance); journal shows no `experience_aborted`
   and `cue_completed f_clip` at ~clip duration.
4. Mixer + interaction config survive runtime restart; Studio shows
   "saved" provenance.
5. Full suite green incl. new duck/completion regression tests;
   v0.7.4 transition/warm-up/bake tests untouched and passing.

### Sprint 7C — Consolidation (architecture + UX)

6. Every mutable parameter reports `value + source + set_at` in
   diagnostics; a Studio page renders effective state.
7. `all_required_done` policy available; ONP engagement scene marked
   correctly; loops cancelled on exit verified in E2E test.
8. `departure` resolves deterministically (explicit id or disambiguated
   stage); multi-match warns.
9. `/playback/volume` routed through mixer (or removed); single
   writer verified by test.
10. Studio diff view: saved preset vs live mixer vs experience
    override, each labeled.
11. Operator can commission ONP start-to-finish touching **only**
    Audio Lab (audio), Display page (geometry), Designer (story),
    Device Manager (hardware) — no second visits to re-apply.
