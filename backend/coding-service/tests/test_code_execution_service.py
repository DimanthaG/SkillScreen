import asyncio
import base64
import json
import os
import time

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

os.environ.setdefault("JUDGE0_RAPIDAPI_KEY", "test-key")

from services.code_execution_service import CodeExecutionService
from services.web_scraper_service import WebScraperService


def b64(text):
    return base64.b64encode(text.encode()).decode()


class FakeJudge0:
    """In-memory Judge0. stdin selects the outcome: "ok:<out>", "ce", "tle", "hang", "slow:<out>"."""

    def __init__(self, exec_time=0.0, latency=0.001, workers=None, batch_reject=None):
        self.exec_time = exec_time
        self.latency = latency
        self.single_worker = workers == 1
        self.batch_reject = batch_reject  # (status, body) returned by the batch endpoints
        self.rate_limit = []  # Retry-After values to answer with 429, consumed in order
        self.submissions = {}
        self.log = []  # (method, path)
        self.batch_sizes = []
        self.in_flight = self.max_in_flight = 0
        self.free_at = 0.0

    def count(self, method, path):
        return self.log.count((method, path))

    def _create(self, payload):
        stdin = base64.b64decode(payload["stdin"]).decode()
        if stdin == "invalid":
            return {"language_id": ["language doesn't exist"]}
        duration = self.exec_time * (3 if stdin.startswith("slow:") else 1)
        start = time.monotonic()
        if self.single_worker:
            start = max(start, self.free_at)
        self.free_at = start + duration
        token = f"t{len(self.submissions)}"
        self.submissions[token] = (stdin, start + duration)
        return {"token": token}

    def _show(self, token):
        if token not in self.submissions:
            return None
        stdin, done_at = self.submissions[token]
        data = {"token": token, "stdout": None, "stderr": None, "time": None, "memory": None}
        if stdin == "hang" or time.monotonic() < done_at:
            data["status"] = {"id": 2, "description": "Processing"}
        elif stdin == "ce":
            data["status"] = {"id": 6, "description": "Compilation Error"}
        elif stdin == "tle":
            data.update(status={"id": 5, "description": "Time Limit Exceeded"}, time="5.0")
        else:
            out = stdin.split(":", 1)[1] + "\n"
            data.update(status={"id": 3, "description": "Accepted"}, stdout=b64(out), time="0.5", memory=100)
        return data

    async def __call__(self, request):
        path = request.url.path
        self.log.append((request.method, path))
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            await asyncio.sleep(self.latency)
        finally:
            self.in_flight -= 1

        if self.rate_limit:
            return httpx.Response(429, headers={"Retry-After": self.rate_limit.pop(0)})
        if path == "/submissions/batch":
            if self.batch_reject:
                status, body = self.batch_reject
                return httpx.Response(status, json=body)
            if request.method == "POST":
                items = json.loads(request.content)["submissions"]
                self.batch_sizes.append(len(items))
                created = [self._create(p) for p in items]
                ok = any("token" in c for c in created)
                return httpx.Response(201 if ok else 422, json=created)
            tokens = request.url.params["tokens"].split(",")
            return httpx.Response(200, json={"submissions": [self._show(t) for t in tokens]})
        if request.method == "POST":
            created = self._create(json.loads(request.content))
            return httpx.Response(201 if "token" in created else 422, json=created)
        data = self._show(path.rsplit("/", 1)[1])
        return httpx.Response(200 if data else 404, json=data)


def make_service(fake):
    service = CodeExecutionService(transport=httpx.MockTransport(fake))
    service.POLL_DELAYS = ()
    service.MAX_POLL_DELAY = 0.01
    service.POLL_INTERVAL = 0.01  # gives up after 10 idle polls / 0.1 s of waiting
    return service


def case(i, stdin, expected, weight=1.0):
    return {"id": f"c{i}", "input": stdin, "expectedOutput": expected, "weight": weight}


def evaluate(service, cases):
    return asyncio.run(service.evaluate_code(71, "print(input())", cases))


def echo_cases(n):
    return [case(i, f"ok:{i}", str(i)) for i in range(n)]


def test_order_scoring_and_shape_with_mixed_outcomes():
    fake = FakeJudge0(exec_time=0.02)
    result = evaluate(make_service(fake), [
        case(0, "slow:a", "a", 4),  # finishes after the later ones
        case(1, "ok:b", "nope", 3),
        case(2, "ce", "", 2),
        case(3, "tle", "", 1),
        case(4, "ok:c", "c", 5),
        case(5, "hang", "", 1),
    ])

    assert [r["testCaseId"] for r in result["results"]] == [f"c{i}" for i in range(6)]
    assert [r["status"] for r in result["results"]] == [
        "Accepted", "Accepted", "Compilation Error", "Time Limit Exceeded", "Accepted", "Processing",
    ]
    assert [r["passed"] for r in result["results"]] == [True, False, False, False, True, False]
    assert (result["passedWeight"], result["totalWeight"]) == (9.0, 16.0)
    assert result["score"] == 9 / 16
    assert result["totalExecutionTime"] == pytest.approx(6.5)
    assert result["results"][0] == {
        "testCaseId": "c0", "status": "Accepted", "passed": True,
        "stdout": "a\n", "stderr": "", "time": 0.5, "memory": 100,
    }
    assert fake.count("POST", "/submissions/batch") == 1
    assert fake.count("POST", "/submissions") == 0


def test_more_than_one_batch():
    fake = FakeJudge0(latency=0.01)
    result = evaluate(make_service(fake), echo_cases(45))

    assert sorted(fake.batch_sizes) == [5, 20, 20]
    assert [r["stdout"] for r in result["results"]] == [f"{i}\n" for i in range(45)]
    assert result["score"] == 1.0
    assert len(fake.log) == 6
    assert fake.max_in_flight == 3


@pytest.mark.parametrize("reject", [
    (404, {"error": "not found"}),
    (405, {}),
    (400, {"error": "batched submissions are not allowed"}),
])
def test_falls_back_to_single_submissions(reject):
    fake = FakeJudge0(latency=0.01, batch_reject=reject)
    service = make_service(fake)
    result = evaluate(service, echo_cases(25))

    assert [r["stdout"] for r in result["results"]] == [f"{i}\n" for i in range(25)]
    assert result["score"] == 1.0
    assert fake.count("POST", "/submissions") == 25
    assert fake.max_in_flight <= service.HTTP_CONCURRENCY

    fake.log.clear()
    evaluate(service, echo_cases(2))
    assert fake.count("POST", "/submissions/batch") == 0


@pytest.mark.parametrize("stdins", [["ok:a", "invalid"], ["invalid", "invalid"]])
def test_per_item_errors(stdins):
    fake = FakeJudge0()
    with pytest.raises(HTTPException) as exc:
        evaluate(make_service(fake), [case(i, s, "a") for i, s in enumerate(stdins)])
    assert (exc.value.status_code, exc.value.detail) == (502, "Judge0 submit error: 422")


def test_rate_limit_is_retried():
    fake = FakeJudge0()
    fake.rate_limit = ["0.1", "0.1"]
    started = time.monotonic()
    assert evaluate(make_service(fake), echo_cases(3))["score"] == 1.0
    assert time.monotonic() - started >= 0.2
    assert fake.count("POST", "/submissions/batch") == 3


@pytest.mark.parametrize("retry_after", ["60", "Fri, 01 Jan 2100 00:00:00 GMT"])
def test_rate_limit_beyond_budget_fails_without_waiting(retry_after):
    fake = FakeJudge0()
    fake.rate_limit = [retry_after]
    with pytest.raises(HTTPException) as exc:
        evaluate(make_service(fake), echo_cases(2))
    assert exc.value.detail == "Judge0 submit error: 429"
    assert len(fake.log) == 1


def test_upstream_errors_map_to_502():
    fake = FakeJudge0(batch_reject=(500, {}))
    with pytest.raises(HTTPException) as exc:
        evaluate(make_service(fake), echo_cases(2))
    assert (exc.value.status_code, exc.value.detail) == (502, "Judge0 submit error: 500")


def test_unfinished_submission_gets_the_full_number_of_polls():
    fake = FakeJudge0()
    service = make_service(fake)
    result = evaluate(service, [case(0, "hang", "")])

    assert result["results"][0]["status"] == "Processing"
    assert result["results"][0]["passed"] is False
    assert fake.count("GET", "/submissions/batch") >= service.MAX_ATTEMPTS


def test_queued_submissions_keep_the_deadline_open():
    # One worker: 12 x 0.04 s is far beyond the 0.1 s idle window.
    fake = FakeJudge0(exec_time=0.04, workers=1)
    assert evaluate(make_service(fake), echo_cases(12))["score"] == 1.0


def test_run_code():
    fake = FakeJudge0()
    result = asyncio.run(make_service(fake).run_code(71, "src", "ok:hi"))
    assert result == {"status": "Accepted", "stdout": "hi\n", "stderr": "", "time": "0.5", "memory": 100}
    assert [m for m, _ in fake.log] == ["POST", "GET"]


def test_client_is_shared_and_closed():
    async def scenario():
        service = make_service(FakeJudge0())
        await service.run_code(71, "src", "ok:a")
        client = service._client
        await service.evaluate_code(71, "src", echo_cases(2))
        assert service._client is client and not client.is_closed
        await service.aclose()
        assert client.is_closed

    asyncio.run(scenario())


def test_app_shutdown_closes_client():
    from coding import app
    from controllers.coding_controller import executor_service

    with TestClient(app):
        client = executor_service._get_client()
    assert client.is_closed


def test_missing_key(monkeypatch):
    monkeypatch.delenv("JUDGE0_RAPIDAPI_KEY")
    with pytest.raises(RuntimeError):
        CodeExecutionService()


def test_inspiration_sources_are_fetched_concurrently():
    async def scenario():
        scraper = WebScraperService()
        started = []
        all_started = asyncio.Event()

        def source(name):
            async def fetch(**kwargs):
                started.append(name)
                if len(started) == 3:
                    all_started.set()
                await asyncio.wait_for(all_started.wait(), 1)
                return [name]
            return fetch

        for name in ("leetcode", "geeksforgeeks", "stackoverflow"):
            setattr(scraper, f"get_{name}_questions", source(name))
        return await scraper.get_question_inspiration("easy", [], [])

    assert asyncio.run(scenario()) == {
        "leetcode": ["leetcode"], "geeksforgeeks": ["geeksforgeeks"], "stackoverflow": ["stackoverflow"],
    }
