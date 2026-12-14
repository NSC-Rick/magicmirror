# Experience Authoring — Experience Designer (v0.6.1)

The Experience Designer (Studio → Experiences → open a directed
experience) is the creative authoring surface for the declarative
Experience/Scene/Cue contract. **No JSON editing is required for
normal authoring** — raw parameters stay available under each cue's
"Advanced" section only.

## Layout

| Area | Purpose |
|---|---|
| Header | Name, description, character, enabled/intensity, status + validation badges. Left buttons act on the **draft** (Save / Validate / Rehearse); right buttons act on the **live runtime** (Publish / Launch / Monitor / Rollback) and ask for confirmation. |
| Scene navigator | Ordered scenes with stage, cue count, entry badge, estimated duration and next-scene link. Add / duplicate / reorder (↑↓) / delete. Reordering never rewrites explicit transitions. |
| Scene editor | Name, stage, completion ("move on automatically" vs "wait for event/operator"), next scene, timeout + timeout behavior, plus its cue cards and event transitions. |
| Choreography | Read-only per-subsystem tracks showing sequential vs parallel layout and estimated durations (marked "estimated — not guaranteed"). |
| Rehearsal | Simulated run — never touches hardware. "Rehearse" starts at the selected scene. |

## Authoring a cue

1. Select a scene → **+ Add Cue** (or click a card's **Edit**).
2. Pick an **action** — grouped by Media / Lighting / Audio / Voice /
   Physical / Experience control. Labels are human-readable and derived
   from the runtime contract; unsupported actions cannot appear.
3. Set **Start**: scene entry / delay / after another cue completes /
   on event / condition / scene exit / manual / at timeout.
4. Set **Completion**: accepted (fire-and-forget) / wait until it
   actually finishes / fixed time / wait for event.
5. Fill the action-specific fields (below) and save.

### Media cues

Two selection modes:

- **This specific asset** — pick the exact clip. Opens the asset
  browser: search + character/category/type/availability filters,
  metadata (duration, resolution, sync state), and inline video/image
  preview. Preview is Studio-local — it never plays on the mirror.
- **Let the runtime pick a category** — category + character + pick
  rule (default / in order / random / avoid recent). This is the
  existing `media.play_category` behavior and remains the default for
  character-driven variation.

A cue whose asset is missing or unsynced is flagged on the card and by
validation. *Missing* (a referenced asset that was deleted or never
deployed) is reported distinctly from *never assigned* (the cue has no
`asset_id` at all) — publish refuses either, and deleting a referenced
asset is blocked until its dependents are reassigned; use
**Replace** on the asset card to ship revised content under the same
identity.

### Interaction cues

`interaction.arm` / `interaction.await` open a guest response session
(detection-only, or classifying with a `responses` spec).
`interaction.calibrate` runs an **ambient calibration inside the
experience** — e.g. a magical-awakening ritual: the room is asked for
quiet, the Mirror measures the ambient floor asynchronously
(`seconds` observation window, `timeout_s` bound, `retries`), rejects
speech-contaminated or unstable samples, and preserves the previous
valid calibration if the attempt fails or is cancelled. Terminal
events — `interaction.calibration_completed` /
`_failed` / `_cancelled` — drive scene transitions (confirmation
chime on success, graceful retry/fallback on noise);
`interaction.calibration_progress` can animate a "magic is listening"
indicator. Calibration suspends voice activation for the window and
restores the prior mode afterwards; `arm` cues are refused while a
calibration is running. See
`docs/examples/magical-awakening-calibration.json` for a complete
ritual package.

### Lighting / audio cues

Lighting cues can start from a Lighting Lab preset or be built
manually (zone, effect, color, brightness, fade). Audio cues take an
audio asset (browser), clip name or sound group, a labeled bus,
volume, fades, loop and the dialogue ducking flag. Selecting or
editing a cue never activates hardware — hardware tests live in
Lighting/Audio Lab or explicit runtime actions.

### Sequential & parallel choreography

- **Sequential**: set a cue's Start to *"After another cue completes"*
  and pick the predecessor. With Completion = "wait until it actually
  finishes" the chain waits for real playback completion, not an
  estimated duration.
- **Parallel**: give cues the same start condition — e.g. video +
  lighting + audio all "on scene entry" dispatch together.
- Conflicts are caught by validation: circular dependencies
  are errors; two cues requesting the playback surface at the same
  moment warn — the runtime serializes them safely; unordered multi-display-cue scenes and
  timeouts shorter than known required durations are warnings.

## Operation North Pole walkthrough

Manifestation scene, the sprint's acceptance case:

1. Open **Operation North Pole** → select the **Manifestation** scene.
2. **+ Add Cue** → action **Play specific video or image**.
3. Character is prefilled (Santa). Click **Browse & preview…**.
4. Filter by category `manifestation`; hover a tile to preview.
5. Select the clip → **Use this asset**. Set Completion to
   *"Wait until it actually finishes"*. Save.
6. **+ Add Cue** → second video. Start: *"After another cue
   completes"* → the first cue. Save.
7. **+ Add Cue** → **Start lighting effect** (or a preset) → golden
   breathing on `perimeter`; Start = scene entry → runs in parallel
   with the first video.
8. **+ Add Cue** → **Play audio asset** → magic chime on
   *Sound Effects*; Start = scene entry.
9. Check the Choreography card — media lane shows two sequential bars;
   lighting and audio lanes overlap the first.
10. **Validate** — no errors expected.
11. **Rehearse** — starts the scene on simulated subsystems; step
    time forward (+2s/+10s) and watch cue completions in the log.
12. **Save**, then **Publish** (confirmed) — versioned deploy through
    the existing safeguards.

Existing drafts (including ONP) load unchanged: unknown/legacy cue
parameters are preserved verbatim, and the new validation only flags
real conflicts.

## Validation reference

Blocking errors prevent publish; warnings are advisory:

- *error* — circular "after cue completes" chains; simultaneous
  display-surface requests; `on_cue` to a deleted cue; missing
  to_scene / assets / capabilities (existing rules).
- *warning* — multiple display cues without explicit ordering;
  required playback completing on acknowledgment; scene timeout
  shorter than known required durations; unreachable scenes.
