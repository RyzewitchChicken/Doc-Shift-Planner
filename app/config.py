import os

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def _resolve_database_uri(env: dict[str, str] | None = None) -> str:
    """Resolve SQLite path: explicit DATABASE_URL > Railway Volume mount > local instance/scheduler.db."""
    source = os.environ if env is None else env
    explicit_url = (source.get("DATABASE_URL") or "").strip()
    if explicit_url:
        return explicit_url
    volume_mount = (source.get("RAILWAY_VOLUME_MOUNT_PATH") or "").strip()
    if volume_mount:
        return "sqlite:///" + os.path.join(volume_mount, "scheduler.db")
    return "sqlite:///" + os.path.join(BASE_DIR, "instance", "scheduler.db")


class Config:
    SECRET_KEY = os.environ.get("SECRET_KEY", "dev-secret-key-planificador-turnos")
    SQLALCHEMY_DATABASE_URI = _resolve_database_uri()
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    SQLALCHEMY_ENGINE_OPTIONS = {"connect_args": {"timeout": 30}}
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    SESSION_COOKIE_SECURE = (
        bool(os.environ.get("RAILWAY_ENVIRONMENT") or os.environ.get("RAILWAY_PUBLIC_DOMAIN"))
        or os.environ.get("SESSION_COOKIE_SECURE", "").lower() == "true"
    )
