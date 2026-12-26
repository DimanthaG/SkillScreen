"""LLM client, startup logging and app tests against a local fake provider server."""
import asyncio
import os
import subprocess
import sys
import threading

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.append(ROOT)

from services import llm_service as llm_module

KEYS = tuple(f'{name}_KEY' for name in ('GEMINI_API', 'GROQ_API', 'MISTRAL_API', 'SERPAPI'))
ANSWER = "Can you walk me through a system you designed recently?"


class FakeProviders:
    def __init__(self):
        self.requests = []
        self.statuses = {}

    async def handle(self, request):
        body = await request.json() if request.can_read_body else {}
        name = request.path.split('/')[1]
        self.requests.append((name, request.path, request.headers.copy(), body, request.transport))
        if name in self.statuses:
            status, payload = self.statuses[name]
            return web.json_response(payload, status=status)
        if name == 'gemini':
            parts = [{"text": "thinking...", "thought": True}, {"text": ANSWER}]
            return web.json_response({"candidates": [{"content": {"parts": parts}}]})
        if name == 'serp':
            return web.json_response({"organic_results": []})
        return web.json_response({"choices": [{"message": {"content": ANSWER}}]})


@pytest.fixture
def service(monkeypatch):
    for key in KEYS:
        monkeypatch.setenv(key, f'fake-{key.lower()}-0123456789')
    for name in ('GEMINI_MODEL_NAME', 'GROQ_MODEL_NAME', 'MISTRAL_MODEL_NAME'):
        monkeypatch.delenv(name, raising=False)
    return llm_module.EnhancedLLMService()


def run_with_fake(service, scenario):
    async def main():
        fake = FakeProviders()
        app = web.Application()
        app.router.add_route('*', '/{tail:.*}', fake.handle)
        async with TestServer(app) as server:
            base = str(server.make_url('/')).rstrip('/')
            service.gemini_base_url = f'{base}/gemini'
            service.groq_base_url = f'{base}/groq'
            service.mistral_base_url = f'{base}/mistral'
            service.serpapi_url = f'{base}/serp'
            try:
                await scenario(fake)
            finally:
                await llm_module.close_http_sessions()
    asyncio.run(main())


def test_calls_share_one_connection(service):
    async def scenario(fake):
        await service._generate_with_groq('a')
        await service._generate_with_groq('b')
        await service._generate_with_mistral('c')
        assert len({id(r[4]) for r in fake.requests}) == 1
    run_with_fake(service, scenario)


def test_each_event_loop_gets_its_own_session(service):
    async def scenario(fake):
        assert await service._generate_with_groq('a') == ANSWER
    run_with_fake(service, scenario)
    run_with_fake(service, scenario)


def test_gemini_uses_rest_api(service):
    async def scenario(fake):
        assert await service._generate_with_gemini('hello') == ANSWER
        _, path, headers, body, _ = fake.requests[0]
        assert path == f'/gemini/models/{service.gemini_model}:generateContent'
        assert headers['x-goog-api-key'] == service.gemini_api_key
        assert body == {"contents": [{"role": "user", "parts": [{"text": "hello"}]}]}
    run_with_fake(service, scenario)


@pytest.mark.parametrize('status,payload', [
    (404, {"error": {"message": "model not found"}}),
    (400, {"error": {"code": "model_decommissioned"}}),
])
def test_unusable_provider_is_skipped(service, status, payload):
    service.gemini_model = None
    service.available_llms.remove('gemini')

    async def scenario(fake):
        fake.statuses['groq'] = (status, payload)
        for _ in range(2):
            assert await service._try_llm_generation('p', 1, 'general', []) == ANSWER
        assert [r[0] for r in fake.requests] == ['groq', 'mistral', 'mistral']
    run_with_fake(service, scenario)


def test_rate_limit_does_not_disable_provider(service):
    async def scenario(fake):
        fake.statuses['groq'] = (429, {"error": "slow down"})
        await service._generate_with_groq('a')
        await service._generate_with_groq('b')
        assert len(fake.requests) == 2
    run_with_fake(service, scenario)


def test_model_names_come_from_environment(monkeypatch, service):
    monkeypatch.setenv('GEMINI_MODEL_NAME', 'models/gemini-x')
    monkeypatch.setenv('GROQ_MODEL_NAME', 'groq-x')
    monkeypatch.setenv('MISTRAL_MODEL_NAME', 'mistral-x')
    configured = llm_module.EnhancedLLMService()
    assert (configured.gemini_model, configured.groq_model, configured.mistral_model) == ('gemini-x', 'groq-x', 'mistral-x')
    assert service.groq_model != 'llama-3.1-70b-versatile'


def test_api_keys_are_not_logged(monkeypatch, service):
    lines = []
    for name in ('log_info', 'log_warning', 'log_error'):
        monkeypatch.setattr(llm_module, name, lines.append)
    logged = llm_module.EnhancedLLMService()

    async def scenario(fake):
        fake.statuses['groq'] = (401, {"error": f"bad key {logged.groq_api_key}"})
        await logged._generate_with_groq('a')
    run_with_fake(logged, scenario)

    output = '\n'.join(lines)
    for key in KEYS:
        assert f'fake-{key.lower()}'[:20] not in output


def test_template_fallback_searches_only_when_trends_are_used(service):
    async def scenario(fake):
        job = {'title': 'Engineer', 'required_skills': ['Python']}
        await service._generate_enhanced_mock_question('behavioral', {}, job, 1)
        assert fake.requests == []
        await service._generate_enhanced_mock_question('technical', {}, job, 1)
        assert [r[0] for r in fake.requests] == ['serp']
    run_with_fake(service, scenario)


def test_database_url_password_is_not_printed():
    # database.models is stubbed: it does not currently import (reserved "metadata" attribute)
    code = ("import sys\n"
            "from unittest.mock import MagicMock\n"
            "sys.modules['database.models'] = MagicMock()\n"
            "import database.database\n")
    env = dict(os.environ, DATABASE_URL='postgresql://user:test-s3cr3t-pw@localhost:1/appdb')
    result = subprocess.run([sys.executable, '-c', code], cwd=ROOT, env=env,
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr.replace('test-s3cr3t-pw', '***')
    assert 'Database initialized' in result.stdout
    assert 'test-s3cr3t-pw' not in result.stdout + result.stderr


@pytest.fixture
def app_module(monkeypatch):
    import simple_fastapi_app
    monkeypatch.setattr(simple_fastapi_app, 'LLM_SERVICE_AVAILABLE', False)
    return simple_fastapi_app


def test_ai_summary_of_completed_interview(app_module):
    from fastapi.testclient import TestClient
    with TestClient(app_module.app) as client:
        candidate = client.post('/candidates', json={"name": "A", "email": "a@example.com"}).json()
        job = client.post('/jobs', json={"title": "Dev", "company": "C", "description": "D"}).json()
        session_id = client.post('/interviews/start', json={
            "candidate_id": candidate["candidate_id"], "job_id": job["job_id"]}).json()["session_id"]
        for i in range(9):
            client.post(f'/interviews/{session_id}/respond', json={"response_text": f"answer number {i}"})
        response = client.get(f'/interviews/{session_id}/ai-summary')
        assert response.status_code == 200
        assert 'Thank you' in response.json()['ai_summary']


def test_resume_parsing_runs_off_the_event_loop(app_module, monkeypatch):
    from fastapi.testclient import TestClient
    threads = {}
    monkeypatch.setattr(app_module.resume_parser, 'parse_resume_from_pdf',
                        lambda f: threads.setdefault('parser', threading.get_ident()) and {})

    @app_module.app.get('/_loop_thread')
    async def loop_thread():
        return threading.get_ident()

    try:
        with TestClient(app_module.app) as client:
            loop_ident = client.get('/_loop_thread').json()
            assert client.post('/resumes/parse', files={"file": ("r.pdf", b"x")}).status_code == 200
    finally:
        app_module.app.router.routes.pop()
    assert threads['parser'] != loop_ident


def test_response_is_not_compared_with_itself(app_module):
    """The first answer is never a duplicate; every repeat of it is."""
    from fastapi.testclient import TestClient
    text = "I maintained a billing system for three years"
    with TestClient(app_module.app) as client:
        candidate = client.post('/candidates', json={"name": "A", "email": "a@example.com"}).json()
        job = client.post('/jobs', json={"title": "Dev", "company": "C", "description": "D"}).json()
        session_id = client.post('/interviews/start', json={
            "candidate_id": candidate["candidate_id"], "job_id": job["job_id"]}).json()["session_id"]
        counts = [client.post(f'/interviews/{session_id}/respond', json={"response_text": text})
                  .json()["duplicate_count"] for _ in range(3)]
    assert counts == [0, 1, 2]
