"""Magic Mirror Studio — Flask application factory."""

import os
import sys
from pathlib import Path

# Allow `python studio/app.py` as well as `python -m studio.app`.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    __package__ = "studio"

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

from flask import Flask

from .config import Config
from .extensions import db, migrate
from shared import constants as C


def create_app(config_object=Config):
    app = Flask(__name__)
    app.config.from_object(config_object)

    db.init_app(app)
    migrate.init_app(app, db)

    from . import models  # noqa: F401  (register models for migrations)

    from .routes.main import bp as main_bp
    from .routes.characters import bp as characters_bp
    from .routes.media import bp as media_bp
    from .routes.experiences import bp as experiences_bp
    from .routes.devices import bp as devices_bp
    from .routes.diagnostics import bp as diagnostics_bp
    from .routes.settings_page import bp as settings_bp
    from .routes.mobile import bp as mobile_bp
    from .routes.control import bp as control_bp
    from .routes.lighting import bp as lighting_bp
    from .routes.esp32 import bp as esp32_bp
    from .routes.audio import bp as audio_bp

    app.register_blueprint(main_bp)
    app.register_blueprint(characters_bp, url_prefix="/characters")
    app.register_blueprint(media_bp, url_prefix="/media")
    app.register_blueprint(experiences_bp, url_prefix="/experiences")
    app.register_blueprint(devices_bp, url_prefix="/devices")
    app.register_blueprint(diagnostics_bp, url_prefix="/diagnostics")
    app.register_blueprint(settings_bp, url_prefix="/settings")
    app.register_blueprint(mobile_bp, url_prefix="/mobile")
    app.register_blueprint(control_bp, url_prefix="/api")
    app.register_blueprint(lighting_bp, url_prefix="/lighting")
    app.register_blueprint(esp32_bp, url_prefix="/esp32")
    app.register_blueprint(audio_bp, url_prefix="/audio")
    from .routes.interaction import bp as interaction_bp
    app.register_blueprint(interaction_bp, url_prefix="/interaction")
    from .routes.health import bp as health_bp
    app.register_blueprint(health_bp, url_prefix="/health")
    from .routes.reports import bp as reports_bp
    app.register_blueprint(reports_bp, url_prefix="/reports")

    @app.context_processor
    def inject_globals():
        return {
            "app_name": C.APP_NAME,
            "app_subtitle": C.APP_SUBTITLE,
            "version": C.VERSION,
            "studio_env": app.config.get("ENV", "development"),
        }

    with app.app_context():
        db.create_all()
        from .migrate_db import run_migrations
        run_migrations()
        Path(app.config["STORAGE_DIR"]).mkdir(parents=True, exist_ok=True)
        from .seed import seed
        seed()
        from .services.events import log_event
        log_event("studio_startup", f"{C.APP_NAME} {C.VERSION} started",
                  data={"env": app.config.get("ENV")})

    return app


if __name__ == "__main__":
    application = create_app()
    application.run(
        host=application.config["HOST"],
        port=application.config["PORT"],
        debug=application.config["DEBUG"],
    )
