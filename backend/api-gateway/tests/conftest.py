import asyncio
import contextlib
import os
import socket
import sys
import threading
import time

import pytest
import uvicorn

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ["SECRET_KEY"] = "test-secret"
os.environ["ALGORITHM"] = "HS256"
os.environ.pop("CORS_ORIGINS", None)

import gateway  # noqa: E402


@contextlib.contextmanager
def serve(app):
    """Run an ASGI app on a real socket, so that streaming behaves as in production."""
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started:
        assert time.time() < deadline, "server did not start"
        time.sleep(0.01)
    try:
        yield "http://127.0.0.1:%d" % server.servers[0].sockets[0].getsockname()[1]
    finally:
        server.should_exit = True
        thread.join(10)


class Upstream:
    """Fake microservice. Each test sets `handler(scope, receive, send)`."""

    def __init__(self):
        self.reset()

    def reset(self):
        self.requests = []
        self.handler = self.ok

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return
        self.requests.append(scope)
        await self.handler(scope, receive, send)

    @staticmethod
    async def ok(scope, receive, send):
        await read_body(receive)
        await reply(send, b'{"ok":true}')


async def read_body(receive):
    body = b""
    while True:
        message = await receive()
        assert message["type"] == "http.request"
        body += message.get("body", b"")
        if not message.get("more_body"):
            return body


async def reply(send, body=b"", status=200, headers=()):
    headers = list(headers) + [(b"content-length", str(len(body)).encode())]
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


async def wait_for(event, timeout=5):
    return await asyncio.get_running_loop().run_in_executor(None, event.wait, timeout)


def closed_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="session")
def servers():
    upstream = Upstream()
    with serve(upstream) as upstream_url:
        for name in gateway.SERVICE_MAP:
            gateway.SERVICE_MAP[name] = upstream_url
        with serve(gateway.app) as gateway_url:
            yield upstream, gateway_url


@pytest.fixture
def upstream(servers):
    servers[0].reset()
    return servers[0]


@pytest.fixture
def url(servers, upstream):
    return servers[1]
