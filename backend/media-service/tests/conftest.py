"""
Fixtures for the upload flow. No Azure and no database are needed: blob storage
is an in-memory container, and the repository is an in-memory stand-in. Set
TEST_DATABASE_URL to run the same HTTP tests against a real, throwaway Postgres
as well (its SQL and advisory lock are only exercised there).
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.dirname(HERE), os.path.join(HERE, "..", "..", "common-service")]

# Set before the app is imported: Config reads these once, and its defaults
# point at real services.
os.environ["AZURE_BLOB_CONTAINER_URL"] = "http://127.0.0.1:1/fake-container?sig=fake"
os.environ["AZURE_BLOB_ACCOUNT_URL"] = "http://127.0.0.1:1"
os.environ["AZURE_BLOB_SAS_TOKEN"] = ""
os.environ["DATABASE_URL"] = os.environ.get("TEST_DATABASE_URL") or "postgresql://nobody@127.0.0.1:1/none"

import uuid

import pytest
from flask import Flask

import db
from app import controllers  # noqa: F401
from app.controllers import upload_controller
from app.controllers.files_controller import files_bp
from app.services import azure_storage_service

from fakes import FakeContainer, FakeDatabase

SCHEMA = """
CREATE TABLE IF NOT EXISTS interviews (id uuid PRIMARY KEY);
CREATE TABLE IF NOT EXISTS interview_sessions (
    id uuid PRIMARY KEY, interview_id uuid REFERENCES interviews, question_id text,
    question_text text, question_type text, candidate_response text, response_duration int,
    started_at timestamptz, completed_at timestamptz, metadata jsonb, created_at timestamptz);
CREATE TABLE IF NOT EXISTS media_files (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(), interview_id uuid NOT NULL,
    session_id uuid REFERENCES interview_sessions, file_type varchar(50) NOT NULL,
    blob_name text, storage_uri text, file_size bigint, duration int, mime_type varchar(255),
    checksum varchar(255), expected_total int, received_indices int[], status varchar(50),
    metadata jsonb, created_at timestamptz DEFAULT now(), updated_at timestamptz DEFAULT now(),
    deleted_at timestamptz);
"""


@pytest.fixture
def container(monkeypatch):
    fake = FakeContainer()
    monkeypatch.setattr(azure_storage_service, "_container_client", lambda: fake)
    return fake


class PostgresDatabase:
    def __init__(self):
        from sqlalchemy import create_engine, text
        from sqlalchemy.orm import sessionmaker
        self.text = text
        self.engine = create_engine(os.environ["TEST_DATABASE_URL"], pool_size=5, max_overflow=0)
        with self.engine.begin() as conn:
            conn.exec_driver_sql(SCHEMA)
        db.DBFactory._engine = self.engine
        db.DBFactory._SessionFactory = sessionmaker(bind=self.engine)

    def new_interview(self):
        interview_id = str(uuid.uuid4())
        with self.engine.begin() as conn:
            conn.execute(self.text("INSERT INTO interviews VALUES (:i)"), {"i": interview_id})
        return interview_id

    def rows(self, interview_id):
        with self.engine.connect() as conn:
            return [dict(r) for r in conn.execute(
                self.text("SELECT * FROM media_files WHERE interview_id = CAST(:i AS uuid) ORDER BY created_at"),
                {"i": interview_id}).mappings()]


@pytest.fixture(params=["fake-db", "postgres"])
def database(request, monkeypatch):
    if request.param == "fake-db":
        fake = FakeDatabase()
        monkeypatch.setattr(upload_controller, "UnitOfWork", fake.unit_of_work)
        monkeypatch.setattr(upload_controller, "MediaRepository", fake.repository)
        return fake
    if not os.environ.get("TEST_DATABASE_URL"):
        pytest.skip("postgres variant NOT RUN: set TEST_DATABASE_URL to a throwaway database")
    return PostgresDatabase()


def make_app(use_azure, upload_folder):
    app = Flask("media-test")
    app.config.update(USE_AZURE_STORAGE=use_azure, UPLOAD_FOLDER=str(upload_folder))
    app.register_blueprint(upload_controller.upload_bp)
    app.register_blueprint(files_bp)
    return app


@pytest.fixture(params=["azure", "local"])
def app(request, container, tmp_path):
    return make_app(request.param == "azure", tmp_path / "uploads")
