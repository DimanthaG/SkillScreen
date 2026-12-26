import asyncio
import threading

from sqlalchemy import event, update

from controllers import orchestration_controller as controller
from db import DBFactory, UnitOfWork
from repositories import orchestration_repository as tables


def track_connections():
    opened = []
    event.listen(DBFactory._engine, "connect", lambda dbapi_connection, record: opened.append(dbapi_connection))
    DBFactory._engine.dispose()
    return opened


def test_lost_connection_does_not_break_later_requests(env):
    env.seed()
    opened = track_connections()

    async def scenario(client):
        url = f"/interviews/{env.interview_id}/summary"
        assert (await client.get(url)).status_code == 200
        for connection in opened:
            connection.close()
        return [(await client.get(url)).status_code for _ in range(3)]

    assert env.run(scenario) == [200, 200, 200]


def test_no_connection_stays_checked_out(env):
    env.seed()

    async def scenario(client):
        for number in range(1, 8):
            response = await client.post(f"/interviews/{env.interview_id}/next-question",
                                         json={"previous_response": "I built it", "question_number": number})
            assert response.status_code == 200
        assert (await client.get(f"/interviews/start/{env.interview_id}")).status_code == 200
        # A read-only request must not leave a transaction open either
        assert (await client.get(f"/interviews/{env.interview_id}/summary")).status_code == 200

    env.run(scenario)
    assert DBFactory._engine.pool.checkedout() == 0


def test_no_session_is_held_across_http_calls(env):
    env.seed({"coding_question": {"title": "Sum", "test_cases": []}})
    held = []

    async def hook(request):
        held.append(DBFactory._engine.pool.checkedout())

    env.upstream.hook = hook

    async def scenario(client):
        await client.get(f"/interviews/start/{env.interview_id}")
        await client.post(f"/interviews/{env.interview_id}/submit-code",
                          json={"languageId": 71, "sourceCode": "print(1)"})
        await client.post(f"/interviews/{env.interview_id}/next-question",
                          json={"previous_response": "yes", "question_number": 1})

    env.run(scenario)
    assert held and set(held) == {0}


def test_database_work_does_not_block_other_requests(env):
    env.seed()
    # Two requests must be inside the database at once, or the barrier breaks
    barrier = threading.Barrier(2)
    met = []

    def meet(*args):
        try:
            barrier.wait(timeout=5)
            met.append(True)
        except threading.BrokenBarrierError:
            met.append(False)

    event.listen(DBFactory._engine, "before_cursor_execute", meet)

    async def scenario(client):
        url = f"/interviews/{env.interview_id}/summary"
        await asyncio.gather(client.get(url), client.get(url))

    env.run(scenario)
    assert met == [True, True]


def in_flight_together(env, paths):
    """Make each of `paths` wait until all of them have been requested."""
    arrived, everyone, timed_out = set(), asyncio.Event(), []

    async def hook(request):
        if request.url.path not in paths:
            return
        arrived.add(request.url.path)
        if arrived == paths:
            everyone.set()
        try:
            await asyncio.wait_for(everyone.wait(), timeout=2)
        except asyncio.TimeoutError:
            timed_out.append(request.url.path)

    env.upstream.hook = hook
    return timed_out


def test_start_interview_runs_independent_calls_together(env):
    env.seed()
    timed_out = in_flight_together(env, {"/candidates", "/jobs", "/difficulty/assess"})

    async def scenario(client):
        return (await client.get(f"/interviews/start/{env.interview_id}")).json()["data"]

    data = env.run(scenario)
    assert not timed_out
    assert (data["session_id"], data["first_question"], data["coding_question"]["title"]) == ("session_1", "Why?", "Sum")
    saved = env.interview()
    assert saved["status"] == "in_progress"
    assert saved["settings"]["text_service_session_id"] == "session_1"
    assert saved["settings"]["coding_question"]["title"] == "Sum"


def test_start_interview_fallback_has_no_coding_question(env):
    env.seed()
    env.upstream.failing = {"/candidates"}

    async def scenario(client):
        return (await client.get(f"/interviews/start/{env.interview_id}")).json()["data"]

    data = env.run(scenario)
    assert data["session_id"] == env.interview_id
    assert data["coding_question"] is None
    assert "coding_question" not in env.interview()["settings"]


def test_submit_code_keeps_settings_written_while_code_ran(env):
    env.seed({"coding_question": {"title": "Sum", "test_cases": []}})

    async def hook(request):
        with UnitOfWork() as uow:
            uow.session.execute(update(tables.interviews_table).values(
                settings={"coding_question": {"title": "Sum"}, "coding_attempts": [{"result": "earlier"}]}))

    env.upstream.hook = hook

    async def scenario(client):
        return await client.post(f"/interviews/{env.interview_id}/submit-code",
                                 json={"languageId": 71, "sourceCode": "print(1)"})

    assert env.run(scenario).status_code == 200
    attempts = env.interview()["settings"]["coding_attempts"]
    assert [attempt["result"] for attempt in attempts] == ["earlier", {"ok": True}]


def test_analyses_run_concurrently_and_fail_independently(env, monkeypatch):
    env.seed({"text_service_session_id": "session_1"})
    # The real query uses a PostgreSQL cast
    monkeypatch.setattr(controller.OrchestrationRepository, "get_media_file_by_interview_id",
                        lambda self, interview_id: {"id": "m1", "storage_uri": "/u/v.mp4"})
    paths = {"/process-interview-audio", "/analyze-url", "/api/interviews/session_1/summary"}
    timed_out = in_flight_together(env, paths)
    env.upstream.failing = {"/process-interview-audio"}

    async def scenario(client):
        return (await client.post(f"/interviews/trigger-analyses/{env.interview_id}")).json()["data"]

    data = env.run(scenario)
    assert not timed_out
    assert list(data["analyses"]) == ["audio", "video", "text"]
    assert [a["status"] for a in data["analyses"].values()] == ["error", "success", "success"]
    assert (data["summary"]["successful"], data["summary"]["failed"]) == (2, 1)
    assert [e["service"] for e in data["summary"]["errors"]] == ["audio-ai"]
