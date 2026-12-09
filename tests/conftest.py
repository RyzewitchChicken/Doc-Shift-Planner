import pytest

from app import create_app
from app.models import db


@pytest.fixture
def app(tmp_path):
    db_file = tmp_path / "test_scheduler.db"
    application = create_app(
        {
            "TESTING": True,
            "SQLALCHEMY_DATABASE_URI": f"sqlite:///{db_file}",
            "SECRET_KEY": "test-secret",
        }
    )
    with application.app_context():
        yield application
        db.session.remove()


@pytest.fixture
def client(app):
    return app.test_client()
