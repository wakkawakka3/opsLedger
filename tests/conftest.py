from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app.config import settings
from app.database.connection import build_engine, get_db, init_db
from app.database.seed import seed_database
from app.main import app


@pytest.fixture()
def temp_db_engine(tmp_path):
    db_file = tmp_path / "opsledger_test.db"
    engine = build_engine(f"sqlite:///{db_file.as_posix()}")
    init_db(engine)
    session_factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    with session_factory() as db:
        seed_database(db)
    yield engine, session_factory
    engine.dispose()


@pytest.fixture()
def db_session(temp_db_engine):
    _engine, session_factory = temp_db_engine
    session = session_factory()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture()
def api_client(temp_db_engine, monkeypatch):
    _engine, session_factory = temp_db_engine
    monkeypatch.setattr(settings, "chaos_base_backoff_seconds", 0.01)
    monkeypatch.setattr(settings, "gemini_api_key", "")

    def _override_get_db():
        db = session_factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _override_get_db
    with TestClient(app) as client:
        yield client
    app.dependency_overrides.clear()
