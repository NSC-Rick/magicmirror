"""Backward compatibility — Sprint 1 databases upgrade in place."""

import sqlalchemy as sa

from studio.app import create_app
from studio.config import Config
from studio.migrate_db import ADDITIVE_COLUMNS


def test_sprint1_db_migrates_in_place(tmp_path):
    """A v0.1 database (no new columns) gains them without data loss."""
    dbfile = tmp_path / "sprint1.db"
    eng = sa.create_engine(f"sqlite:///{dbfile}")
    with eng.begin() as conn:
        # Full v0.1-era devices schema — everything except display_config.
        conn.execute(sa.text(
            "CREATE TABLE devices ("
            "id VARCHAR(36) PRIMARY KEY, name VARCHAR(120), "
            "host VARCHAR(255), port INTEGER, api_token VARCHAR(255), "
            "mode VARCHAR(16), hardware_description VARCHAR(300), "
            "runtime_version VARCHAR(40), orientation VARCHAR(16), "
            "audio_output VARCHAR(120), active_character_id VARCHAR(64), "
            "status VARCHAR(20), last_seen_at DATETIME, "
            "capabilities TEXT, created_at DATETIME)"))
        conn.execute(sa.text(
            "INSERT INTO devices (id,name,host,port,api_token,mode,status) "
            "VALUES ('dev1','Old Pi','10.0.0.5',8080,'tok','live','unknown')"))
    eng.dispose()

    class OldCfg(Config):
        TESTING = True
        ENV = "test"
        DEBUG = False
        SQLALCHEMY_DATABASE_URI = f"sqlite:///{dbfile}"
        STORAGE_DIR = str(tmp_path / "media")

    app = create_app(OldCfg)  # runs create_all + run_migrations + seed
    with app.app_context():
        cols = {c["name"] for c in
                sa.inspect(sa.create_engine(
                    f"sqlite:///{dbfile}")).get_columns("devices")}
        assert "display_config" in cols
        # data preserved
        with sa.create_engine(f"sqlite:///{dbfile}").connect() as conn:
            row = conn.execute(sa.text(
                "SELECT name, api_token FROM devices WHERE id='dev1'"
            )).first()
            assert row == ("Old Pi", "tok")


def test_migration_idempotent(studio_app):
    """Running migrations twice is a no-op."""
    from studio.migrate_db import run_migrations
    with studio_app.app_context():
        run_migrations()
        run_migrations()  # must not raise


def test_new_media_columns_present(studio_app):
    from studio.extensions import db
    with studio_app.app_context():
        cols = {c["name"] for c in sa.inspect(db.engine)
                .get_columns("media_assets")}
    for col in ("codec", "audio_codec", "frame_rate", "aspect_ratio"):
        assert col in cols


def test_new_character_columns_present(studio_app):
    from studio.extensions import db
    with studio_app.app_context():
        cols = {c["name"] for c in sa.inspect(db.engine)
                .get_columns("characters")}
    assert "animation_config" in cols and "lighting_cues" in cols


def test_sprint1_api_still_works(client):
    """Core v0.1 endpoints unchanged."""
    assert client.get("/characters/api").status_code == 200
    assert client.get("/devices/api").status_code == 200
    assert client.get("/api/status").status_code == 200
