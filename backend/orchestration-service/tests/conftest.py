import asyncio
import json
import os
import sys
import uuid

import httpx
import pytest
from sqlalchemy import JSON, String, insert, select

SERVICE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [SERVICE_DIR, os.path.join(os.path.dirname(SERVICE_DIR), "common-service")]
os.environ["LOG_TO_FILE"] = "false"
os.environ["ENABLE_SEQ"] = "false"
# Only so that importing the controller never needs a real database
os.environ["DATABASE_URL"] = "sqlite://"

from fastapi import FastAPI  # noqa: E402

from db import DBFactory, UnitOfWork  # noqa: E402
from repositories import orchestration_repository as tables  # noqa: E402
from controllers import orchestration_controller as controller  # noqa: E402

# The production tables use PostgreSQL types; store them as plain types on SQLite
for table in tables.metadata.tables.values():
    for column in table.columns:
        type_name = type(column.type).__name__
        if type_name == "UUID":
            column.type = String()
        elif type_name == "JSONB":
            column.type = JSON()


class Upstream:
    """Fake downstream services. `hook` runs before each reply."""

    def __init__(self):
        self.calls = []
        self.hook = None
        self.failing = set()

    async def __call__(self, request):
        path = request.url.path
        self.calls.append(path)
        if self.hook:
            await self.hook(request)
        if path in self.failing:
            return httpx.Response(500, text="boom")
        replies = {
            "/resumes/parse": {"success": True, "data": {"name": "Ada", "skills": ["python"]}},
            "/candidates": {"candidate_id": "c1"},
            "/jobs": {"job_id": "j1"},
            "/interviews/start": {"session_id": "session_1", "first_question": "Why?"},
            "/difficulty/assess": {"difficulty": "easy"},
            "/questions/generate": {"data": {"title": "Sum", "test_cases": []}},
        }
        return httpx.Response(200, json=replies.get(path, {"ok": True}))


class Env:
    def __init__(self, upstream):
        self.upstream = upstream
        self.app = FastAPI()
        self.app.include_router(controller.router)
        self.candidate_id = str(uuid.uuid4())
        self.interview_id = str(uuid.uuid4())

    def seed(self, settings=None):
        with UnitOfWork() as uow:
            uow.session.execute(insert(tables.candidates_table).values(
                id=self.candidate_id, full_name="Ada", email="ada@example.test",
                resume_url="http://blob.test/resume.pdf"))
            uow.session.execute(insert(tables.interviews_table).values(
                id=self.interview_id, candidate_id=self.candidate_id,
                status="scheduled", settings=settings or {}))

    def interview(self):
        with UnitOfWork() as uow:
            query = select(tables.interviews_table).where(tables.interviews_table.c.id == self.interview_id)
            return dict(uow.session.execute(query).fetchone()._mapping)

    def run(self, scenario):
        async def main():
            transport = httpx.ASGITransport(app=self.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                return await scenario(client)

        return asyncio.run(main())


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'app.db'}")
    DBFactory.init()
    tables.metadata.create_all(DBFactory._engine)
    upstream = Upstream()
    monkeypatch.setattr(controller.orchestration_service, "client",
                        httpx.AsyncClient(transport=httpx.MockTransport(upstream)))
    yield Env(upstream)
    DBFactory._engine.dispose()
