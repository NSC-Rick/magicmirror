"""Studio configuration. All values are environment-driven for cloud
readiness — nothing here hardcodes localhost or a dev-only database."""

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
REPO_ROOT = BASE_DIR.parent


def _env(key, default=None):
    v = os.environ.get(key)
    return v if v not in (None, "") else default


class Config:
    SECRET_KEY = _env("STUDIO_SECRET_KEY", "dev-only-secret-change-me")
    ENV = _env("STUDIO_ENV", "development")
    DEBUG = ENV == "development"

    # Database: SQLite in development; set DATABASE_URL for PostgreSQL.
    SQLALCHEMY_DATABASE_URI = _env(
        "DATABASE_URL", f"sqlite:///{REPO_ROOT / 'magicmirror.db'}"
    )
    SQLALCHEMY_TRACK_MODIFICATIONS = False

    # Media storage abstraction (local now, cloud object storage later).
    STORAGE_BACKEND = _env("STORAGE_BACKEND", "local")
    STORAGE_DIR = _env("STORAGE_DIR", str(BASE_DIR / "storage" / "media"))

    MAX_UPLOAD_MB = int(_env("MAX_UPLOAD_MB", "512"))
    MAX_CONTENT_LENGTH = MAX_UPLOAD_MB * 1024 * 1024

    # Studio -> Runtime HTTP behaviour
    DEVICE_TIMEOUT = float(_env("DEVICE_TIMEOUT", "5"))

    HOST = _env("STUDIO_HOST", "0.0.0.0")
    PORT = int(_env("STUDIO_PORT", "5000"))


class TestConfig(Config):
    ENV = "test"
    DEBUG = False
    TESTING = True
    SQLALCHEMY_DATABASE_URI = "sqlite:///:memory:"
    STORAGE_DIR = None  # overridden per-test via tmp_path
    WTF_CSRF_ENABLED = False
