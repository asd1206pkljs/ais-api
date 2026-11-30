import json
import re
import uuid

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from slowapi import Limiter
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address
from starlette.responses import Response

from app.config import settings
from app.exceptions import PayloadTooLargeError
from app.services.audit_context import RequestContext, reset, set_request_context

# DISABLE_RATE_LIMIT=true turns the per-IP limiter off (tests / local tooling only).
limiter = Limiter(key_func=get_remote_address, enabled=not settings.DISABLE_RATE_LIMIT)

# Paths reachable without TLS even when REQUIRE_HTTPS is on (probes and API docs).
HTTPS_EXEMPT_PATHS = frozenset({"/health", "/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"})
HTTPS_REQUIRED_STATUS = 426  # Upgrade Required


# --- request body limits for the agent API ------------------------------------------------
#
# FastAPI parses a declared body *before* dependencies such as require_server run,
# so an unauthenticated caller could otherwise stream arbitrary data at the API.
# This ASGI middleware refuses /agent/* bodies above their limit from the declared
# Content-Length and, for chunked bodies, while they are received.
AGENT_PATH_PREFIX = "/agent/"
AGENT_RESULTS_PATH = re.compile(r"^/agent/jobs/\d+/results$")
AGENT_JSON_BODY_LIMIT = 1024 * 1024  # heartbeat / progress / logs payloads
MULTIPART_OVERHEAD = 64 * 1024


def agent_body_limit(path: str) -> int | None:
    """Max body bytes for an /agent path; None = not limited here."""
    if not path.startswith(AGENT_PATH_PREFIX):
        return None
    if AGENT_RESULTS_PATH.match(path):
        return settings.RESULT_UPLOAD_MAX_MB * 1024 * 1024 + MULTIPART_OVERHEAD
    return AGENT_JSON_BODY_LIMIT


def _declared_length(scope) -> int | None:
    for name, value in scope.get("headers", []):
        if name == b"content-length":
            try:
                return int(value)
            except ValueError:
                return None
    return None


async def _send_envelope(send, status: int, error: str) -> None:
    body = json.dumps({"success": False, "data": None, "error": error, "errors": None, "metadata": None}).encode()
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
    await send({"type": "http.response.body", "body": body})


class BodySizeLimitMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        limit = agent_body_limit(scope.get("path", "")) if scope["type"] == "http" else None
        if limit is None:
            await self.app(scope, receive, send)
            return
        declared = _declared_length(scope)
        if declared is not None and declared > limit:
            await _send_envelope(send, 413, "Request body too large")
            return
        received = 0

        async def capped_receive():
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    raise PayloadTooLargeError()
            return message

        await self.app(scope, capped_receive, send)


def forwarded_proto(request: Request) -> str:
    """First value of X-Forwarded-Proto (proxies may chain them), lower-cased."""
    return request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()


def https_required_but_missing(request: Request) -> bool:
    """True when REQUIRE_HTTPS is on, the path is not exempt and the request was
    not forwarded over https. Reads settings per request so tests can toggle it."""
    if not settings.REQUIRE_HTTPS or request.url.path in HTTPS_EXEMPT_PATHS:
        return False
    return forwarded_proto(request) != "https"


def _cors_aware_handler(request: Request, response: Response) -> Response:
    origin = request.headers.get("origin", "")
    if origin in settings.cors_origins:
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Access-Control-Allow-Credentials"] = "true"
    return response


def setup_middleware(app: FastAPI) -> None:
    app.state.limiter = limiter

    async def rate_limit_handler(request: Request, exc: RateLimitExceeded):
        response = JSONResponse(
            status_code=429,
            content={"success": False, "data": None, "error": "Too many requests", "metadata": None},
        )
        return _cors_aware_handler(request, response)

    app.add_exception_handler(RateLimitExceeded, rate_limit_handler)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.add_middleware(BodySizeLimitMiddleware)

    @app.middleware("http")
    async def enforce_https(request: Request, call_next):
        # REQUIRE_HTTPS: nginx terminates TLS and sets X-Forwarded-Proto; anything
        # else (plain http, a misconfigured proxy) is refused at the application.
        if https_required_but_missing(request):
            return _cors_aware_handler(request, JSONResponse(
                status_code=HTTPS_REQUIRED_STATUS,
                content={"success": False, "data": None, "error": "HTTPS required", "errors": None,
                         "metadata": None},
            ))
        return await call_next(request)

    @app.middleware("http")
    async def add_request_id(request: Request, call_next):
        request_id = str(uuid.uuid4())
        request.state.request_id = request_id
        set_request_context(RequestContext(
            request_id=request_id,
            ip_address=get_remote_address(request),
            user_agent=request.headers.get("user-agent"),
        ))
        try:
            response = await call_next(request)
        finally:
            reset()
        response.headers["X-Request-ID"] = request_id
        return response
