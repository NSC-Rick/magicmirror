# Raspberry Pi Setup & Commissioning

Target: **Raspberry Pi 3**, Raspberry Pi OS with Desktop, HDMI display,
local network. Also applies to Pi 5.

## 1. Prepare the OS

1. Flash **Raspberry Pi OS with Desktop** (64-bit recommended) via Imager.
2. Boot, complete first-run setup, connect to the LAN (WiFi or Ethernet).
3. Note the Pi's IP: `hostname -I`

## 2. Install the runtime

```bash
git clone <repo-url> ~/magicmirror
cd ~/magicmirror
bash deployment/raspberry-pi/install.sh
```

The installer:
- Installs `python3-venv`, `vlc`, `libvlc-dev`, `unclutter`
- Creates `runtime/venv`, installs Python deps (incl. `python-vlc` when possible)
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
orientation: landscape   # or portrait — match OS display rotation
player: auto             # libvlc preferred, cvlc fallback
display_env:
  DISPLAY: ":0"
```

- **Portrait displays:** rotate via `Screen Configuration` (or
  `wlr-randr` on Wayland) — the runtime does not rotate; it fills the screen.
- **X11 vs Wayland:** on X11 the default `DISPLAY=:0` works when the desktop
  is logged in. On Wayland (bookworm default on Pi 4/5) set
  `WAYLAND_DISPLAY`/`XDG_RUNTIME_DIR` in `display_env` as needed, e.g.
  `XDG_RUNTIME_DIR: "/run/user/1000"`.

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
