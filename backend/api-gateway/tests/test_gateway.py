import http.client
import gzip
import hashlib
import importlib.util
import os
import socket
import threading

import httpx
import pytest
from jose import jwt
from starlette.testclient import TestClient

import gateway
from conftest import closed_port, read_body, reply, wait_for

ORIGIN = {"Origin": "http://localhost:3000"}


def token(role="user", key="test-secret"):
    return {"Authorization": "Bearer " + jwt.encode({"role": role}, key, algorithm="HS256")}


def header_values(scope, name):
    return [v for k, v in scope["headers"] if k == name]


# --- streaming ---

def test_request_body_is_streamed(url, upstream):
    got_first = threading.Event()
    seen_before_end = []

    async def handler(scope, receive, send):
        message = await receive()
        got_first.set()
        rest = await read_body(receive)
        await reply(send, message["body"] + rest)

    def body():
        yield b"first"
        seen_before_end.append(got_first.wait(5))
        yield b"second"

    upstream.handler = handler
    r = httpx.post(url + "/media/upload", content=body(), timeout=20)
    assert r.content == b"firstsecond"
    assert seen_before_end == [True]


def test_response_body_is_streamed(url, upstream):
    client_got_first = threading.Event()
    seen_before_end = []

    async def handler(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"first", "more_body": True})
        seen_before_end.append(await wait_for(client_got_first))
        await send({"type": "http.response.body", "body": b"second"})

    upstream.handler = handler
    with httpx.stream("GET", url + "/media/video", timeout=20) as r:
        chunks = r.iter_raw()
        first = next(chunks)
        client_got_first.set()
        assert first + b"".join(chunks) == b"firstsecond"
    assert seen_before_end == [True]


@pytest.mark.parametrize("chunked", [False, True])
def test_upload_integrity_and_framing(url, upstream, chunked):
    data = os.urandom(8 * 1024 * 1024)

    async def handler(scope, receive, send):
        await reply(send, hashlib.sha256(await read_body(receive)).hexdigest().encode())

    upstream.handler = handler
    content = (data[i:i + 100_000] for i in range(0, len(data), 100_000)) if chunked else data
    r = httpx.put(url + "/media/blob", content=content, timeout=30)
    assert r.text == hashlib.sha256(data).hexdigest()
    seen = upstream.requests[0]
    if chunked:
        assert header_values(seen, b"transfer-encoding") == [b"chunked"]
        assert not header_values(seen, b"content-length")
    else:
        assert header_values(seen, b"content-length") == [str(len(data)).encode()]
        assert not header_values(seen, b"transfer-encoding")


def test_download_integrity(url, upstream):
    data = os.urandom(8 * 1024 * 1024)

    async def handler(scope, receive, send):
        await reply(send, data)

    upstream.handler = handler
    r = httpx.get(url + "/media/blob", timeout=30)
    assert r.headers["content-length"] == str(len(data))
    assert r.content == data


@pytest.mark.parametrize("method", ["GET", "DELETE"])
def test_bodiless_requests_send_no_body(url, upstream, method):
    assert httpx.request(method, url + "/media/x").status_code == 200
    seen = upstream.requests[0]
    assert not header_values(seen, b"content-length")
    assert not header_values(seen, b"transfer-encoding")


def test_empty_post(url, upstream):
    assert httpx.post(url + "/media/x").status_code == 200
    assert header_values(upstream.requests[0], b"content-length") == [b"0"]


def test_client_abort_mid_upload_is_not_a_complete_request(url, upstream):
    started, finished = threading.Event(), threading.Event()
    seen = []

    async def handler(scope, receive, send):
        while True:
            message = await receive()
            started.set()
            if message["type"] == "http.disconnect":
                seen.append("aborted")
                break
            if not message.get("more_body"):
                seen.append("complete")
                await reply(send)
                break
        finished.set()

    upstream.handler = handler
    port = int(url.rsplit(":", 1)[1])
    with socket.create_connection(("127.0.0.1", port)) as s:
        s.sendall(b"POST /media/up HTTP/1.1\r\nHost: x\r\nContent-Length: 1000\r\n\r\nabc")
        assert started.wait(5)
    assert finished.wait(5)
    assert seen == ["aborted"]


def test_client_abort_mid_download_releases_upstream(url, upstream):
    released = threading.Event()

    async def handler(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"first", "more_body": True})
        # The service now stalls; only the gateway closing the connection ends this
        await read_body(receive)
        assert (await receive())["type"] == "http.disconnect"
        released.set()

    upstream.handler = handler
    with httpx.stream("GET", url + "/media/video", timeout=20) as r:
        next(r.iter_raw())
    assert released.wait(5)


def test_upstream_dying_mid_response_is_visible_to_client(url, upstream):
    async def handler(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-length", b"100")]})
        await send({"type": "http.response.body", "body": b"partial", "more_body": True})
        raise RuntimeError("upstream crashed")

    upstream.handler = handler
    with pytest.raises(httpx.RemoteProtocolError):
        httpx.get(url + "/media/video")


# --- headers, query, status ---

def test_hop_by_hop_request_headers_are_dropped(url, upstream):
    r = httpx.get(url + "/media/x", headers=[
        ("Connection", "keep-alive, X-Private"), ("X-Private", "1"), ("Keep-Alive", "timeout=5"),
        ("TE", "trailers"), ("Proxy-Authorization", "x"), ("Upgrade", "h2c"),
        ("X-Kept", "a"), ("X-Kept", "b"),
    ])
    assert r.status_code == 200
    seen = upstream.requests[0]
    names = {k for k, _ in seen["headers"]}
    assert not names & {b"x-private", b"keep-alive", b"te", b"proxy-authorization", b"upgrade"}
    assert header_values(seen, b"x-kept") == [b"a", b"b"]
    assert header_values(seen, b"host") != [url.split("//")[1].encode()]


def test_no_accept_encoding_is_invented(url, upstream):
    port = int(url.rsplit(":", 1)[1])
    with socket.create_connection(("127.0.0.1", port)) as s:
        s.sendall(b"GET /media/x HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
        while s.recv(65536):
            pass
    assert not header_values(upstream.requests[0], b"accept-encoding")


def test_hop_by_hop_response_headers_are_dropped(url, upstream):
    async def handler(scope, receive, send):
        await reply(send, b"ok", headers=[
            (b"connection", b"x-internal"), (b"x-internal", b"1"), (b"keep-alive", b"timeout=5"),
            (b"proxy-authenticate", b"Basic"), (b"x-public", b"2"),
        ])

    upstream.handler = handler
    r = httpx.get(url + "/media/x")
    assert not {"x-internal", "keep-alive", "proxy-authenticate"} & set(r.headers)
    assert r.headers["x-public"] == "2"


def test_gzip_passes_through_untouched(url, upstream):
    compressed = gzip.compress(b"hello " * 1000)

    async def handler(scope, receive, send):
        await reply(send, compressed, headers=[(b"content-encoding", b"gzip")])

    upstream.handler = handler
    with httpx.stream("GET", url + "/media/x", headers={"Accept-Encoding": "gzip"}) as r:
        assert r.headers["content-encoding"] == "gzip"
        assert r.headers["content-length"] == str(len(compressed))
        assert b"".join(r.iter_raw()) == compressed
    assert header_values(upstream.requests[0], b"accept-encoding") == [b"gzip"]


def test_multiple_set_cookie_and_no_cookie_jar(url, upstream):
    async def handler(scope, receive, send):
        await reply(send, headers=[(b"set-cookie", b"a=1; Path=/"), (b"set-cookie", b"b=2; Path=/")])

    upstream.handler = handler
    r = httpx.get(url + "/media/login")
    assert r.headers.get_list("set-cookie") == ["a=1; Path=/", "b=2; Path=/"]
    # one user's cookies must never be replayed on another user's request
    httpx.get(url + "/media/other")
    assert not header_values(upstream.requests[1], b"cookie")


@pytest.mark.parametrize("query", ["tag=a&tag=b&tag=c", "q=a%20b+c&empty=&flag&u=%E2%9C%93"])
def test_query_string_is_forwarded_as_sent(url, upstream, query):
    assert httpx.get(url + "/media/search?" + query).status_code == 200
    assert upstream.requests[0]["query_string"] == query.encode()


@pytest.mark.parametrize("status", [204, 304, 307, 422, 500])
def test_upstream_status_is_relayed_without_following(url, upstream, status):
    async def handler(scope, receive, send):
        headers = [(b"location", b"/elsewhere")] if status == 307 else []
        await send({"type": "http.response.start", "status": status, "headers": headers})
        await send({"type": "http.response.body", "body": b""})

    upstream.handler = handler
    assert httpx.get(url + "/media/x").status_code == status
    assert len(upstream.requests) == 1


# --- errors ---

@pytest.mark.parametrize("headers,detail", [
    ({}, "Missing or invalid token"),
    ({"Authorization": "Basic abc"}, "Missing or invalid token"),
    ({"Authorization": "Bearer nonsense"}, "Invalid or expired token"),
    (token(key="wrong"), "Invalid or expired token"),
])
def test_401(url, upstream, headers, detail):
    r = httpx.get(url + "/interview/list", headers={**headers, **ORIGIN})
    assert (r.status_code, r.json()) == (401, {"detail": detail})
    assert r.headers["access-control-allow-origin"] == ORIGIN["Origin"]
    assert not upstream.requests


def test_403_and_rbac(url, upstream, monkeypatch):
    monkeypatch.setitem(gateway.RBAC_RULES, "/user/admin", ["admin"])
    r = httpx.get(url + "/user/admin/x", headers={**token("user"), **ORIGIN})
    assert (r.status_code, r.json()) == (403, {"detail": "Forbidden: insufficient role"})
    assert r.headers["access-control-allow-origin"] == ORIGIN["Origin"]
    assert not upstream.requests
    assert httpx.get(url + "/user/admin/x", headers=token("admin")).status_code == 200


@pytest.mark.parametrize("path", [
    "/auth/login", "/ai-logic/x", "/user/onboard", "/user/onboarding", "/audio-ai/x", "/media/x",
    "/text-service/x", "/coding/x",
])
def test_public_paths(url, path):
    # /ai-logic/ is public but has no service behind it
    assert httpx.get(url + path).status_code == (404 if path == "/ai-logic/x" else 200)


@pytest.mark.parametrize("path", [
    "/user/profile", "/interview/x", "/assessment/x", "/orchestration/x", "/notification/x",
    "/video-ai/x", "/text-ai/x", "/sso/x", "/Media/x", "/authx/y", "/unknown/x",
])
def test_protected_paths(url, upstream, path):
    assert httpx.get(url + path).status_code == 401
    assert not upstream.requests


@pytest.mark.parametrize("host", ["x/auth/", "x/media/?", "x/coding/#"])
def test_host_header_cannot_fake_a_public_path(url, upstream, host):
    assert httpx.get(url + "/user/profile", headers={"Host": host}).status_code in (400, 401)
    assert not upstream.requests


@pytest.mark.parametrize("path", [
    "/user/onboard/../profile", "/user/onboard/%2e%2e/profile", "/user/onboard/%252e%252e/profile",
    "/media/./x", "/media/..",
])
def test_dot_segments_are_rejected(url, upstream, path):
    host, port = url.removeprefix("http://").split(":")
    connection = http.client.HTTPConnection(host, int(port), timeout=10)  # sends the path as is
    connection.request("GET", path)
    assert connection.getresponse().status == 400
    connection.close()
    assert not upstream.requests


def test_dots_inside_names_are_allowed(url, upstream):
    assert httpx.get(url + "/media/videos/..a.b..webm").status_code == 200


def test_404_unknown_service(url):
    r = httpx.get(url + "/nope/x", headers={**token(), **ORIGIN})
    assert (r.status_code, r.json()) == (404, {"detail": "Unknown service"})
    assert r.headers["access-control-allow-origin"] == ORIGIN["Origin"]


def test_502_when_service_is_down(url, monkeypatch):
    monkeypatch.setitem(gateway.SERVICE_MAP, "media", "http://127.0.0.1:%d" % closed_port())
    for method in ("GET", "POST"):
        r = httpx.request(method, url + "/media/x", headers=ORIGIN)
        assert (r.status_code, r.json()) == (502, {"detail": "Upstream service unavailable"})
        assert r.headers["access-control-allow-origin"] == ORIGIN["Origin"]


def test_504_on_read_timeout(url, upstream, monkeypatch):
    done = threading.Event()

    async def handler(scope, receive, send):
        await wait_for(done)

    upstream.handler = handler
    monkeypatch.setattr(gateway.app.state.client, "timeout", httpx.Timeout(0.3))
    try:
        r = httpx.get(url + "/media/slow", headers=ORIGIN)
    finally:
        done.set()
    assert (r.status_code, r.json()) == (504, {"detail": "Upstream service timed out"})
    assert r.headers["access-control-allow-origin"] == ORIGIN["Origin"]
    assert len(upstream.requests) == 1  # timeouts are not retried


def test_timeouts():
    assert (gateway.UPSTREAM_TIMEOUT.read, gateway.UPSTREAM_TIMEOUT.connect) == (600.0, 5.0)


class StaleService:
    """Answers once per connection, then hangs up on the next request sent over it."""

    def __init__(self):
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.methods = []
        threading.Thread(target=self.accept, daemon=True).start()

    def accept(self):
        while True:
            try:
                conn = self.sock.accept()[0]
            except OSError:
                return
            threading.Thread(target=self.serve, args=(conn,), daemon=True).start()

    def serve(self, conn):
        with conn:
            for answer in (True, False):
                data = conn.recv(65536)
                if not data:
                    return
                self.methods.append(data.split()[0])
                if answer:
                    conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")


def test_stale_connection_is_retried_for_safe_requests_only(url, monkeypatch):
    service = StaleService()
    monkeypatch.setitem(gateway.SERVICE_MAP, "media", "http://127.0.0.1:%d" % service.sock.getsockname()[1])
    with service.sock:
        assert httpx.get(url + "/media/a").status_code == 200
        assert httpx.get(url + "/media/b").status_code == 200
        assert service.methods == [b"GET"] * 3  # b was sent again on a new connection
        assert httpx.post(url + "/media/c", content=b"x").status_code == 502
        assert service.methods.count(b"POST") == 1


# --- CORS ---

def test_cors_preflight(url, upstream):
    r = httpx.options(url + "/interview/x", headers={
        **ORIGIN, "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "authorization,content-type",
    })
    assert r.status_code == 200
    assert r.headers["access-control-allow-origin"] == ORIGIN["Origin"]
    assert r.headers["access-control-allow-credentials"] == "true"
    assert r.headers["access-control-allow-headers"] == "authorization,content-type"
    assert not upstream.requests


def test_gateway_owns_cors_headers(url, upstream):
    async def handler(scope, receive, send):
        await reply(send, headers=[
            (b"access-control-allow-origin", b"http://internal"),
            (b"access-control-expose-headers", b"x-total"),
        ])

    upstream.handler = handler
    r = httpx.get(url + "/media/x", headers=ORIGIN)
    assert r.headers.get_list("access-control-allow-origin") == [ORIGIN["Origin"]]
    assert r.headers["access-control-expose-headers"] == "x-total"


def test_cors_origins_from_env(monkeypatch):
    monkeypatch.setenv("CORS_ORIGINS", "https://app.example/, http://localhost:3000")
    spec = importlib.util.spec_from_file_location("gateway_cors", gateway.__file__)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    client = TestClient(module.app)
    for origin in ("https://app.example", "http://localhost:3000"):
        r = client.get("/interview/x", headers={"Origin": origin})
        assert r.headers["access-control-allow-origin"] == origin
    r = client.get("/interview/x", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in r.headers
