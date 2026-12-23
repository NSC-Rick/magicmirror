"""Runtime configuration — loaded from YAML + environment overrides.

Default search order:
  1. $MM_CONFIG
  2. ./config.yaml (next to the runtime)
  3. built-in defaults (development only — set a real api_token!)

Environment variables (MM_*) override YAML values, so the same file works
across installs while secrets can live outside the repo.
"""

import os
import secrets
from pathlib import Path

try:
    import yaml
except ImportError:  # pragma: no cover - yaml is a runtime dep
    yaml = None

BASE_DIR = Path(__file__).resolve().parent

DEFAULTS = {
    "device_id": "mirror-dev",
    "device_name": "Magic Mirror",
    "host": "0.0.0.0",
    "port": 8080,
    "api_token": "",  # REQUIRED in production — empty = dev-only, logs a warning
    "media_dir": str(BASE_DIR / "media"),
    "orientation": "landscape",  # landscape | portrait
    "player": "auto",            # auto | libvlc | cvlc | null
    "volume": 60,
    "fullscreen": True,
    "display_env": {},           # extra env vars for the player process (X11/Wayland)
    "log_file": str(BASE_DIR / "logs" / "runtime.log"),
    # Bounded event-log retention — runtime.log rotates at log_max_mb
    # with log_backups archives (10MB + 5 x 10MB worst case). Set
    # log_max_mb: 0 to restore unbounded append (not recommended).
    "log_max_mb": 10,
    "log_backups": 5,
    "state_timeouts": {          # optional auto-transitions, seconds
        "IDLE": {"seconds": 300, "to": "DEPARTING"},
    },
    # Passive compositor darkness probe (playback-integrity diagnostic)
    # — disabled by default; see black_probe.PROBE_DEFAULTS for keys.
    "black_probe": {"enabled": False},
    "max_upload_mb": 512,
    # Sprint 2 — display management (validated against DISPLAY_DEFAULTS;
    # optional "resolution": "600x1024" overrides probing)
    "display": {},
    # Sprint 2 — ESP32 coprocessor transport: simulated | http | none.
    # "http" polls the documented REST contract for diagnostics:
    #   esp32: {transport: http, host: 192.168.1.60, port: 80,
    #           api_token: ..., devices: [{device_id, host, port,
    #           api_token, name}]  # optional multi-controller}
    "esp32": {"transport": "simulated"},
    # Sprint 6 — System Health & Diagnostics Engine
    "health": {
        "enabled": True,
        "interval_s": 10,            # collection cadence per subsystem
        "timeout_s": 4,              # provider request timeout
        "stale_after_s": 45,         # telemetry older than this = stale
        "confirm_collections": 2,    # failures before OFFLINE/fault
        "db_path": None,             # None -> <media_dir>/health.db
        "event_limit": 5000,
        "metrics_retention_s": 604800,   # 7 days
    },
    "screenshot_enabled": True,
    # Sprint 5 — audio subsystem. backend: auto|mixer|simulated
    # ('vlc'/'libvlc' retired — concurrent aout is silent on this
    # hardware; the unified mixer is the single ALSA owner).
    # output_device: ALSA/VLC device name (None = system default).
    # av_sync_ms: per-hardware lip-sync compensation — video holds
    # this long after Playing while predecoded audio catches up.
    # Calibrate per device (25 ms steps); the commissioned Pi uses
    # 250 — 0 is the safe default, NOT a universal truth.
    # sink_queue_cap_ms: bounded-queue regulator (long-uptime AV-sync
    # fix, R0115-R0117). The process-lifetime aplay stream is fed by a
    # monotonic write clock; the USB codec drains on its own clock —
    # the ~54 ppm divergence otherwise accumulates as queued PCM in
    # the pipe (~1 s late after ~5 h idle). While the queue exceeds
    # the cap the mixer withholds GENERATED idle silence only (ticks
    # with no contributing source); authored frames are always
    # written. 40 ms ≈ 2 frames of cushion over the healthy ~0 ms
    # baseline — bounds transition delay to a sub-perceptible
    # fraction of the ~450 ms ALSA operating latency. 0 = off
    # (pre-fix behavior, for rollback only).
    "audio": {
        "backend": "auto",
        "output_device": None,
        "master_volume": 60,
        "max_output": 90,
        "ducking": None,          # overrides engine default policy
        "av_sync_ms": 0,
        "sink_queue_cap_ms": 40.0,
    },
    # Sprint 7 — Guest Interaction Engine. provider: auto|simulated|
    # arecord; device: ALSA capture id (None = default). All timings
    # validated against runtime.interaction.INTERACTION_DEFAULTS.
    "interaction": {
        "provider": "auto",
        "device": None,
        "sensitivity": 60,
        "ambient_dbfs": None,
        "min_speech_ms": 300,
        "end_silence_ms": 1500,
        "response_timeout_s": 10,
        "max_duration_s": 30,
        "suppress_ms": 500,
    },
    # Sprint 8 — Speech Recognition Engine (offline ASR + voice
    # activation). provider: auto|simulated|vosk; the recognizer taps
    # the GIE's single arecord stream — no second capture process.
    # mode: disabled|monitor|armed|interaction|suspended.
    "speech": {
        "enabled": True,
        "provider": "auto",
        "mode": "armed",
        "model_path": None,      # explicit Vosk model dir
        "models_dir": None,      # scan dir (default <repo>/models)
        "grammar_activation": True,
        "inhibit_during_playback": True,
        "inhibit_during_experience": True,
        "settle_ms": 800,
        "activation_cooldown_s": 10,
    },
    # Sprint 9 — Operational resilience / appliance mode.
    "lifecycle": {
        "heartbeat_s": 5.0,         # .runtime-heartbeat cadence
        "single_instance": True,    # PID flock — no competing runtime
    },
    "network": {
        "enabled": True,            # SHDE connectivity monitoring
        "wifi_signal": True,        # poll signal on wifi devices
    },
    # Sprint 9 — media executor supervision (rc.2). A libvlc call that
    # blocks past executor_fatal_s is unrecoverable in-process; the
    # Runtime self-terminates for a supervised restart. recovery_max
    # stalls inside recovery_window_s → recovery hold (no crash-loop).
    "media": {
        # transition_lead_ms: early-arm window at a queued item
        # boundary — the following clip's predecoded audio arms this
        # long before the outgoing item's video ends. None = inherit
        # audio.av_sync_ms (same calibrated pipeline latency).
        "transition_lead_ms": None,
        "executor_fatal_s": 25.0,
        # hard cap: unconditional os._exit this long after a fatal
        # stall is declared — recovery bookkeeping runs inside this
        # window and can never prevent termination (rc.9 defect #003).
        "executor_term_grace_s": 10.0,
        "recovery_window_s": 3600,
        "recovery_max": 3,
        # speculative player warm-up — OFF: repeatedly wedged the
        # executor in native teardown before first user playback.
        "player_warmup": False,
    },
    # v0.10 — execution Run Reports (observability). Keys are merged
    # over runtime.reporting.REPORTING_DEFAULTS in main.py.
    "reporting": {},
}

ENV_MAP = {
    "MM_DEVICE_ID": ("device_id", str),
    "MM_DEVICE_NAME": ("device_name", str),
    "MM_HOST": ("host", str),
    "MM_PORT": ("port", int),
    "MM_API_TOKEN": ("api_token", str),
    "MM_MEDIA_DIR": ("media_dir", str),
    "MM_ORIENTATION": ("orientation", str),
    "MM_PLAYER": ("player", str),
    "MM_VOLUME": ("volume", int),
    "MM_AUDIO_BACKEND": ("audio_backend", str),
}


class Config:
    def __init__(self, values):
        for k, v in DEFAULTS.items():
            setattr(self, k, values.get(k, v))
        self.audio = dict(self.audio or {})
        if getattr(self, "audio_backend", None):
            self.audio["backend"] = self.audio_backend
        Path(self.media_dir).mkdir(parents=True, exist_ok=True)
        Path(self.log_file).parent.mkdir(parents=True, exist_ok=True)

    @classmethod
    def load(cls, path=None):
        values = dict(DEFAULTS)
        cfg_path = Path(path or os.environ.get("MM_CONFIG",
                                               BASE_DIR / "config.yaml"))
        yaml_raw = {}
        if cfg_path.exists() and yaml:
            yaml_raw = yaml.safe_load(cfg_path.read_text()) or {}
            values.update({k: v for k, v in yaml_raw.items() if k in DEFAULTS or True})
        env_used = []
        for env_key, (attr, cast) in ENV_MAP.items():
            v = os.environ.get(env_key)
            if v is not None:
                values[attr] = cast(v)
                env_used.append(env_key)
        if not values.get("api_token"):
            # Development convenience: generate a throwaway token per start.
            # A warning is emitted by main(); production installs must set one.
            values["api_token"] = "dev-" + secrets.token_urlsafe(16)
            values["_token_ephemeral"] = True
        inst = cls(values)
        # provenance for the run-report effective-config snapshot —
        # what came from YAML vs defaults vs env vs persisted overrides
        inst._yaml_raw = yaml_raw
        inst._yaml_path = str(cfg_path)
        inst._env_used = env_used
        return inst

    def to_safe_dict(self):
        """Config view safe for diagnostics — no secrets."""
        return {
            "device_id": self.device_id,
            "device_name": self.device_name,
            "port": self.port,
            "orientation": self.orientation,
            "player": self.player,
            "volume": self.volume,
            "fullscreen": self.fullscreen,
            "display": self.display,
            "esp32": {k: self._safe_esp32(v)
                      for k, v in (self.esp32 or {}).items()},
            "audio": dict(self.audio or {}),
            "interaction": dict(self.interaction or {}),
            "speech": dict(self.speech or {}),
            "health": {k: v for k, v in (self.health or {}).items()
                       if "path" not in k or k == "db_path"},
        }

    @staticmethod
    def _safe_esp32(value):
        if isinstance(value, list):
            return [{k: v for k, v in d.items()
                     if "token" not in k and "password" not in k}
                    for d in value]
        if isinstance(value, dict):
            return {k: v for k, v in value.items()
                    if "token" not in k and "password" not in k}
        return value
