from fastapi import FastAPI, Request, HTTPException, Response
import anyio
import httpx
from jose import jwt, JWTError
from starlette.requests import ClientDisconnect
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.middleware.cors import CORSMiddleware
from contextlib import asynccontextmanager
from http.cookiejar import CookieJar, DefaultCookiePolicy
from urllib.parse import quote, unquote
import os
from dotenv import load_dotenv

# Load environment variables
load_dotenv()

SECRET_KEY = os.getenv("SECRET_KEY", "supersecret")
ALGORITHM = os.getenv("ALGORITHM", "HS256")
PORT = int(os.getenv("PORT", "5000"))
# Comma-separated list of allowed origins
CORS_ORIGINS = [o.strip().rstrip("/") for o in (os.getenv("CORS_ORIGINS") or "*").split(",") if o.strip()]

# Define SERVICE_MAP for microservice URLs
SERVICE_MAP = {
    "audio-ai": os.getenv("AUDIO_AI_SERVICE_URL", "http://audio-ai-service:8080"),
    "interview": os.getenv("INTERVIEW_SERVICE_URL", "http://interview-service:8080"),
    "auth": os.getenv("SSO_SERVICE_URL", "http://sso-service:8080"),
    "user": os.getenv("USER_SERVICE_URL", "http://user-service:8080"),
    "assessment": os.getenv("ASSESSMENT_SERVICE_URL", "http://assessment-service:8080"),
    "coding": os.getenv("CODING_SERVICE_URL", "http://coding-service:8080"),
    "media": os.getenv("MEDIA_SERVICE_URL", "http://media-service:8080"),
    "text-service": os.getenv("TEXT_SERVICE_URL", "http://text-service:8080"),
    "orchestration": os.getenv("ORCHESTRATION_SERVICE_URL", "http://orchestration-service:8080"),
    "notification": os.getenv("NOTIFICATION_SERVICE_URL", "http://notification-service:8080"),
    "video-ai": os.getenv("VIDEO_AI_SERVICE_URL", "http://video-ai-service:8080"),
    "text-ai": os.getenv("TEXT_AI_SERVICE_URL", "http://text-ai-service:8080"),
    "sso": os.getenv("SSO_SERVICE_URL", "http://sso-service:8080"),
}

# RBAC Rules - Define protected routes and allowed roles
RBAC_RULES = {
    # Example: "/admin": ["admin"],
}

# 10 minute read timeout for audio processing; fail fast if a service is unreachable
UPSTREAM_TIMEOUT = httpx.Timeout(600.0, connect=5.0, pool=10.0)
# Idle connections are dropped before upstreams drop them (gunicorn: 2s, uvicorn: 5s)
UPSTREAM_LIMITS = httpx.Limits(max_connections=500, max_keepalive_connections=100, keepalive_expiry=1.5)

# Headers that apply to a single connection and must not be forwarded
HOP_BY_HOP = {
    b"connection", b"keep-alive", b"proxy-authenticate", b"proxy-authorization",
    b"proxy-connection", b"te", b"trailer", b"transfer-encoding", b"upgrade",
}
# The gateway's CORSMiddleware is the only source of these
UPSTREAM_CORS_HEADERS = {
    b"access-control-allow-origin", b"access-control-allow-credentials",
    b"access-control-allow-methods", b"access-control-allow-headers",
}


@asynccontextmanager
async def lifespan(app: FastAPI):
    # The client is shared between users, so it must never store upstream cookies
    no_cookies = CookieJar(DefaultCookiePolicy(allowed_domains=[]))
    async with httpx.AsyncClient(timeout=UPSTREAM_TIMEOUT, limits=UPSTREAM_LIMITS, cookies=no_cookies) as client:
        app.state.client = client
        yield


app = FastAPI(title="API Gateway", lifespan=lifespan)


# JWT validation and RBAC
def verify_jwt(request: Request):
    # The path the router matches and forwards. request.url.path is rebuilt from the Host header.
    path = request.scope["path"]

    # "/user/onboard/../x" would match a public prefix here but be forwarded as "/x"
    if any(segment in (".", "..") for segment in unquote(path).split("/")):
        raise HTTPException(status_code=400, detail="Invalid path")

    # Always allow CORS preflight without auth
    if request.method == "OPTIONS":
        return

    if path.startswith("/auth/"):
        return  # allow auth routes

    # TEMP: allow AI logic routes during development/testing without auth
    if path.startswith("/ai-logic/"):
        return

    if path.startswith("/user/onboard"):
        return

    # TEMP: allow audio-ai routes during development/testing without auth
    if path.startswith("/audio-ai/"):
        return

    # TEMP: allow media routes during development/testing without auth
    if path.startswith("/media/"):
        return

    # TEMP: allow text-service routes during development/testing without auth
    if path.startswith("/text-service/"):
        return

    # TEMP: allow coding service routes during development/testing without auth
    if path.startswith("/coding/"):
        return
    auth_header = request.headers.get("Authorization")
    if not auth_header or not auth_header.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing or invalid token")

    token = auth_header.split(" ")[1]
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        request.state.user = payload
    except JWTError:
        raise HTTPException(status_code=401, detail="Invalid or expired token")

    #RBAC enforcement
    for prefix, roles in RBAC_RULES.items():
        if path.startswith(prefix):
            if payload.get("role") not in roles:
                raise HTTPException(status_code=403, detail="Forbidden: insufficient role")


# Plain ASGI middleware, so request and response bodies stream straight through
class AuthMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        started = False

        async def tracked_send(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            verify_jwt(Request(scope))
            await self.app(scope, receive, tracked_send)
        except HTTPException as e:
            response = JSONResponse(status_code=e.status_code, content={"detail": e.detail})
            await response(scope, receive, send)
        except Exception as e:
            if started:
                raise  # too late for an error response; the server drops the connection
            import traceback
            traceback.print_exc()
            print(f"Error processing request: {e}")
            response = JSONResponse(status_code=500, content={"detail": str(e)})
            await response(scope, receive, send)


app.add_middleware(AuthMiddleware)

# CORS middleware - Add LAST so it executes FIRST (outermost layer)
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,  # "*" by default for development
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def end_to_end_headers(raw_headers, exclude=()):
    """Drop hop-by-hop headers, including any named in Connection. Keeps duplicates."""
    drop = HOP_BY_HOP.union(exclude)
    for name, value in raw_headers:
        if name.lower() == b"connection":
            # Content-Length frames the body, so Connection may not remove it
            drop.update({token.strip().lower() for token in value.split(b",")} - {b"content-length"})
    return [(name.lower(), value) for name, value in raw_headers if name.lower() not in drop]


class UpstreamResponse(StreamingResponse):
    """Relay the upstream body as received (still compressed) and always release the connection."""

    def __init__(self, upstream: httpx.Response):
        super().__init__(upstream.aiter_raw(), status_code=upstream.status_code)
        self.upstream = upstream
        exclude = set(UPSTREAM_CORS_HEADERS)
        if upstream.status_code == 304:
            exclude.add(b"content-length")  # no body follows
        self.raw_headers = end_to_end_headers(upstream.headers.raw, exclude)

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        except ClientDisconnect:
            pass
        finally:
            with anyio.CancelScope(shield=True):
                await self.upstream.aclose()


# Proxy function
async def forward_request(service_url: str, path: str, request: Request) -> Response:
    client: httpx.AsyncClient = request.app.state.client

    url = httpx.URL(f"{service_url}{path}")
    query = request.scope["query_string"]
    if query:
        url = url.copy_with(query=quote(query, safe="!$&'()*+,;=:@/?[]%").encode())

    exclude = {b"host", b"expect"}
    chunked = "transfer-encoding" in request.headers
    if chunked:
        exclude.add(b"content-length")
    headers = end_to_end_headers(request.headers.raw, exclude)
    has_body = chunked or request.headers.get("content-length", "0") != "0"
    content = request.stream() if has_body else None

    # A pooled connection can be closed by the service just as we reuse it.
    # Only safe requests without a body are sent a second time.
    attempts = 2 if content is None and request.method in ("GET", "HEAD", "OPTIONS") else 1
    for attempt in range(1, attempts + 1):
        # Built directly so that the client adds no default headers such as Accept-Encoding
        upstream_request = httpx.Request(
            request.method, url, headers=headers, content=content,
            extensions={"timeout": client.timeout.as_dict()},
        )
        try:
            return UpstreamResponse(await client.send(upstream_request, stream=True))
        except ClientDisconnect:
            return Response(status_code=400)  # client left mid-upload; nobody reads this
        except httpx.TimeoutException as e:
            print(f"Upstream timeout for {url.host}: {type(e).__name__}")
            return JSONResponse(status_code=504, content={"detail": "Upstream service timed out"})
        except httpx.TransportError as e:
            stale = isinstance(e, (httpx.RemoteProtocolError, httpx.ReadError, httpx.WriteError))
            if stale and attempt < attempts:
                continue
            print(f"Upstream error for {url.host}: {type(e).__name__}: {e}")
            return JSONResponse(status_code=502, content={"detail": "Upstream service unavailable"})

# Special route for audio-ai to bypass validation for file:// URLs
@app.api_route("/audio-ai/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def proxy_audio_ai(path: str, request: Request):
    """Special proxy for audio-ai service that allows file:// URLs"""
    return await forward_request(SERVICE_MAP["audio-ai"], f"/{path}", request)

# Routes for other microservices
@app.api_route("/{service}/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def proxy(service: str, path: str, request: Request):
    if service not in SERVICE_MAP:
        raise HTTPException(status_code=404, detail="Unknown service")
    return await forward_request(SERVICE_MAP[service], f"/{path}", request)