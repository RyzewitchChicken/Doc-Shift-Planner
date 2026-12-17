import os
from flask import Flask
from flask_login import LoginManager
from sqlalchemy import text
from werkzeug.middleware.proxy_fix import ProxyFix

from app.config import Config
from app.models import ShiftTypeConfig, User, db, ensure_doctor_restrictions
from app.scheduling.constants import OFFICIAL_SHIFT_DEFS

login_manager = LoginManager()
login_manager.login_view = "auth.login"
login_manager.login_message = "Inicia sesión para acceder."
login_manager.login_message_category = "warning"


@login_manager.user_loader
def load_user(user_id: str):
    return db.session.get(User, int(user_id))


def seed_defaults() -> None:
    """Upsert official shift types, ensure doctor restriction defaults, and create initial admin."""
    for item in OFFICIAL_SHIFT_DEFS:
        existing = db.session.get(ShiftTypeConfig, item["code"])
        if existing:
            existing.name = item["name"]
            existing.start_time = item["start_time"]
            existing.end_time = item["end_time"]
            existing.hours = item["hours"]
            existing.weekday_required = item["weekday_required"]
            existing.weekend_holiday_required = item["weekend_holiday_required"]
            existing.color = item["color"]
        else:
            db.session.add(ShiftTypeConfig(**item))

    admin_exists = User.query.filter_by(role="admin").first()
    if not admin_exists:
        admin = User(
            name="Coordinador",
            email="admin@hospital.local",
            role="admin",
            is_active_doctor=False,
        )
        admin.set_password("admin123")
        db.session.add(admin)

    for doc in User.query.filter_by(role="doctor").all():
        ensure_doctor_restrictions(doc)

    db.session.commit()


def ensure_schema_updates() -> None:
    """Idempotently add new columns to existing SQLite tables without losing data."""
    if db.engine.dialect.name != "sqlite":
        return
    with db.engine.begin() as conn:
        if db.engine.url.database and db.engine.url.database != ":memory:":
            conn.execute(text("PRAGMA journal_mode=WAL"))
        rule_cols = {
            row[1] for row in conn.execute(text("PRAGMA table_info(doctor_profile_rule)")).fetchall()
        }
        if rule_cols and "morning_only" not in rule_cols:
            conn.execute(
                text(
                    "ALTER TABLE doctor_profile_rule "
                    "ADD COLUMN morning_only BOOLEAN NOT NULL DEFAULT 0"
                )
            )
        if rule_cols and "guard_target_days" not in rule_cols:
            conn.execute(
                text("ALTER TABLE doctor_profile_rule ADD COLUMN guard_target_days INTEGER")
            )

        quota_cols = {
            row[1] for row in conn.execute(text("PRAGMA table_info(doctor_shift_quota)")).fetchall()
        }
        if quota_cols and "allowed_weekdays" not in quota_cols:
            conn.execute(
                text("ALTER TABLE doctor_shift_quota ADD COLUMN allowed_weekdays VARCHAR(32)")
            )

        for tbl in ("draft_shift_assignment", "shift_assignment"):
            cols = {row[1] for row in conn.execute(text(f"PRAGMA table_info({tbl})")).fetchall()}
            if cols and "extra_shift_code" not in cols:
                conn.execute(text(f"ALTER TABLE {tbl} ADD COLUMN extra_shift_code VARCHAR(8)"))
            if tbl == "draft_shift_assignment" and cols:
                if "batch_group_id" not in cols:
                    conn.execute(text("ALTER TABLE draft_shift_assignment ADD COLUMN batch_group_id VARCHAR(40)"))
                if "batch_weekdays" not in cols:
                    conn.execute(text("ALTER TABLE draft_shift_assignment ADD COLUMN batch_weekdays VARCHAR(32)"))

        unavail_cols = {
            row[1] for row in conn.execute(text("PRAGMA table_info(unavailability)")).fetchall()
        }
        if unavail_cols and "part_time_hours" not in unavail_cols:
            conn.execute(text("ALTER TABLE unavailability ADD COLUMN part_time_hours INTEGER"))


def create_app(test_config: dict | None = None) -> Flask:
    app = Flask(__name__, instance_relative_config=True)
    app.config.from_object(Config)
    if test_config:
        app.config.update(test_config)

    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)
    os.makedirs(app.instance_path, exist_ok=True)
    db_uri = app.config.get("SQLALCHEMY_DATABASE_URI", "")
    if db_uri.startswith("sqlite:///") and not db_uri.endswith(":memory:"):
        db_dir = os.path.dirname(db_uri[len("sqlite:///") :])
        if db_dir:
            os.makedirs(db_dir, exist_ok=True)

    db.init_app(app)
    login_manager.init_app(app)

    from app.routes.auth import auth_bp
    from app.routes.dashboard import dashboard_bp
    from app.routes.doctors import doctors_bp
    from app.routes.planning import planning_bp
    from app.routes.settings import settings_bp
    from app.routes.swaps import swaps_bp

    app.register_blueprint(auth_bp)
    app.register_blueprint(dashboard_bp)
    app.register_blueprint(doctors_bp)
    app.register_blueprint(planning_bp)
    app.register_blueprint(settings_bp)
    app.register_blueprint(swaps_bp)

    @app.get("/healthz")
    def healthz():
        return {"status": "ok"}, 200

    with app.app_context():
        db.create_all()
        ensure_schema_updates()
        seed_defaults()

    return app
