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
  offset_x: 0               # ±500 px
  offset_y: 0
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

## 7. Maintenance mode & remote preview

- Studio → device page → **Maintenance**: releases the fullscreen surface
  so the Pi desktop is usable (VNC/keyboard). **Resume Mirror Operation**
  restores black + DORMANT. The API keeps responding while in maintenance.
- Studio → **Screenshot**: authenticated `GET /display/screenshot`.
  On Wayland, hardware-decoded video planes may not be captured — the
  response header `X-Capture-Warning` reports that honestly instead of
  returning a misleading image. VNC remains the independent fallback.

## 8. Upgrading from v0.1.0 (in place — no clean install)

```bash
cd ~/magicmirror
git fetch --tags && git checkout v0.2.0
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

## 9. Troubleshooting

| Symptom | Check |
|---|---|
| Studio can't reach Pi | `curl http://<pi>:8080/api/v1/health` from the PC; firewall; same subnet |
| 401 unauthorized | token mismatch between `config.yaml` and Device Manager |
| Video plays with no picture | wrong `DISPLAY`/`XDG_RUNTIME_DIR`; `echo $DISPLAY` inside the desktop session |
| Audio silent | `speaker-test`; check `vlc --aout` and the volume mixer output |
| Desktop visible behind video | service missing display env; check `journalctl -u magicmirror-runtime` |
| Black screen shows desktop | enable auto-login + unclutter; ensure `fullscreen: true` in config |
| Screenshot blank/black | expected on Wayland with hw-decoded planes — see `X-Capture-Warning` |
| Cropping looks wrong | Device → Display page: verify scaling mode + offsets vs detected 600×1024 |
| Partial uploads playable | can't happen — uploads are checksummed + atomically renamed |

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

- Hide the mouse cursor: `unclutter` is installed by the script.
- Prevent screen blanking: `xset s off -dpms` in the desktop session, or
  disable blanking in `raspi-config` / Screen Blanking settings.
- A completely black wallpaper + autologin to desktop gives the cleanest
  dormant look; the runtime also holds a black frame via the player when
  `playback/black` is issued.

## 6. Autostart

Choose `y` at the installer prompt, or manually:

```bash
sudo systemctl enable --now magicmirror-runtime
journalctl -u magicmirror-runtime -f
```

## 7. Troubleshooting

| Symptom | Check |
|---|---|
| Studio can't reach Pi | `curl http://<pi>:8080/api/v1/health` from the PC; firewall; same subnet |
| 401 unauthorized | token mismatch between `config.yaml` and Device Manager |
| Video plays with no picture | wrong `DISPLAY`/`WAYLAND_DISPLAY`; run `echo $DISPLAY` in the desktop session |
| Audio silent | `speaker-test`; check `vlc --aout` and volume mixer output device |
| Black screen shows desktop | enable auto-login + unclutter + black wallpaper |
| Partial uploads playable | can't happen — uploads are checksummed + atomically renamed |

## 8. Hardware validation checklist (do on real hardware)

- [ ] Boot → runtime auto-starts, display black
- [ ] `health`/`status`/`diagnostics` respond from Studio
- [ ] Asset transfer + checksum verify
- [ ] Video plays fullscreen, correct orientation
- [ ] Audio audible at set volume; volume changes apply
- [ ] `playback/black` → fully black screen
- [ ] Experience executes end-to-end; stop cancels mid-run
- [ ] Reboot → runtime recovers to DORMANT
- [ ] Runtime keeps working with Studio shut down
