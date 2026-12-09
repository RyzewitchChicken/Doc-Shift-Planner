import os
from flask import Flask
from flask_login import LoginManager

from app.config import Config
from app.models import ShiftTypeConfig, User, db

login_manager = LoginManager()
login_manager.login_view = "auth.login"
login_manager.login_message = "Inicia sesión para acceder."
login_manager.login_message_category = "warning"


@login_manager.user_loader
def load_user(user_id: str):
    return db.session.get(User, int(user_id))


def seed_defaults() -> None:
    """Insert default shift types and initial admin user if missing."""
    default_shifts = [
        {
            "code": "M",
            "name": "Mañana",
            "start_time": "08:00",
            "end_time": "14:00",
            "hours": 6,
            "weekday_required": 1,
            "weekend_holiday_required": 0,
            "color": "#0d6efd",
        },
        {
            "code": "T",
            "name": "Tarde",
            "start_time": "14:00",
            "end_time": "20:00",
            "hours": 6,
            "weekday_required": 1,
            "weekend_holiday_required": 0,
            "color": "#fd7e14",
        },
        {
            "code": "D",
            "name": "Día",
            "start_time": "08:00",
            "end_time": "20:00",
            "hours": 12,
            "weekday_required": 0,
            "weekend_holiday_required": 1,
            "color": "#198754",
        },
        {
            "code": "N",
            "name": "Noche",
            "start_time": "20:00",
            "end_time": "08:00",
            "hours": 12,
            "weekday_required": 1,
            "weekend_holiday_required": 1,
            "color": "#6f42c1",
        },
    ]

    for item in default_shifts:
        if not db.session.get(ShiftTypeConfig, item["code"]):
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

    db.session.commit()


def create_app(test_config: dict | None = None) -> Flask:
    app = Flask(__name__, instance_relative_config=True)
    app.config.from_object(Config)
    if test_config:
        app.config.update(test_config)

    os.makedirs(app.instance_path, exist_ok=True)

    db.init_app(app)
    login_manager.init_app(app)

    from app.routes.auth import auth_bp
    from app.routes.dashboard import dashboard_bp
    from app.routes.doctors import doctors_bp
    from app.routes.settings import settings_bp
    from app.routes.swaps import swaps_bp

    app.register_blueprint(auth_bp)
    app.register_blueprint(dashboard_bp)
    app.register_blueprint(doctors_bp)
    app.register_blueprint(settings_bp)
    app.register_blueprint(swaps_bp)

    with app.app_context():
        db.create_all()
        seed_defaults()

    return app
