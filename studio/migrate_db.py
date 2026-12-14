"""Lightweight schema migrations.

Flask-Migrate/Alembic is wired for full migrations, but Sprint upgrades must
not require a clean install — so additive columns are applied idempotently
at startup via ALTER TABLE … ADD COLUMN (SQLite + PostgreSQL compatible
when written as plain ADD COLUMN; the column-existence check makes it
safe to run every boot).
"""

from sqlalchemy import inspect, text

from .extensions import db

# (table, column, SQL type)
ADDITIVE_COLUMNS = [
    ("devices", "display_config", "TEXT"),
    ("characters", "animation_config", "TEXT"),
    ("characters", "lighting_cues", "TEXT"),
    ("media_assets", "codec", "VARCHAR(40)"),
    ("media_assets", "audio_codec", "VARCHAR(40)"),
    ("media_assets", "frame_rate", "FLOAT"),
    ("media_assets", "aspect_ratio", "VARCHAR(16)"),
    ("media_assets", "sync_state", "VARCHAR(20)"),
    # Sprint 3 — generalized device registry + ESP32 outputs
    ("devices", "device_type", "VARCHAR(20)"),
    ("devices", "hardware_platform", "VARCHAR(40)"),
    ("devices", "firmware_version", "VARCHAR(40)"),
    ("devices", "api_version", "VARCHAR(16)"),
    ("devices", "commissioning_status", "VARCHAR(20)"),
    ("devices", "config_state", "VARCHAR(20)"),
    ("devices", "config_revision", "INTEGER"),
    ("devices", "outputs", "TEXT"),
    ("devices", "zone_map", "TEXT"),
    ("devices", "notes", "TEXT"),
    ("devices", "checklist", "TEXT"),
    # Experience Lab — directed definitions + publication
    ("experiences", "kind", "VARCHAR(16)"),
    ("experiences", "status", "VARCHAR(16)"),
    ("experiences", "enabled", "BOOLEAN"),
    ("experiences", "version", "INTEGER"),
    ("experiences", "definition", "TEXT"),
    ("experiences", "published_definition", "TEXT"),
    ("experiences", "history", "TEXT"),
    ("experiences", "tags", "TEXT"),
    ("experiences", "intensity", "VARCHAR(20)"),
    ("experiences", "sync_state", "VARCHAR(20)"),
    # Sprint 5 — audio subsystem
    ("media_assets", "sample_rate", "INTEGER"),
    ("media_assets", "channels", "INTEGER"),
    ("media_assets", "audio_bus", "VARCHAR(24)"),
    ("media_assets", "default_gain", "INTEGER"),
    ("media_assets", "is_dialogue", "BOOLEAN"),
    ("characters", "acoustic_profile", "TEXT"),
    # Asset revision workflow — prior file content retained for rollback
    ("media_assets", "revision_history", "TEXT"),
]


def run_migrations():
    """Apply additive columns missing from the live database."""
    engine = db.engine
    insp = inspect(engine)
    existing = {}
    for table, col, _ in ADDITIVE_COLUMNS:
        if table not in existing:
            existing[table] = {c["name"] for c in insp.get_columns(table)}
        if col not in existing[table]:
            sql_type = next(t for t_, c_, t in ADDITIVE_COLUMNS
                            if t_ == table and c_ == col)
            with engine.begin() as conn:
                conn.execute(text(
                    f"ALTER TABLE {table} ADD COLUMN {col} {sql_type}"))
            existing[table].add(col)
