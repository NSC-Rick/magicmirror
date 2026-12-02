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
