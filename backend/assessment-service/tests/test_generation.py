import asyncio
import time

import pytest

from config.settings import settings
from controllers import assessment_controller
from scheduler.scheduler import AssessmentScheduler
from services.assessment_service import AssessmentService

RECOMMENDATION = {"recommendation": "No Hire", "summary": "s", "reasoning": "r"}


def slow_llm(service, delay=0.2, on_call=lambda: None):
    def recommend(**kwargs):
        on_call()
        time.sleep(delay)
        return dict(RECOMMENDATION)
    service.llm_service.generate_final_recommendation = recommend
    return service


def test_no_connection_held_during_llm_or_leaked(database):
    interview_id, _ = database.add_interview()
    held = []
    service = slow_llm(AssessmentService(), 0, lambda: held.append(database.connections_out))

    result = asyncio.run(service.generate_assessment(interview_id))

    assert result["status"] == "success"
    assert held == [0]
    assert database.connections_out == 0


def test_partial_assessment_releases_connection(database):
    interview_id, session_ids = database.add_interview(services=("text-service",), age_minutes=60)
    service = slow_llm(AssessmentService(), 0)

    assert asyncio.run(service.generate_assessment(interview_id))["status"] == "success"
    assert database.connections_out == 0


def test_event_loop_keeps_running_during_generation(database):
    interview_id, _ = database.add_interview()
    service = slow_llm(AssessmentService(), 0.3)

    async def main():
        task = asyncio.create_task(service.generate_assessment(interview_id))
        ticks = 0
        while not task.done():
            await asyncio.sleep(0.01)
            ticks += 1
        return ticks

    assert asyncio.run(main()) > 10


def test_concurrent_requests_create_one_assessment(database):
    interview_id, _ = database.add_interview()
    # Separate instances, as the scheduler and the API have
    services = [slow_llm(AssessmentService()) for _ in range(2)]

    async def main():
        return await asyncio.gather(*(s.generate_assessment(interview_id) for s in services))

    statuses = sorted(r["status"] for r in asyncio.run(main()))
    assert statuses == ["already_exists", "success"]
    assert database.assessment_count() == 1


def test_get_returns_assessment_created_by_someone_else(database, monkeypatch):
    interview_id, _ = database.add_interview()
    stored = {"id": "a", "interview_id": interview_id}
    fetched = iter([None, stored])
    monkeypatch.setattr(assessment_controller, "_fetch_assessment", lambda _: next(fetched))
    monkeypatch.setattr(assessment_controller, "_build_assessment_response", lambda a: a)

    async def already_exists(*args, **kwargs):
        return {"status": "already_exists"}

    monkeypatch.setattr(assessment_controller.assessment_service, "generate_assessment", already_exists)

    assert asyncio.run(assessment_controller._get_or_generate_assessment(interview_id)) == stored


class Tracker:
    """Fake generate_assessment recording concurrency"""
    def __init__(self, fail=()):
        self.fail, self.calls, self.active, self.peak = set(fail), [], 0, 0

    async def __call__(self, interview_id):
        self.calls.append(interview_id)
        self.active += 1
        self.peak = max(self.peak, self.active)
        await asyncio.sleep(0.02)
        self.active -= 1
        if interview_id in self.fail:
            raise RuntimeError("boom")
        return {"status": "success"}


def scheduler_with(tracker, ids):
    scheduler = AssessmentScheduler()
    scheduler._find_ready_interviews = lambda: [{"id": i} for i in ids]
    scheduler.assessment_service.generate_assessment = tracker
    return scheduler


@pytest.mark.parametrize("limit", [1, 3])
def test_scheduler_bounded_concurrency_and_failure_isolation(monkeypatch, limit):
    monkeypatch.setattr(settings, "assessment_max_concurrency", limit)
    tracker = Tracker(fail={"2"})
    ids = [str(n) for n in range(8)]

    asyncio.run(scheduler_with(tracker, ids).run_manual_check())

    assert sorted(tracker.calls) == ids
    assert tracker.peak == limit


def test_scheduler_runs_do_not_overlap(monkeypatch):
    monkeypatch.setattr(settings, "assessment_max_concurrency", 3)
    tracker = Tracker()
    scheduler = scheduler_with(tracker, ["a", "b", "c"])

    async def main():
        await asyncio.gather(scheduler._run_assessment_check(), scheduler.run_manual_check())

    asyncio.run(main())
    assert len(tracker.calls) == 6
    assert tracker.peak == 3
