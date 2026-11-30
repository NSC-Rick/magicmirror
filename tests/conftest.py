import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from studio.app import create_app as create_studio_app  # noqa: E402
from studio.config import Config  # noqa: E402
from studio.extensions import db as studio_db  # noqa: E402
from runtime.main import create_app as create_runtime_app  # noqa: E402
from runtime.config import Config as RuntimeConfig  # noqa: E402


@pytest.fixture()
def studio_app(tmp_path):
    class Cfg(Config):
        TESTING = True
        ENV = "test"
        DEBUG = False
        SQLALCHEMY_DATABASE_URI = "sqlite:///:memory:"
        STORAGE_DIR = str(tmp_path / "media")
        SERVER_NAME = "localhost"

    app = create_studio_app(Cfg)
    yield app


@pytest.fixture()
def client(studio_app):
    return studio_app.test_client()


@pytest.fixture()
def db(studio_app):
    with studio_app.app_context():
        yield studio_db


@pytest.fixture()
def runtime_ctx(tmp_path):
    cfg = RuntimeConfig({
        "device_id": "test-mirror",
        "api_token": "test-token",
        "media_dir": str(tmp_path / "rt_media"),
        "log_file": str(tmp_path / "logs" / "rt.log"),
        "player": "null",
        "state_timeouts": {},
    })
    app = create_runtime_app(cfg)
    return app.ctx


@pytest.fixture()
def runtime_client(runtime_ctx, tmp_path):
    cfg = RuntimeConfig({
        "device_id": "test-mirror",
        "api_token": "test-token",
        "media_dir": str(tmp_path / "rt_media2"),
        "log_file": str(tmp_path / "logs" / "rt2.log"),
        "player": "null",
        "state_timeouts": {},
    })
    return create_runtime_app(cfg).test_client()


AUTH = {"Authorization": "Bearer test-token"}
