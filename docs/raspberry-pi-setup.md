# Raspberry Pi Setup & Commissioning

Target: **Raspberry Pi 3** (development), **Raspberry Pi 5 8 GB**
(production). Raspberry Pi OS with Desktop — validated against
**Trixie** (Wayland + XWayland, VLC 3.0.24). HDMI display, LAN.

## 1. Prepare the OS

1. Flash **Raspberry Pi OS with Desktop** via Imager (64-bit on Pi 5).
2. Boot, complete first-run setup, **enable desktop autologin**, connect
   to the LAN (WiFi or Ethernet).
3. Note the Pi's IP: `hostname -I`

## 2. Install the runtime

```bash
git clone https://github.com/NSC-Rick/magicmirror.git ~/magicmirror
cd ~/magicmirror
git checkout v0.2.0        # or main
bash deployment/raspberry-pi/install.sh
```

The installer:
- Installs `python3-venv`, `vlc`, `libvlc-dev`, `unclutter`, plus
  screenshot helpers (`grim`/`scrot`/`ffmpeg` where available)
- Creates `runtime/venv`, installs Python deps (incl. `python-vlc`)
- Creates `~/magicmirror-data/{media,logs}`
- Writes `runtime/config.yaml` with a **generated API token** — copy it; it
  goes into Studio → Device Manager for this device
- Optionally installs the `magicmirror-runtime` systemd service

## 3. Configure

Edit `~/magicmirror/runtime/config.yaml`:

```yaml
device_id: mirror-01
api_token: "<the generated token>"
port: 8080
orientation: portrait       # match OS display rotation
player: auto                # libvlc preferred, cvlc fallback
display_env:
  DISPLAY: ":0"             # XWayland — used by VLC + screenshots
  XDG_RUNTIME_DIR: "/run/user/1000"
screenshot_enabled: true
display:
  scaling_mode: fit         # fit | fill | stretch
  scale_percent: 100        # 50–150
  offset_x: 0               # ±display-width px (dynamic limit)
  offset_y: 0               # ±display-height px
  fullscreen: true
  hide_cursor: true
  background_color: "#000000"
  transition: direct_cut    # direct_cut | matched_frame | fade_black
esp32:
  enabled: false            # true loads the simulated coprocessor
```

- **Portrait displays:** rotate via *Screen Configuration* (Wayfire/
  `wlr-randr` on Wayland) at OS level. The runtime scales and positions
  within the rotated resolution — it does not rotate media itself, so
  there is no double rotation. On the dev Pi 3 the rotated resolution is
  600×1024; a 720×1280 asset displays at 576×1024 centered on black.
- **Wayland:** Trixie runs Wayfire; VLC renders through XWayland with
  `DISPLAY=:0`. The systemd unit exports `DISPLAY`, `WAYLAND_DISPLAY` and
  `XDG_RUNTIME_DIR` — see §6.

## 4. Test manually first

```bash
~/magicmirror/runtime/venv/bin/python -m runtime.main
curl -H "Authorization: Bearer <token>" http://localhost:8080/api/v1/health
```

Then from Studio → Device Manager → Add Device (mode `live`, host = Pi IP,
port 8080, token from step 2) → **Test**.

## 5. Audio & display checks

```bash
speaker-test -t sine -f 440 -c 2 -l 1     # audio routing
aplay -l                                  # list outputs (HDMI vs jack)
```

- Reference standalone playback command (validated on the dev Pi 3):
  `DISPLAY=:0 cvlc --fullscreen --autoscale --no-video-title-show
  --play-and-exit <file.mp4>` — the libvlc backend mirrors these flags.
- Hide the mouse cursor: `unclutter` (installed by the script); the
  runtime also requests cursor hiding via `hide_cursor: true`.
- Prevent screen blanking in *Screen Blanking* settings / raspi-config.
- The runtime holds a **persistent black fullscreen surface** when dormant
  — the desktop should never be visible. If it is, see Troubleshooting.

## 5a. Voice recognition (Vosk, v0.8+)

Offline speech recognition + voice activation is **optional**: without it
the runtime boots fine and reports the speech provider as
simulated/unavailable. Provisioning it is the ONLY step that needs
internet (the model download):

```bash
bash deployment/raspberry-pi/install-vosk.sh
# installs `vosk` into runtime/venv and downloads
# vosk-model-small-en-us-0.15 into $MM_HOME/models
# (MM_VOSK_MODEL=<name> picks a different model; --no-model skips it)

sudo systemctl restart magicmirror-runtime
```

`install.sh` offers this step and writes a `speech:` block into the
generated `config.yaml` (`provider: auto`, `mode: armed`,
`models_dir: $MM_HOME/models`). Point `speech.model_path` at a single
model dir to force a specific model; `models_dir` scans for valid Vosk
model folders (small English models preferred).

Verify the chain without starting Studio:

```bash
runtime/venv/bin/python -m scripts.speech_diag --devices   # ALSA mics
runtime/venv/bin/python -m scripts.speech_diag --seconds 15
# PASS lines for arecord, vosk package, model, mic frames, transcripts
```

Then Studio → **Interaction Lab** → Voice Recognition: mode chips,
live transcript, Test match (dry-run — never activates), rules editor
and the activation journal. See `docs/commissioning.md` §v0.8 for the
full live checklist. Speech takes no second mic — it taps the same
`arecord` stream the interaction engine uses, so mic selection is the
interaction `device` config.

## 6. Service management

The unit is a **system service running as the desktop user**, ordered
after `graphical.target`/`display-manager.service`: it waits for the
graphical session, exports `DISPLAY`/`WAYLAND_DISPLAY`/`XDG_RUNTIME_DIR`,
restarts on failure, and cannot duplicate (single systemd unit).

```bash
sudo systemctl enable --now magicmirror-runtime    # start at boot
sudo systemctl restart magicmirror-runtime         # restart
sudo systemctl stop magicmirror-runtime            # stop
sudo systemctl status magicmirror-runtime          # status
journalctl -u magicmirror-runtime -f               # follow logs
sudo systemctl disable magicmirror-runtime         # disable autostart
```

### 6a. Appliance mode (v0.9+)

`install.sh` installs a second unit, `magicmirror-black.service` — an
independent black guard (`scripts/black_guard.sh`) that keeps the
screen black even while the Runtime is stopped or mid-restart. It owns
no playback surface, so it never races the media engine.

```bash
sudo bash deployment/raspberry-pi/appliance.sh enable   # appliance on
sudo bash deployment/raspberry-pi/appliance.sh dev      # back to development
sudo bash deployment/raspberry-pi/appliance.sh status   # units + readiness
sudo bash deployment/raspberry-pi/appliance.sh logs     # follow both journals
```

- **appliance** — both units enabled: auto-start, auto-restart,
  desktop exposure protection. No keyboard/mouse/SSH needed.
- **development** — black guard stopped; desktop + manual runtime
  runs available for commissioning.

Appliance mode also enables `magicmirror-netwatch.service` — the
OS-level Wi-Fi watchdog (`scripts/net_watchdog.sh`). NetworkManager
autoconnect gets a grace window; then bounded escalation: profile
reconnect (×3) → radio power-cycle (×2) → networking restart (rare).
It never reboots and never touches credentials. Persistent state and
recovery history live in `~/magicmirror-data/media/netwatch.json` and feed
Runtime's `network` health card.

The mode persists in `.appliance.json` and is reported by
`GET /api/v1/system/lifecycle`. Runtime PID is locked via
`.runtime.pid` — duplicate processes refuse to start.

Runtime health surface for commissioning:

```bash
curl -H "Authorization: Bearer $TOKEN" \
  http://localhost:8080/api/v1/system/readiness   # component init report
curl -H "Authorization: Bearer $TOKEN" \
  http://localhost:8080/api/v1/system/lifecycle   # boot journal, last exit
curl -H "Authorization: Bearer $TOKEN" \
  http://localhost:8080/api/v1/network/status     # connectivity snapshot
```

### 6a. Data-directory contract (v0.9.0-rc.3)

One contract for Runtime, black guard, netwatch, commissioning and
installers — implemented by `scripts/mm_paths.sh`, sourced everywhere:

| Variable | Default | Override for… |
|---|---|---|
| `MM_USER` | `SUDO_USER`, else `USER` | a different service account |
| `MM_HOME` | `<MM_USER's passwd home>/magicmirror-data` via `getent` — **never ambient `$HOME`** (`sudo` makes that `/root`) | a relocated data root |
| `MM_MEDIA_DIR` | `$MM_HOME/media` | **externally mounted storage** — the media dir need not live under `MM_HOME` |

`appliance.sh enable` bakes the resolved paths into all three units
(`Environment=MM_HOME=… MM_MEDIA_DIR=…`) and restarts active units so
new definitions take effect on upgrade. It also validates that the
media dir is writable *by the service user* — a root-owned dir is
rejected with an actionable error. To relocate media onto a mounted
drive: set `MM_MEDIA_DIR=/mnt/ssd/mm-media` on the `appliance.sh
enable` invocation (or `media_dir:` in `config.yaml` beforehand —
the installer honors it).

Black guard live state (operational readiness, not just systemd
liveness): `/tmp/mm-black-guard.json` — surfaced via
`appliance.sh status`, `appliance_diag.sh` and
`/api/v1/system/readiness` → `appliance.black_guard`.

### 6b. Commissioning persistence (v0.9)

Commission once; every layer persists and restores:

| Setting | File | Owned by |
|---|---|---|
| Compositor rotation/mode | `~/magicmirror-data/media/.display-os.json` | `scripts/display_commission.sh persist` + labwc autostart |
| Media transforms (scale/crop/offsets) | `~/magicmirror-data/media/.display.json` | Runtime + Studio display page |
| Mixer state + volumes | `~/magicmirror-data/media/.audio.json` | AudioEngine persist_cb |
| Audio output device | config `audio.output_device` — stable `plughw:CARD=` id; `output_share: true` (default) resolves it to the shared `dmix:CARD=…,RATE=<output_rate>` endpoint (default 48000) so concurrent mixed-rate streams mix | Studio Audio Lab |
| Mic device + sensitivity | `~/magicmirror-data/media/.interaction.json` | Studio Interaction page |
| Speech config + rules | `~/magicmirror-data/media/.speech.json` | Studio Speech page |
| Armed experiences | `~/magicmirror-data/media/.experiences.json` | Deploy API — re-armed at boot, never auto-played |
| Network recovery state | `~/magicmirror-data/media/netwatch.json` | netwatch daemon |
| Appliance mode | `~/magicmirror-data/media/.appliance.json` | `appliance.sh` |
| Media executor stalls | `~/magicmirror-data/media/.media-recovery.json` | Runtime self-recovery |
| Player warm-up | `media.player_warmup` (default **off** — a proven executor-wedge trigger); effective state in `media_recovery` readiness detail (`warm-up=on/off(config)/off(recovery)`) | rc.9 |
| Fatal recovery | watchdog arms unconditional `os._exit(70)` at fatal declaration (`executor_term_grace_s`, 10s cap) — bookkeeping can never gate termination; `journalctl` shows `FATAL` → `grace expired` → systemd `Restart=` → new MainPID, `NRestarts`++ | rc.9 |
| Black guard live state | `/tmp/mm-black-guard.json` (tmpfs) | `black_guard.sh` — always writable even if the data dir breaks |

```bash
# commission the compositor rotation (physical, once):
bash scripts/display_commission.sh persist --rotation 90   # or 270
bash scripts/display_commission.sh verify   # exit 0 = matches

# consolidated diagnostics — one file for support:
bash scripts/appliance_diag.sh              # → $MM_HOME/diag-<ts>.txt
```

All `display_commission.sh` verbs work over SSH: the script
auto-detects the graphical session (`$XDG_RUNTIME_DIR/wayland-*`,
X11 fallback) when `WAYLAND_DISPLAY` isn't already exported. Units
invoke every script via `/usr/bin/bash`, so exec bits are belt-and-
braces, not load-bearing.

### 6c. Exact deployment commands — commissioned Pi (v0.9 update)

```bash
cd ~/magicmirror
git fetch --tags && git checkout <release-tag>
runtime/venv/bin/pip install -r runtime/requirements.txt

# units changed (ExecStartPre + netwatch) — reinstall + reload:
sudo bash deployment/raspberry-pi/appliance.sh enable
sudo systemctl restart magicmirror-runtime

# verify the boot chain:
bash scripts/display_commission.sh verify
bash scripts/appliance_diag.sh
```

### 6d. Rollback

```bash
# units back to previous generation:
sudo bash deployment/raspberry-pi/appliance.sh dev
git checkout <previous-tag>
runtime/venv/bin/pip install -r runtime/requirements.txt
sudo bash deployment/raspberry-pi/appliance.sh enable

# config backups from the last install run live in:
#   ~/magicmirror-data/backups/install-<timestamp>/
# restore individually as needed (settings are never auto-overwritten)
```

## 7. Maintenance mode & remote preview

- Studio → device page → **Maintenance**: releases the fullscreen surface
  so the Pi desktop is usable (VNC/keyboard). **Resume Mirror Operation**
  restores black + DORMANT. The API keeps responding while in maintenance.
- Studio → **Screenshot**: authenticated `GET /display/screenshot`.
  On Wayland only `grim` is attempted — X11 tools cannot see Wayland
  surfaces, and hardware-decoded video planes may still appear black;
  the `X-Capture-Warning` header reports that honestly instead of
  returning a misleading image. VNC remains the independent fallback.
- Studio → **Refresh Detection** (`POST /display/refresh`): re-probes
  display geometry after an OS rotation/resolution change — no runtime
  restart needed.

## 8. Upgrading (in place — no clean install)

```bash
cd ~/magicmirror
git fetch --tags && git checkout v0.2.1
runtime/venv/bin/pip install -r runtime/requirements.txt
# refresh the systemd unit (env + graphical-session ordering changed):
sed "s|__REPO__|$HOME/magicmirror|g; s|__USER__|$USER|g" \
  deployment/raspberry-pi/magicmirror-runtime.service | \
  sudo tee /etc/systemd/system/magicmirror-runtime.service
sudo systemctl daemon-reload
sudo systemctl restart magicmirror-runtime
# merge new display:/esp32: keys into runtime/config.yaml if desired —
# the runtime falls back to safe defaults if they're absent
```

Studio side (Windows): pull the tag, restart the app — the SQLite DB
upgrades itself via `studio/migrate_db.py` at startup. Existing
characters, media, devices and tokens are preserved.

If `config.yaml` is missing new keys, the runtime falls back to safe
defaults — nothing needs to be re-entered.

**v0.2.1 note:** any corrupt cached black frame
(`~/magicmirror-data/media/.black.png`) is detected by a real PNG decode
at startup and regenerated automatically — no manual cleanup needed.

## 9. Troubleshooting

| Symptom | Check |
|---|---|
| Studio can't reach Pi | `curl http://<pi>:8080/api/v1/health` from the PC; firewall; same subnet |
| 401 unauthorized | token mismatch between `config.yaml` and Device Manager |
| Video plays with no picture | wrong `DISPLAY`/`XDG_RUNTIME_DIR`; `echo $DISPLAY` inside the desktop session |
| Audio silent | `speaker-test`; check `vlc --aout` and the volume mixer output |
| Desktop visible behind video | service missing display env; check `journalctl -u magicmirror-runtime` |
| Black screen shows desktop | `journalctl -u magicmirror-runtime` for `libpng`/`IDAT` errors; the runtime regenerates a corrupt `.black.png` at startup — restart the service to force it |
| Studio shows wrong resolution/orientation | Display page → Refresh Detection; verify with `wlr-randr` / `xrandr` in the desktop session — the connected line (`600x1024+0+0 right`) is the effective geometry, not the native `1024x600` mode |
| Calibration controls have no visible effect | `/display/config` response `applied` block — `pending` means it applies on next playback, `unsupported` means the backend can't do it |
| Screenshot blank/black | expected on Wayland with hw-decoded planes — see `X-Capture-Warning` |
| Screenshot fails on Wayland | `which grim`; the runtime discovers `WAYLAND_DISPLAY` from the socket even when launched via SSH |
| Cropping looks wrong | Device → Display page: verify scaling mode + offsets vs detected 600×1024 |
| Partial uploads playable | can't happen — uploads are checksummed + atomically renamed |
| Orientation back to landscape after boot | `bash scripts/display_commission.sh status` — commissioned vs actual; re-run `persist --rotation 90`; check `~/.config/labwc/autostart` has the `# magicmirror-display` line |
| Audio silent after boot | audio health card `output_resolution` — `resolved: null` means the commissioned card never enumerated; `aplay -l` to confirm the USB speaker, pick its `plughw:CARD=` id |
| Pinned but still silent | `bash scripts/audio_isolation_test.sh <file> 10` — bare libVLC playback with the production device/env; then check `audio_output.probe` in `/api/v1/status` for tracks/selected/mute/pcm_fds |
| Audio dies when experience starts | `Device or resource busy` in the journal = exclusive `plughw:` access colliding with a second stream — `output_share: true` (default) routes via `dmix:` so streams mix; validate with `MM_STREAMS=2` on the isolation script |
| One stream plays, another silent | `down-sampling` / `playing silence` in the journal = dmix slave rate contested by a mixed-rate stream — `audio.output_rate` (default 48000) pins `RATE=` in the endpoint so all clients agree; validate with `MM_STREAMS=2` + mixed-rate files |
| Playback reports fine, no sound | `audio_output.probe.playback_open` in `/api/v1/status` — `false` with tracks>0 means the aout failed to open; `failures` counts occurrences |
| Mic dead after boot | interaction health `last_error` "not enumerated" = USB enumeration lost; `arecord -l`; commission the `plughw:CARD=` id, never bare `hw:N` |
| Wi-Fi down forever | `cat ~/magicmirror-data/media/netwatch.json` — watchdog state/escalations; `journalctl -u magicmirror-netwatch`; verify the profile still exists via `nmcli connection show` |
| Desktop flashed at boot | `journalctl -u magicmirror-black` — the guard polls unit state + heartbeat; a gap means the runtime unit failed early, check StartLimitBurst |

## 10. Hardware validation checklist (do on real hardware)

- [ ] Boot → runtime auto-starts after the desktop session, display black
- [ ] `health`/`status`/`diagnostics` respond from Studio
- [ ] Asset transfer + checksum verify
- [ ] Video plays fullscreen, correct orientation, correct scaling (fit)
- [ ] No decorations/taskbar/cursor; pure black background
- [ ] Playback position/duration/% reported accurately in Studio
- [ ] Audio audible at set volume; volume changes apply
- [ ] `playback/black` → fully black screen, no desktop flash
- [ ] Awakening → Idle auto-transition; idle loops
- [ ] Maintenance → desktop accessible; Resume → black + DORMANT
- [ ] Screenshot works or reports its limitation accurately
- [ ] Display calibration persists across `systemctl restart` + reboot
- [ ] Reboot → runtime recovers to DORMANT with black surface
- [ ] Runtime keeps working with Studio shut down
- [ ] Simulated device in Studio still fully functional
