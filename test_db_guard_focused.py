"""Focused regression tests for database guard."""
import os
import tempfile

import pytest

import db


def test_configured_taskcoin_db_path_protected(monkeypatch):
    # Use the original app db path
    app = db._ORIGINAL_APP_DB_PATH
    monkeypatch.setattr(db, "DB_PATH", app)
    with pytest.raises(RuntimeError):
        with db.get_connection():
            pass


def test_default_task_coin_db_protected(monkeypatch):
    app = db._ORIGINAL_APP_DB_PATH
    monkeypatch.setattr(db, "DB_PATH", "task_coin.db")
    # Also test with resolved app path
    with pytest.raises(RuntimeError):
        with db.get_connection():
            pass


def test_explicit_db_path_to_protected_db_rejected():
    app = db._ORIGINAL_APP_DB_PATH
    with pytest.raises(RuntimeError):
        with db.get_connection(db_path=app):
            pass


def test_symlink_to_protected_db_rejected(tmp_path):
    app = db._ORIGINAL_APP_DB_PATH
    link = tmp_path / "link.db"
    try:
        os.symlink(app, link)
    except Exception:
        pytest.skip("symlink not supported")
    with pytest.raises(RuntimeError):
        with db.get_connection(db_path=str(link)):
            pass


def test_isolated_tmp_path_db_allowed(tmp_path):
    p = str((tmp_path / "isolated.db").absolute())
    with db.get_connection(p) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS t(x INTEGER)")
    assert os.path.exists(p)


def test_fixture_mutated_db_path_does_not_replace_protected_path(monkeypatch):
    # Even if DB_PATH is mutated to something else, guard uses preserved path
    app = db._ORIGINAL_APP_DB_PATH
    monkeypatch.setattr(db, "DB_PATH", "/tmp/fake.db")
    # Try to connect to app db explicitly - should be rejected
    with pytest.raises(RuntimeError):
        with db.get_connection(db_path=app):
            pass
