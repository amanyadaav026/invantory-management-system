
import os
import tempfile

import pytest


@pytest.fixture
def app(monkeypatch):
    temp_dir = tempfile.TemporaryDirectory()

    test_db = os.path.join(temp_dir.name, "test_inventory.db")
    test_backup_dir = os.path.join(temp_dir.name, "backups")

    monkeypatch.setenv("DATABASE_PATH", test_db)
    monkeypatch.setenv("BACKUP_DIR", test_backup_dir)

    import app as stocktrack_app

    monkeypatch.setattr(
        stocktrack_app,
        "DATABASE_PATH",
        test_db
    )
    monkeypatch.setattr(
        stocktrack_app,
        "BACKUP_DIR",
        test_backup_dir
    )
    with stocktrack_app.app.app_context():
        stocktrack_app.init_db()

    stocktrack_app.app.config.update(
        TESTING=True,
        WTF_CSRF_ENABLED=False
    )

    yield stocktrack_app.app

    temp_dir.cleanup()


@pytest.fixture
def client(app):
    return app.test_client()