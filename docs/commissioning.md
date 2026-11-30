# Commissioning Checklists

## v0.2.0 — Sprint 2 (display / playback / maturity)

Physical commissioning checklist — **none of these are claimed verified**;
they require the real Pi + Studio pair:

- [ ] Runtime starts successfully after boot (graphical session ready)
- [ ] Studio connects to Runtime (`/api/v1/health`)
- [ ] Runtime displays a pure black fullscreen surface (no desktop)
- [ ] Persophany awakening animation plays
- [ ] Video scales correctly to the 600×1024 portrait display (fit)
- [ ] No window decorations visible
- [ ] No desktop or taskbar visible
- [ ] Mouse cursor is hidden
- [ ] Playback progress reported accurately in Studio (position/duration/%)
- [ ] Playback completion detected (status → `completed`)
- [ ] Awakening transitions automatically to Idle when configured
- [ ] Idle animation loops correctly
- [ ] Return to Black works correctly (no desktop flash)
- [ ] Maintenance Mode restores desktop access (VNC/local)
- [ ] Resume Mirror Operation restores the black surface + DORMANT
- [ ] Display calibration settings persist across restart
- [ ] Remote display preview works or reports its limitation accurately
- [ ] Audio playback validated (routing + volume)
- [ ] Runtime recovers to DORMANT after reboot
- [ ] Studio simulated device remains fully operational

Environment notes from the dev Pi 3 commissioning (Trixie): Wayland +
XWayland, VLC 3.0.24, DRM Video Accel hw decode, `DISPLAY=:0` via
XWayland, rotated 600×1024.

## v0.1.0 — Sprint 1

## Software acceptance (verified by automated tests + smoke test)

| # | Criterion | Status |
|---|---|---|
| 1 | Studio launches on dev PC | ✅ verified |
| 2 | Database initializes | ✅ verified |
| 3 | Persophany & ORION in Character Studio | ✅ seeded |
| 4 | Characters create/edit | ✅ tested |
| 5 | Media upload + preview | ✅ tested |
| 6 | Simulated mirror registration | ✅ seeded + tested |
| 7 | Real Pi runtime registration | ✅ implemented (form + validation) |
| 8 | Studio authenticates + retrieves health | ✅ tested (sim); hardware pending |
| 9 | Media transfer to runtime | ✅ tested (sim); hardware pending |
| 10 | Checksum verification | ✅ tested |
| 11 | Remote playback initiation | ✅ tested (sim); hardware pending |
| 12 | Remote stop | ✅ tested (sim); hardware pending |
| 13 | Black display return | ✅ tested (sim); hardware pending |
| 14 | Volume adjustment | ✅ tested (sim); hardware pending |
| 15 | Experiences create + execute | ✅ tested |
| 16 | Runtime state reflected in Studio | ✅ tested |
| 17 | Event logs visible | ✅ tested |
| 18 | Mobile browser access | ✅ implemented (/mobile) |
| 19 | Runtime operates without Studio | ✅ by design — standalone service |
| 20 | Automated tests pass | ✅ see test results |
| 21 | Install instructions complete | ✅ docs + scripts |

## Hardware validation — OUTSTANDING (not yet performed)

These require a physical Raspberry Pi and must be validated on-device:

- [ ] Fullscreen video playback performance on Pi 3 (codec/bitrate limits)
- [ ] Audio output routing and quality (HDMI vs 3.5mm vs USB)
- [ ] Portrait/landscape orientation on real display
- [ ] Black frame persistence between experiences (X11 vs Wayland)
- [ ] systemd autostart + recovery after power loss
- [ ] cvlc vs python-vlc backend comparison on hardware
- [ ] Thermal behaviour during extended playback
- [ ] Network resilience (WiFi drop → reconnect → command acceptance)

## Security notes

- Runtime API requires bearer token; Studio never exposes the token in
  list views or logs.
- The Studio UI/API is unauthenticated — acceptable only on a trusted LAN
  in v0.1. Add admin auth before any non-local deployment.
- Uploads: extension allow-list, size cap, sanitized names, atomic writes.
- Runtime exposes no shell/exec endpoint; ad-hoc play paths are confined
  to the media directory.
- Tokens/credentials live in `.env` / `config.yaml` — both gitignored.
