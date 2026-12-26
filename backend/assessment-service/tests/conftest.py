"""SQLite stand-in for the PostgreSQL schema, so tests need no external services."""
import json
import os
import sqlite3
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

SERVICE_DIR = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(SERVICE_DIR), str(SERVICE_DIR.parent / "common-service")]
os.environ.setdefault("DATABASE_URL", "sqlite://")
os.environ["GROQ_API_KEY"] = ""

from sqlalchemy import Column, Integer, MetaData, String, Table, create_engine, event
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.sql import sqltypes

from db import DBFactory
from repositories import assessment_repository as repo_module


@compiles(JSONB, "sqlite")
def _jsonb(type_, compiler, **kw):
    return "TEXT"


sqlite3.register_adapter(uuid.UUID, str)


def _jsonb_typeof(value):
    if value is None:
        return None
    return {list: "array", dict: "object", str: "string", type(None): "null"}.get(type(json.loads(value)), "number")


proctoring = Table(
    "proctoring_events", MetaData(),
    *[Column(n, String) for n in ("id", "interview_id", "session_id", "event_type", "severity",
                                  "description", "rule_id", "evidence", "reviewed_by",
                                  "reviewed_at", "created_at")],
    Column("event_time_ms", Integer), Column("flagged_for_review", Integer),
)


class Database:
    def __init__(self, engine):
        self.engine = engine
        self.statements = []
        self.connections_out = 0

    def add_interview(self, sessions=2, services=repo_module.REQUIRED_SERVICES, age_minutes=10,
                      settings=None, template_questions=None, coding=False, session_done=True):
        interview_id = uuid.uuid4()
        done = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=age_minutes)
        template_id = uuid.uuid4() if template_questions is not None else None
        with self.engine.begin() as conn:
            if template_id:
                conn.execute(repo_module.interview_templates_table.insert().values(
                    id=template_id, questions=template_questions))
            conn.execute(repo_module.interviews_table.insert().values(
                id=interview_id, status="completed", completed_at=done,
                settings=settings or {}, template_id=template_id))
            session_ids = []
            for n in range(sessions):
                session_id = uuid.uuid4()
                session_ids.append(session_id)
                conn.execute(repo_module.interview_sessions_table.insert().values(
                    id=session_id, interview_id=interview_id, question_id=f"q{n}",
                    completed_at=done if session_done else None, created_at=done))
                for service in services:
                    self._analysis(conn, interview_id, session_id, service)
            if coding:
                self._analysis(conn, interview_id, None, repo_module.CODING_SERVICE)
        self.statements.clear()
        return str(interview_id), [str(s) for s in session_ids]

    def _analysis(self, conn, interview_id, session_id, service):
        conn.execute(repo_module.ai_analysis_table.insert().values(
            id=uuid.uuid4(), interview_id=interview_id, session_id=session_id,
            service_name=service, raw_results={}, created_at=datetime.now()))

    def assessment_count(self):
        with self.engine.connect() as conn:
            return len(conn.execute(repo_module.assessments_table.select()).fetchall())


@pytest.fixture
def database(tmp_path, monkeypatch):
    # SQLite has no UUID type: bind values as plain text
    monkeypatch.setattr(sqltypes.Uuid, "bind_processor", lambda self, dialect: None)
    monkeypatch.setattr(sqltypes.Uuid, "result_processor", lambda self, dialect, coltype: None)
    monkeypatch.setattr(sqltypes.Uuid, "literal_processor", lambda self, dialect: None)

    engine = create_engine(f"sqlite:///{tmp_path}/test.db", connect_args={"check_same_thread": False})
    db = Database(engine)

    @event.listens_for(engine, "connect")
    def _functions(connection, record):
        connection.create_function("jsonb_typeof", 1, _jsonb_typeof)
        connection.create_function("jsonb_array_length", 1, lambda v: len(json.loads(v)))

    @event.listens_for(engine, "before_cursor_execute")
    def _record(conn, cursor, statement, *args):
        db.statements.append(statement)

    @event.listens_for(engine, "checkout")
    def _out(*args):
        db.connections_out += 1

    @event.listens_for(engine, "checkin")
    def _in(*args):
        db.connections_out -= 1

    repo_module.metadata.create_all(engine)
    proctoring.create(engine)
    monkeypatch.setattr(DBFactory, "_engine", engine)
    monkeypatch.setattr(DBFactory, "_SessionFactory", sessionmaker(bind=engine))
    yield db
    engine.dispose()
