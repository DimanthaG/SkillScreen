"""Runs the service against SQLite and a fake Azure store; no external services."""
import os
import sys
import uuid

import pytest
from sqlalchemy import TypeDecorator, Uuid, create_engine, event
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker

SERVICE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, SERVICE_DIR)
sys.path.append(os.path.join(SERVICE_DIR, '..', 'common-service'))  # after: it also has `services`

from db import DBFactory  # noqa: E402


@compiles(JSONB, 'sqlite')
def _jsonb_on_sqlite(element, compiler, **kw):
    return 'JSON'


class _Uuid(TypeDecorator):
    """Postgres accepts UUIDs as strings (the services rely on it); SQLite needs objects."""
    impl = Uuid
    cache_ok = True

    def process_bind_param(self, value, dialect):
        return uuid.UUID(value) if isinstance(value, str) else value



@pytest.fixture
def db(tmp_path, monkeypatch):
    """Fresh database behind DBFactory; db.queries collects every statement."""
    import interview  # noqa: F401  (its import-time DBFactory.init must run first)
    from models.candidate import Candidate
    from models.interview import Interview
    from models.job_position import JobPosition

    engine = create_engine(f"sqlite:///{tmp_path / 'test.db'}")
    for model in (Candidate, Interview, JobPosition):
        for column in model.__table__.columns:
            if isinstance(column.type, UUID):
                column.type = _Uuid()
        model.__table__.create(engine)

    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(DBFactory, '_engine', engine)
    monkeypatch.setattr(DBFactory, '_SessionFactory', factory)

    factory.queries = []
    event.listen(engine, 'before_cursor_execute',
                 lambda conn, cursor, statement, *a: factory.queries.append(statement))
    yield factory
    engine.dispose()


@pytest.fixture
def client(db):
    from fastapi.testclient import TestClient
    import interview

    with TestClient(interview.app) as test_client:
        yield test_client
