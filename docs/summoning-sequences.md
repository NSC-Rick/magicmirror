# Summoning Sequences — Completion Report

Christmas Release — final planned feature before the production freeze.

A voice activation rule may now target a **Summoning Sequence**: an
ordered arc of experiences where each successful summon launches the
next encounter. One summon = one experience; nothing auto-chains.

---

## 1. Architecture audit findings

Pre-existing infrastructure discovered (and reused):

- **`runtime/speech/sequencer.py`** — `ExperienceSequencer`: ordered/
  controlled-random member selection, completion history, per-group
  cooldowns, in-flight (pending) guard, honest failure semantics,
  theatrical "unavailable" experience, snapshot/restore persistence.
- **Rule `group` spec** — the only pre-existing sequence model: an
  *inline* spec embedded in a rule (`{id, members[], mode, wrap,
  cooldown_s, unavailable_*}`). No name/description/enabled/terminal/
  end-of-sequence cooldown — and no standalone entity a rule could
  reference. The shipped `santa-summoning` default rule carries no
  group at all.
- **`/speech/groups` + `/speech/groups/reset`** — live group state and
  operator reset.
- **Engine feedback path** — `handle_exec_event` resolves pending
  selections on `experience_completed|aborted|faulted` events.
- **Run reporting** — `voice_activation` records spawn automatically
  from `speech.activation.matched/rejected` events; `trigger`
  `{kind, source}` rides `experience_started`.
- **Studio** — rules CRUD proxy chain (route → adapter →
  `device_client`/`simulator` → runtime `/speech/*`).
- **Remote** — Voice Activation & Summoning panel (Sprint 1A) already
  displayed rules and inline group progress.
- **`runtime/sequence_engine.py`** — unrelated: executes Studio
  step-list "experiences" (the `/experiences/execute` path). Not a
  summoning mechanism; untouched.

Why the Remote previously showed "no sequences configured": every
deployed rule was a plain experience rule — no `group` specs existed,
and `/speech/groups` is lazily populated on first selection.

Gap addressed by this feature: sequences as first-class configuration
entities, referenced by rules, managed in Studio, displayed on Remote.

## 2. Infrastructure reused

ExperienceSequencer (selection/history/cooldowns/pending/persist),
rule matching + per-rule cooldowns + inhibition gates, director start
path (`_speech_activation` → `director.start`), exec-terminal event
feed, `.speech.json` persist blob, groups reset, report spawner,
Studio proxy chain, Remote poll/render patterns.

## 3. Implementation summary

A **sequence** is a first-class entity validated by
`validate_sequence()` and stored on the runtime inside `.speech.json`
(alongside rules, config, group state). At activation time the engine
translates the sequence into the legacy group-dict shape
(`sequence_to_group`) and hands it to the unchanged sequencer — so
selection, history, in-flight and cooldown semantics are shared with
legacy inline-group rules, which keep working unmodified.

New sequencer behavior: an **end-of-sequence (EOS) cooldown** opens
when the final member completes (terminal experience, or last regular
member when no terminal is configured). During EOS every summon is
rejected `sequence_end_of_sequence_cooldown`; when it expires the
progression deterministically resets to the first member — nothing
auto-plays. EOS replaces the inter-summon cooldown on the final member
(the two never stack). EOS survives restarts (persisted `eos_until`).

## 4. Files added / modified

**Added**
- `runtime/speech/sequencer.py` — `SEQUENCE_DEFAULTS`,
  `validate_sequence(s)`, `sequence_effective_members`,
  `sequence_to_group`; EOS window + spec/revision caching in
  `select()`/`note_terminal()`; `eos_until`+`revision` in
  snapshot/restore/status; corruption-tolerant `restore()`.
- `tests/test_summoning_sequences.py` — 58 tests.
- `docs/summoning-sequences.md` — this report.

**Modified**
- `runtime/speech/rules.py` — `target_type` (`experience`/`sequence`)
  + `sequence_id` on rules; `experience_id` required unless a sequence
  is targeted (all other validation unchanged).
- `runtime/speech/engine.py` — sequences store + CRUD
  (`sequences`, `set_sequences`, `upsert_sequence` with auto revision
  bump, `delete_sequence` with referenced-guard), `_evaluate` sequence
  resolution (`sequence_missing`/`sequence_disabled` rejections),
  sequence metadata in activation ctx + events, `_group_cfg` sequence
  lookup, EOS-aware `handle_exec_event`, `reset_group_history`
  in-flight guard, `sequences` in persist payload, `sequence_errors`
  in status.
- `runtime/api.py` — `GET/PUT/POST /speech/sequences`,
  `DELETE /speech/sequences/<sid>` (409 when referenced),
  `POST /speech/sequences/reset` (409 while a run is in flight);
  `/speech/groups/reset` now returns the same 409 guard.
- `runtime/main.py` — saved sequences restored at boot; sequence
  metadata + theatrical flag carried into the run-report trigger.
- `runtime/reporting.py` — `trigger.sequence`/`trigger.theatrical`
  preserved on execution records.
- `studio/services/device_client.py`, `studio/services/simulator.py` —
  sequence proxy methods.
- `studio/routes/interaction.py` — `/api/speech/sequences*` proxies.
- `studio/templates/interaction.html` — Summoning Sequences management
  card; rule form Target Type selector.
- `runtime/remote/static/{index.html,console.js,console.css}` —
  Summoning Sequences section + standalone Voice Activation Rules
  section.
- `tests/test_remote.py` — `/speech/sequences` added to the
  polled-endpoint contract test.
- `CHANGELOG.md`.

## 5. Data model and persistence

```json
{
  "id": "north-pole",                // unique
  "name": "Operation North Pole",
  "description": "…",
  "enabled": true,
  "selection": "ordered",            // only 'ordered' — declared now so
                                     // future strategies need no migration
  "members": ["exp-a", "exp-b"],     // ordered experience ids
  "terminal_experience_id": "exp-t", // optional final encounter
  "inter_summon_cooldown_s": 20,     // after ANY completed member
  "end_of_sequence_cooldown_s": 1800,// after the final member; expiry
                                     // resets to the first member
  "max_failures": 2,                 // consecutive failures before the
                                     // member is recorded 'failed' and
                                     // honestly skipped
  "revision": 1                      // auto-bumps on any spec change
}
```

Runtime state per sequence (persisted in `.speech.json` → `groups`):
history (exp_id/exec_id/outcome/timestamp), fail_counts, inter-summon
`cooldown_until`, `eos_until`, spec `revision` at last select.
**Pending/in-flight state is intentionally NOT persisted** — an
interrupted run never counts as completed and never auto-replays.

Deterministic definition-change semantics: history stores completed
experience ids, so reordering members can never replay a completed
encounter; removed members leave harmless history entries; added
members simply become eligible.

Persistence failures: `persist_cb` is already exception-swallowing;
state corruption degrades per-field to defaults (tested).

## 6. API additions and changes

| Endpoint | Purpose |
|---|---|
| `GET /api/v1/speech/sequences` | specs + live `state` (position, length, last/next, pending, cooldowns, status, revision) + `referenced_by` rule ids |
| `PUT /api/v1/speech/sequences` | replace all (`{sequences:[]}`) |
| `POST /api/v1/speech/sequences` | upsert one (`{sequence:{}}`) — auto revision bump |
| `DELETE /api/v1/speech/sequences/<sid>` | 404 unknown / 409 referenced |
| `POST /api/v1/speech/sequences/reset` | reset progression+cooldowns; 409 `run_active` while a sequence exec is in flight |
| `POST /api/v1/speech/groups/reset` | unchanged semantics; now also 409s while a run is in flight |

Studio proxies mirror these under `/interaction/api/speech/sequences*`.
Auth unchanged (bearer token / remote session+CSRF).

## 7. Backward compatibility

- Existing standalone experience rules: unchanged — `target_type`
  defaults to `experience`; validation identical.
- Legacy inline `group` rules: identical selection semantics (EOS
  applies only when `eos_cooldown_s` is declared, which legacy specs
  never set).
- `.speech.json` files written before this release load cleanly
  (`sequences` absent → empty store).
- No changes to speech recognition, VAD, Vosk, fuzzy matching,
  playback, audio, transitions, or scene behavior.
- Rejected sequence activations reuse the existing bounded
  voice-activation journal/report records — no experience runs.

## 8. Automated test results

- `tests/test_summoning_sequences.py` — **58 tests**, all passing:
  validation, rule association, ordered progression, one-experience-
  per-summon, abort/fault retention, max-failure skip, failed-start
  retention, in-flight + duplicate + late-event protection, sequence
  independence, missing/disabled sequence rejection, inter-summon +
  EOS cooldowns (no stacking, no re-arm), terminal flag, auto-reset
  after EOS, manual reset (+in-flight refusal), restart persistence,
  EOS-survives-restart, interrupted-run recovery, corrupted-snapshot
  tolerance, revision bumps, reorder determinism, API CRUD/409/401/
  validation, persist-file content, report trigger, event evidence,
  legacy group compat, standalone-rule isolation.
- `tests/test_speech.py` (97), `tests/test_remote.py` (36),
  `tests/test_voice_rule_edit.py` (10) — all passing.
- Full suite: see final run in commit message thread — green except
  the known environmental `test_stabilization.py` timing flakes,
  which pass in isolation (no playback/mixer code touched).

## 9. Known limitations

- Sequence members must be **directed** experiences (deployed
  definitions via `/experiences/definition`). Classic step-list
  "sequence" experiences don't run through the director — the launch
  is rejected (`not_found`/`busy`) and the member simply stays next.
  All Christmas encounter packages are directed.
- `max_failures` is configurable in the data model but not exposed in
  Studio UI (default 2; a broken member is recorded `failed` and
  skipped — the arc can never wedge).
- A sequence member experience id that isn't deployed produces a
  failed run each attempt (recorded honestly; `max_failures`
  eventually skips it). Studio flags unpublished/unknown ids in the
  sequence list — validate before enabling.
- `runtime/sequence_engine.py` (step-list executor) remains a
  separate, older concept — renaming it is out of scope.

## 10. Raspberry Pi deployment

```bash
cd ~/magicmirror
git pull
sudo systemctl restart magicmirror-runtime
# verify:
curl -H "Authorization: Bearer <token>" \
  http://localhost:8080/api/v1/speech/sequences
```

No new dependencies, no migrations. `.speech.json` gains a `sequences`
key on first write.

## 11. Studio deployment

Studio ships in the same repo — the new card appears on
**Interaction → Voice activation**. Pull + restart the Studio service
(`sudo systemctl restart magicmirror-studio` if it runs as a service;
otherwise restart your Studio process).

## 12. Rollback

```bash
# soft — disable each sequence in Studio (no config removal needed);
# rules then reject summons with sequence_disabled.
# hard — return to the pre-feature commit:
cd ~/magicmirror && git checkout production-av-uptime-accepted
sudo systemctl restart magicmirror-runtime
```

Rollback safety: sequence rules' extra fields (`sequence_id`,
`target_type`) are ignored by the old validator, which only requires
`experience_id` — a sequence-targeted rule would then fail validation
(`experience_id` absent) and simply not arm. Standalone rules are
unaffected.

## 13. Commissioning — Christmas experiences

Reference only — **nothing is hardcoded**; create via operator action:

1. Studio → **Interaction** → Summoning sequences → Add:
   - Name `Operation North Pole`, ID `north-pole`
   - Members (in order): `Nice List Check`,
     `Santa's Workshop`, `The Elves' Council`
   - Terminal experience: `The Rudolph Incident`
   - Inter-summon cooldown `20` s, end-of-sequence `1800` s
   - Enabled ✓ → **Save sequence**
2. Studio → Voice activation rules → edit (or add) the summoning rule:
   - Primary phrase `mirror mirror shining bright bring us santa
     claus tonight`, alternates as desired, required state `dormant`
   - **Target type: Summoning Sequence** → `Operation North Pole`
   - Save. `The Mirror Awakening` rule stays a separate Experience
     rule — it does not touch the sequence.
3. Remote (`http://<pi>:8080/remote`): the sequence card shows name,
   the exact phrases to speak, progress dots, next encounter.
4. Summon #1 → Nice List Check. After each run completes, wait out
   the inter-summon cooldown and summon again. Summon #4 → Rudolph
   (terminal). Further summons report the end-of-sequence cooldown;
   after it expires the arc restarts at Nice List Check.
5. Verify a run report (`/remote` → Recent Runs → report link or
   Studio): `trigger.kind=voice_activation`,
   `trigger.sequence={id,name,revision,position,length,terminal}`.
6. Negative checks: abort a run → next summon repeats the same
   member; say the phrase during a run → nothing happens; Reset on
   the Remote/Studio returns progression to the start with no
   playback.
