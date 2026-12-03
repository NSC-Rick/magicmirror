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
    "state_timeouts": {          # optional auto-transitions, seconds
        "IDLE": {"seconds": 300, "to": "DEPARTING"},
    },
    "max_upload_mb": 512,
    # Sprint 2 — display management (validated against DISPLAY_DEFAULTS;
    # optional "resolution": "600x1024" overrides probing)
    "display": {},
    # Sprint 2 — ESP32 coprocessor transport: simulated | none
    "esp32": {"transport": "simulated"},
    "screenshot_enabled": True,
    # Sprint 5 — audio subsystem. backend: auto|vlc|simulated;
    # output_device: ALSA/VLC device name (None = system default).
    "audio": {
        "backend": "auto",
        "output_device": None,
        "master_volume": 60,
        "max_output": 90,
        "ducking": None,          # overrides engine default policy
    },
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
        if cfg_path.exists() and yaml:
            data = yaml.safe_load(cfg_path.read_text()) or {}
            values.update({k: v for k, v in data.items() if k in DEFAULTS or True})
        for env_key, (attr, cast) in ENV_MAP.items():
            v = os.environ.get(env_key)
            if v is not None:
                values[attr] = cast(v)
        if not values.get("api_token"):
            # Development convenience: generate a throwaway token per start.
            # A warning is emitted by main(); production installs must set one.
            values["api_token"] = "dev-" + secrets.token_urlsafe(16)
            values["_token_ephemeral"] = True
        return cls(values)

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
            "esp32": {k: v for k, v in (self.esp32 or {}).items()
                      if "token" not in k and "password" not in k},
            "audio": dict(self.audio or {}),
        }
