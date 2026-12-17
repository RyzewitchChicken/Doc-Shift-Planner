import os

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def _normalize_database_url(url: str) -> str:
    """Normalize Render PostgreSQL URLs to use psycopg3 while preserving SQLite URIs."""
    cleaned = (url or "").strip()
    if cleaned.startswith("postgres://"):
        return "postgresql+psycopg://" + cleaned[len("postgres://") :]
    if cleaned.startswith("postgresql://"):
        return "postgresql+psycopg://" + cleaned[len("postgresql://") :]
    return cleaned


class Config:
    SECRET_KEY = os.environ.get("SECRET_KEY", "dev-secret-key-planificador-turnos")
    SQLALCHEMY_DATABASE_URI = _normalize_database_url(
        os.environ.get("DATABASE_URL")
        or ("sqlite:///" + os.path.join(BASE_DIR, "instance", "scheduler.db"))
    )
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    SQLALCHEMY_ENGINE_OPTIONS = {"pool_pre_ping": True}
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    SESSION_COOKIE_SECURE = (
        os.environ.get("RENDER", "").lower() == "true"
        or os.environ.get("SESSION_COOKIE_SECURE", "").lower() == "true"
    )
