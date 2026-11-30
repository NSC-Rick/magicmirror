# Magic Mirror Studio

**Interactive Character Platform — v0.1.0**

Magic Mirror is a modular, extensible platform for building an interactive
character mirror. It is *not* a traditional information-display Magic Mirror —
it is a character platform designed for immersive, responsive experiences.

The repository contains two independently deployable applications:

| Application | Description |
|---|---|
| **Magic Mirror Studio** | Browser-based character development, administration, configuration and testing environment (Flask + SQLite). |
| **Magic Mirror Runtime** | Lightweight Python runtime for a Raspberry Pi driving a display behind a physical mirror. |

## Quick start (Windows development PC)

```bat
deployment\windows\setup.bat
deployment\windows\run.bat
```

Then open <http://localhost:5000> (or `http://<your-pc-ip>:5000` from a phone on
the same network for the mobile remote at `/mobile`).

## Raspberry Pi runtime

See [docs/raspberry-pi-setup.md](docs/raspberry-pi-setup.md) and
`deployment/raspberry-pi/install.sh` for a fresh Raspberry Pi OS Desktop
installation.

## Repository layout

```text
studio/        Flask web application (UI + management API)
runtime/       Raspberry Pi runtime (REST API, state machine, playback)
shared/        Shared constants, schemas and protocol definitions
characters/    Owner-supplied character assets (persophany, orion)
deployment/    Windows, Raspberry Pi and cloud deployment assets
tests/         pytest suite
docs/          Architecture, API and commissioning documentation
scripts/       Development helper scripts
```

## Operating modes

- **Development / Simulation** — works without a Raspberry Pi. A simulated
  runtime device provides state transitions, diagnostics and event logs.
- **Live** — communicates with a registered Raspberry Pi over the LAN using an
  authenticated, versioned REST API.

## Documentation

- [docs/architecture.md](docs/architecture.md) — system design
- [docs/api.md](docs/api.md) — runtime REST API v1
- [docs/raspberry-pi-setup.md](docs/raspberry-pi-setup.md) — Pi commissioning
- [docs/commissioning.md](docs/commissioning.md) — acceptance checklist
- [docs/roadmap.md](docs/roadmap.md) — development roadmap
- [CHANGELOG.md](CHANGELOG.md) — release history
