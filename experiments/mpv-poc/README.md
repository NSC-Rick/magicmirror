# MPV Proof of Concept — Persistent Display Ownership (MM-012 / v0.3 eval)

Standalone evaluation of MPV as a candidate media engine for Magic Mirror.
**Does not touch the existing Studio/Runtime** — this directory is
self-contained; delete it to remove the PoC entirely.

## What it tests

- One persistent fullscreen mpv window for the whole session
  (`--idle --force-window --fs --no-border --ontop`)
- Clip swaps via `loadfile` over the JSON IPC socket — the window is
  never unmapped, so the compositor should never show the desktop
- `--keep-open` retains the final frame at EOF (no black gap between clips)
- Pure black surface = looped black PNG (same model as production)
- Live calibration: `video-zoom` (scale), `video-pan-x/y` (position),
  `panscan`/`keepaspect`/`video-aspect-override` (fit/fill/stretch)
- Maintenance = kill mpv (desktop exposed); Resume = relaunch → black
- Crash recovery: monitor thread relaunches mpv → black on unexpected exit

## Dependencies

On the Pi (Raspberry Pi OS Trixie):

```bash
sudo apt update
sudo apt install -y mpv x11-utils                # xprop/xwininfo for X11 window tracking
sudo apt install -y wf-recorder                  # optional: wlroots screen recording
# grim/imagemagick already installed by runtime install.sh
python3 --version                                # any 3.9+; stdlib only
```

No pip dependencies — the PoC is pure stdlib.

## Deploy to the Pi

```bash
# from the dev machine
scp experiments/mpv-poc/mpv_poc.py pi@192.168.1.62:~/
ssh pi@192.168.1.62
```

Place two test assets anywhere (e.g. `~/magicmirror-data/media/`). The
runtime must NOT be running the fullscreen surface at the same time —
either stop the runtime (`sudo systemctl stop magicmirror-runtime`) or
enter Maintenance Mode first, or the two clients will fight over the
fullscreen surface.

## Run over SSH

```bash
python3 ~/mpv_poc.py --media-dir ~/magicmirror-data/media
```

SSH session discovery works (Wayland socket found automatically). For
X11-window tracking during stress tests:

```bash
python3 ~/mpv_poc.py --media-dir ~/magicmirror-data/media --x11
```

Interactive commands (also inside the REPL via `help`):

| Command | Effect |
|---|---|
| `a` / `b` / `play <f>` | play asset A / B / arbitrary file |
| `loop <f>` | loop (idle animation) |
| `hold <f>` | play once, keep final frame |
| `black` / `idle` | pure black surface / mpv idle surface |
| `fit` `fill` `stretch` | scaling modes — live |
| `zoom+` `zoom-` `zoom <f>` | character scale — live |
| `left` `right` `up` `down` / `pan x y` | position — live |
| `maint` / `resume` | terminate mpv → desktop / relaunch → black |
| `kill` | SIGKILL mpv — verify auto-recovery to black |
| `stress [n]` | n loadfile transitions with metrics (default 100) |
| `diag` / `events` / `env` | diagnostics |

## Automated test procedure

1. Physical setup: display connected, desktop session running.
2. Run: `python3 mpv_poc.py --media-dir ~/magicmirror-data/media --x11 --record /tmp/stress.mp4`
3. In the REPL: `stress 100` — alternates A/B with first-frame latency,
   CPU/RSS sampling, `_NET_CLIENT_LIST` window-gap detection at 50 Hz,
   plus a continuous screen recording of the whole run.
4. Review: every `first_frame_ms`, any `errors`, `window.absence_gaps`
   (each gap = the window unmapped = desktop exposed), and scrub
   `/tmp/stress.mp4` at transition timestamps for visual confirmation.

**Important:** do NOT judge desktop exposure by screenshots alone —
the spec requires high-frequency capture or physical observation.
`--x11` mode gives per-50ms window-presence evidence; the recording
provides visual ground truth; watch the physical display as well.

## Known limitations

- Window-presence tracking requires an X11/XWayland client (`--x11`);
  Wayland-native mpv isn't in `_NET_CLIENT_LIST` — use `--record`
  + physical observation then.
- `video-pan`/`video-zoom` are frame-fraction/log2 units — the PoC uses
  coarse steps; production mapping converts px/percent.
- mpv H.264 decode on Pi 5 is software (BCM2712 dropped the H.264 block);
  measure CPU in stress — our 720×1280@24 asset is trivial either way.
- The PoC does not implement audio policy, ESP32, or the REST contract —
  engine evaluation only.
- `idle` (mpv stop) is evaluated as an alternative to the PNG black
  surface — check whether labwc shows an mpv logo/idle frame; the PNG
  black path is the production-grade fallback.
- Single window = single compositor client; crossfades still impossible
  (same as libvlc path).

## Integration recommendations (if adopted)

- `MpvBackend(PlayerBackend)` in `runtime/media_engine.py` — same seam
  as `LibVlcBackend`: `play`→`loadfile`, `stop`→`stop`, `release`→
  terminate+relaunch-on-next-play, `set_volume`→`volume` property,
  `tracker_position`→`time-pos`/`duration`, lifecycle from
  `file-loaded`/`playback-restart`/`end-file` events (map
  `reason`/`error` to completed/failed).
- Geometry: keep `runtime/display.py render_geometry` for the math;
  apply via `video-zoom`/`video-pan`/`panscan`/`video-aspect-override`
  **live, no restart** — removes the croppadd offset-restart workaround.
- Supervision: spawn mpv per runtime (not per play); monitor thread ==
  current crash-relaunch logic in this PoC; relaunch → `black()`.
- Screenshot/diagnostics/maintenance/API: unchanged.
- IPC transport: unix socket under `XDG_RUNTIME_DIR`; python stdlib
  (~80 lines) or `python-mpv-jsonipc` package.
