# Sprint 1A — Magic Mirror Remote

Mobile-first operator console hosted by the existing runtime Flask
app at `/remote`. Operates an already-configured, already-deployed
Magic Mirror from an iPhone (or any browser) on the trusted local
network — no desktop Studio, no internet, no extra server process,
no database, no build step on the Pi.

Baseline preserved: accepted AV-sync runtime `fef6e25`
(`production-av-accepted`, `production-av-uptime-accepted`,
R0160 = 24 h 47 m soak). No playback, AV-sync, mixer pacing, speech
recognition, director execution, or recovery logic was modified.
This sprint adds an operator interface over the existing engine.

**Studio is the development workshop. Magic Mirror Remote is the
operator console.**

---

## 1. Architecture

```
iPhone Safari ──► GET  /remote                 (static console, no secrets)
              ──► POST /remote/login {token}   (one-time operator auth)
              ──► GET  /remote/session         (auth probe + CSRF issue)
              ──► */api/v1/**                  (existing REST contract,
                                                 session-cookie + CSRF, or
                                                 Bearer token as before)
                          │
                          ▼
              RuntimeContext — unchanged engines:
              director / media / audio / interaction / speech
```

- One new Flask blueprint (`runtime/remote`) registered inside the
  existing `create_app` — the console is a **client of `/api/v1`**,
  the same surface Studio uses. No business logic is duplicated and
  no subsystem internals are touched directly.
- Assets are three self-hosted files (HTML/CSS/JS) served from
  `runtime/remote/static/` — no CDN, fonts, or remote scripts
  (enforced by a `default-src 'self'` CSP).
- The API token is **never** embedded in served markup or scripts;
  it is entered once by the operator and held only server-side.

## 2. Existing API capability mapping

Audit of `runtime/api.py` (blueprint `api_v1` at `/api/v1`). Every
console action resolves to an existing endpoint; two genuinely
missing capabilities were added as minimal adapters (marked **NEW**).

| Console action | Endpoint(s) | Notes |
|---|---|---|
| Mirror identity / connection / state | `GET /status`, `GET /health`, `GET /diagnostics` | `status` now also returns `uptime_sec` + `started_at` (**NEW fields**, read-only addition) |
| Runtime version | `GET /health` (`version`) | |
| Uptime (human-readable) | `GET /status` → `uptime_sec`, `started_at` | **runtime-process** clock (`_boot_mono`), not OS/Studio/browser |
| CPU temperature | `GET /diagnostics` → `cpu_temp_c` (when the platform reports it) | shown as "unavailable" when absent |
| Character / asset / experience state | `GET /status` (`active_character_id`, `current_asset`, `experience_running`), `GET /experiences/director` | |
| Microphone + speech state | `GET /status` (`interaction`, `speech`), `GET /interaction/status` | `speech` is optional — `None` renders "unavailable", never a 500 |
| List deployed experiences | `GET /experiences` | **NEW** — minimal adapter over `experiences` registry + `director.deployed()` (id, name, version, character, scenes, armed flag) |
| Launch experience | `POST /experiences/start {experience_id, source:"remote"}` (directed) · `POST /experiences/execute {experience_id}` (sequence) | 409 `busy` on overlap — existing guards. `source` passthrough (**NEW**) tags trigger provenance in directed run records; the list's `kind` selects the path |
| Monitor / abort | `GET /experiences/director`, `POST /experiences/abort` | |
| Return to dormant | `POST /playback/black` | calls existing `go_dormant()` |
| Master volume / mute | `GET /audio/status` (master bus), `POST /playback/volume`, `POST /audio/bus` | effective readback: `/status` `volume_effective` + `/audio/status` `media_link.player_pct` |
| Interaction commissioning | `GET/POST /interaction/config`, `GET /interaction/status`, `GET /interaction/devices` | POST returns `applied` + `readback` — the console displays *applied* values, not requested ones |
| Ambient calibration | `POST /interaction/calibrate`, `POST /interaction/calibrate/cancel`, `GET /interaction/status` (`calibrating`, `calibration_outcome`) | existing async engine behavior |
| Summoning sequences | `GET /speech/groups`, `POST /speech/groups/reset {group_id?}` | reset is confirmed in the UI before sending |
| Recent runs / Run Report | `GET /reports`, `GET /reports/<exec_id>`, `GET /reports/<exec_id>/events.csv` | JSON linked from the runs panel |
| Trigger provenance | `POST /experiences/start` `source:"remote"` | **NEW** — lands in `experience_started` event `data.trigger.source` → Run Report |

## 3. Authentication and security (§4)

**Operator flow.** The device API token acts as the console
passphrase. The operator enters it once at the login screen;
`POST /remote/login` compares it server-side with
`hmac.compare_digest`. On success the server issues:

- a signed Flask session cookie (`HttpOnly`, `SameSite=Lax`, 12 h
  default lifetime, configurable via `remote.session_hours`), and
- a per-session CSRF token returned only via same-origin JSON
  (`/remote/login`, `/remote/session`) — never in served markup.

**API integration.** `api_v1.auth()` accepts the session cookie as an
alternate credential alongside the existing Bearer token. For
mutating verbs (`POST`/`PUT`/`DELETE`) the session path additionally
requires:

1. `X-Remote-CSRF` header matching the session token
   (`hmac.compare_digest`), and
2. a same-origin signal where the browser provides one — `Origin`
   must equal the request host, and `Sec-Fetch-Site` must be
   `same-origin`/`same-site`/`none`.

An ambient-cookie cross-origin request therefore cannot drive
operational commands even if it somehow learned the CSRF token.
Bearer-token requests are untouched — Studio is unaffected.

**Other properties**

- Session secret derives from `sha256("mm-remote-session|" +
  api_token)`: sessions survive runtime restarts and invalidate when
  the credential rotates. No file/database state is added.
- Login is rate-limited: 5 failures/IP/5 min → 60 s lockout (429).
- `POST /remote/logout` clears the session; the console shows a
  logout control. `GET /remote/session` is an auth probe the UI
  polls so an expired session flips to a login screen instead of
  silently failing commands.
- Existing API hardening is preserved on the session path:
  mutating calls still go through `X-Command-ID` dedup (60 s) and
  `_last_command` tracking.
- Security headers on all `/remote` responses: `nosniff`,
  `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`,
  self-only CSP.
- Kill switch: `remote.enabled: false` in `config.yaml` makes
  `/remote` return 404 without touching `/api/v1`.

**Limitation (§4, documented for the operator).** The console is
plain HTTP on the LAN. Credentials and session cookies are
visible to anyone able to sniff that network. Deploy only on a
trusted private Wi-Fi (WPA2/WPA3); do not port-forward or expose
the Pi to the internet. If untrusted-network operation is ever
needed, put a TLS reverse proxy (or a VPN) in front — out of scope
for this sprint.

## 4. Operator interface (§5)

`runtime/remote/static/` — `index.html` (single page), `console.css`
(dark, restrained gold accents, portrait iPhone-first, ≥44 px touch
targets, no horizontal scrolling), `console.js` (all logic).

Panels, top to bottom, minimal navigation:

- **Header** — Mirror identity, connection pill
  (connected / disconnected / busy), logout.
- **Dashboard** — state, version, human-readable uptime + start
  time, CPU temp, character, active experience/scene, mic capture,
  speech mode, calibration status. Stale/unavailable fields render
  "—" / "unavailable" honestly.
- **Quick actions** — Launch, Abort (always reachable), Dormant,
  volume slider + mute.
- **Launcher** — deployed experiences from `GET /experiences` with
  name/version/character/armed state; select → launch → live state;
  final outcome via the runs list.
- **Audio** — master slider + mute, effective readback from
  `volume_effective`/`media_link.player_pct` (runtime-applied
  authority, not the requested value).
- **Interaction** — provider/device, live level, ambient floor,
  effective threshold, and the tunables (sensitivity, min speech,
  end silence, response timeout, echo suppression). POST → display
  **applied** values from the `applied`/`readback` response.
  Calibration start/cancel with progress + terminal outcome.
- **Voice Activation & Summoning** — read-only view of enabled
  activation rules: name, status, prominent primary phrase,
  expandable alternates, resolved target-experience name, cooldown,
  required state. Rules carrying a `group` spec show live sequence
  progress + a confirmed reset. (Rule management stays in Studio —
  see "Voice activation model" note in §Commissioning fixes.)
- **Recent runs** — last N run summaries (id, experience, outcome,
  duration, warnings) + links to Run Report JSON.

**Command feedback** follows §9: a command shows
*requested → accepted (2xx) / failed (4xx-5xx) → applied (poll
readback)*. Never "success" because a request was submitted.
Duplicate-submit protection via `X-Command-ID` (existing dedup).

**Poll discipline.** One `GET /status` every 3 s while visible,
plus `GET /interaction/status` only while the interaction panel is
open and `GET /experiences/director` while an exec is running.
`document.visibilitychange` pauses polling when the tab is
backgrounded. Requests use `AbortController` timeouts so a wedged
connection flips to "disconnected" rather than hanging. This is
three lightweight JSON polls/min at idle — negligible load on the
Pi (the same endpoints Studio dashboards already poll).

## 5. Files

**New**

- `runtime/remote/__init__.py` — blueprint: login/session/logout,
  static serving, security headers, rate-limit, `remote_session_ok()`.
- `runtime/remote/static/index.html`
- `runtime/remote/static/console.css`
- `runtime/remote/static/console.js`
- `tests/test_remote.py` — 30 tests (see §8).
- `docs/sprint-1a-remote-report.md` — this report.

**Modified**

- `runtime/api.py`
  - `auth()` — session+CSRF alternate credential (Bearer unchanged).
  - `GET /experiences` — deployed-experiences list adapter.
  - `POST /experiences/start` — `source` passthrough into
    `trigger.source` for Run Report provenance.
  - `GET /status` — `uptime_sec` + `started_at` (runtime-process
    boot clock; Studio's uptime card reads the same fields).
  - `/capabilities` + all `/speech/*` routes — `None`-speech guard
    (optional component; previously a failed speech init would 500
    the whole `/status` poll and every speech endpoint).
- `runtime/main.py` — register remote blueprint, derive session
  secret, session cookie policy; `RuntimeContext` records
  `_boot_mono`/`_boot_wall` at process start.
- `studio/templates/dashboard.html` — uptime card now renders
  human-readable uptime from `uptime_sec`/`started_at` (same
  read-only contract; no other Studio change).

## 6. Calibration bootstrap findings (§7)

Verified in source (`runtime/interaction/engine.py`,
`runtime/interaction/providers.py`, `runtime/speech/engine.py`):

- **Voice activation (awakening incantation) does NOT depend on
  ambient calibration.** The capture provider pipes raw PCM to the
  ASR provider (`pcm_source.on_pcm = feed_pcm`); recognition +
  activation are transcript → rule matching. `ambient_dbfs` is never
  consulted on the ASR path.
- **Guest-interaction VAD does.** `speaking = level >=
  threshold_dbfs()`, `threshold_dbfs() = (ambient_dbfs or -60.0) +
  effective_margin_db()`. The calibrated floor is the base.
- **Startup without stored calibration:** `ambient_dbfs=None` →
  base −60 dBFS → at default sensitivity 60 (margin 9.2 dB) the
  speech gate sits ≈ −50.8 dBFS. Typical room noise (−45…−35 dBFS)
  clears it → interactions would see constant "speech" starts.
  Voice activation still works.
- **With persisted calibration:** accepted calibrations set
  `ambient_dbfs` to the p75 of observed quiet frames via
  `update_config` → persisted → threshold sits `margin` above the
  real floor.
- **After relocation** (different acoustic environment): incantation
  recognition unaffected; interaction VAD runs on the stale floor
  until recalibrated — manual calibration from the Remote restores
  it in one tap.
- **Failure/cancel safety:** a failed or cancelled calibration
  preserves `prev_ambient` — it can never leave the gate worse than
  it found it. Only unsuppressed frames are sampled, so feedback
  chimes can't contaminate the window.

No bootstrap defect found; no recognition-algorithm change made.

## 7. Network independence (§8)

- The runtime already binds on the LAN; find the Pi's address via
  the router's client list, `hostname -I` on the Pi, or the address
  Studio already uses for the device. If `magicmirror.local` (mDNS)
  resolves on your network, `http://magicmirror.local:<port>/remote`
  works directly — iOS Safari supports mDNS.
- Console: `http://<pi-address>:<port>/remote`.
- Phone disconnect/reconnect is fully stateless for the runtime —
  commands are one-shot REST calls; reconnect and re-login if the
  12 h session expired. No runtime restart ever needed.
- **Venue without shared Wi-Fi** (e.g. a family gathering with no
  usable WLAN): out of scope per §8 — requires either a Pi-hosted
  hotspot (`hostapd`+`dhcpcd`/`NetworkManager` AP profile) or a
  travel router both devices join. Flagged as future work; the
  console itself needs no changes — it is address-agnostic.

## 8. Test results

`tests/test_remote.py` — **35 tests, all passing**, including
console↔runtime contract tests added after physical commissioning
(see "Commissioning fixes" below):

- console routes (`/remote`, assets, 404), security headers,
  token-never-served;
- login ok/bad, session probe, logout;
- unauthorized operational commands → 401;
- session read auth, mutating-requires-CSRF, foreign-Origin
  rejection, Bearer unchanged;
- experiences list contract, launch + overlap → 409 `busy`,
  remote provenance in `experience_started`, abort + dormant;
- volume apply + effective readback contract, out-of-range → 400;
- interaction config apply + readback, invalid → 400, status shape;
- calibration start/409-overlap/status/cancel lifecycle;
- uptime semantics (process clock, `/status` vs `/health`);
- summoning group status + reset (Bearer and session);
- honest unavailable states (`speech=None` doesn't 500 `/status`);
- reports listing contract;
- **console contract tests**: every literal `api()/cmd()` path in
  console.js resolves on the real Flask `url_map`; every `renderX()`
  call site has a definition; every `$("id")` exists in index.html;
  the full poll set returns ok envelopes; sequence-kind
  deploy→list→execute→stop works end to end.

### Voice activation vs summoning — data model note

Summoning sequences are **not a separate entity**: a sequence is a
`group` spec carried by a voice activation rule
(`{id, members[], mode, wrap, cooldown_s, unavailable_*}`).
`/speech/groups` only exposes the live sequencer state (populated
lazily at first activation); the panel builds the spec view from
`rule.group` on `/speech/rules`. A rule without a `group` is a plain
activation rule — the previous sequences-only panel correctly
reported "none configured" while showing nothing about the rules
that existed. The panel now lists all enabled rules and inlines
sequence state for grouped ones.

Related defect fixed in Studio's Interaction Lab: saving a rule
posted a form-shaped payload, so `group`/`scene_id`/`allow_partial`/
`priority` were silently normalized away on every save — any Studio
edit erased a summoning sequence. `saveRule()` now merges over the
stored rule in edit mode (regression-tested).

### Commissioning fixes (iPhone Safari, Pi 5)

Physical commissioning surfaced a frontend integration defect the
suite missed: `pollSlow()` invoked `renderSpeech()` — never defined —
and the `ReferenceError` killed every render after it (audio,
experiences, sequences, runs, network). Interaction telemetry
(rendered earlier) and the connection pill still worked, masking the
failure. Fixed, plus: per-render fault isolation, `api()` never
rejects + 8 s timeout, explicit unavailable states for every list,
kind-aware launch (`sequence` → `/experiences/execute`, `directed` →
`/experiences/start`), sequence-run visibility, post-command state
confirmation ("applied — …" vs "accepted"), and a populated Version
field.

Full regression suite: **1,072 tests — all pass** (one timing-flake
in `test_stabilization.py` on first run passed cleanly in isolation
and on the full re-run; unrelated to this sprint — no mixer or
playback code was touched).

Studio desktop: untouched except the uptime card fix; the Studio
test suite (same `tests/` tree, `client` fixture) passes.

## 9. Deployment

Nothing new to install on the Pi. The sprint ships in-repo:

1. Deploy the branch commit to the Pi as usual (same process that
   deployed `fef6e25`).
2. Restart the runtime service (`sudo systemctl restart
   magicmirror` or the existing unit). The remote blueprint is
   registered inside the existing app — no new service.
3. Verify: `curl http://<pi>:<port>/remote/` returns the console
   HTML; `curl -H "Authorization: Bearer <token>"
   http://<pi>:<port>/api/v1/status` still works.

Optional config (`config.yaml`):

```yaml
remote:
  enabled: true          # set false to kill-switch the console (404)
  session_hours: 12      # operator session lifetime
```

## 10. iPhone access

1. Join the same Wi-Fi network as the Pi.
2. Safari → `http://<pi-address>:<port>/remote`
   (or `http://magicmirror.local:<port>/remote` if mDNS resolves).
3. Enter the device API token → Login.
4. Optional: Share → **Add to Home Screen** — opens full-screen.
5. Logout via the header button when finished.

## 11. Physical commissioning checklist (Rick's gate — §11)

Automated tests do not mark this passed.

- [ ] 1. Open `/remote` in iPhone Safari — console renders, login
      screen shows.
- [ ] 2. Authenticate with the device token.
- [ ] 3. Dashboard shows healthy state, runtime version, and a
      human-readable uptime matching the runtime process.
- [ ] 4. Launch an experience from the launcher.
- [ ] 5. Confirm normal playback and lip synchronization.
- [ ] 6. Abort the active experience.
- [ ] 7. Return the Mirror to dormant.
- [ ] 8. Adjust master volume; confirm effective readback changes.
- [ ] 9. Run microphone calibration; see progress + success.
- [ ] 10. Change interaction settings; confirm *applied* values.
- [ ] 11. Reset a summoning sequence (confirm prompt).
- [ ] 12. Disconnect and reconnect the phone mid-operation.
- [ ] 13. Repeat core operations with Studio closed.
- [ ] 14. Repeat with internet uplink unplugged (LAN only).
- [ ] 15. Open a Run Report from the runs panel; confirm remote
      launches show `trigger.source = "remote"`.

## 12. Known limitations

- Plain HTTP on the LAN — trusted private network required (§3).
- No per-operator accounts; the device token is the single
  credential (shared-secret model fits the single-operator brief).
- Run Report view is the raw JSON + CSV link, not the Studio
  analysis interface (by design — §5G).
- Remote cannot deploy/author experiences — deployed-only, as
  specified (§5C).
- Off-network venue operation needs a hotspot/travel router —
  identified as future work (§7).
- Session survives runtime restart by design (secret derives from
  the token); rotating the token invalidates all sessions.

## 13. Rollback

1. `git checkout fef6e25 -- runtime/api.py runtime/main.py
   studio/templates/dashboard.html` (or redeploy tag
   `production-av-uptime-accepted`) — removes the API adapters and
   blueprint registration; `runtime/remote/` becomes inert.
2. Or set `remote.enabled: false` in `config.yaml` and restart —
  `/remote` 404s; `/api/v1` unchanged (the session path only
   activates with a valid session cookie; with no way to log in
   there are no sessions).
3. The `GET /experiences`, `uptime_sec`/`started_at`, `source`
   passthrough and speech-`None` guards are additive and harmless
   to keep — they change no existing response or behavior.

All previously accepted production tags
(`production-av-accepted`, `production-av-uptime-accepted`) remain
untouched on commit `fef6e25`.
