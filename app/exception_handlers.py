import logging

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from app.config import settings

logger = logging.getLogger(__name__)
from app.exceptions import (
    AccountDisabledError,
    AccountLockedError,
    AccountPendingApprovalError,
    AuthenticationError,
    AuthorizationError,
    ConflictError,
    EmailNotVerifiedError,
    InsufficientCreditsError,
    NotFoundError,
    PayloadTooLargeError,
    ValidationError,
)


def loc_to_field(loc) -> str:
    """Pydantic loc tuple -> contract field path: ('body','modules',3,'cluster') -> 'modules[3].cluster'."""
    parts = [p for p in loc]
    if parts and parts[0] == "body":
        parts = parts[1:]
    out = ""
    for part in parts:
        if isinstance(part, int):
            out += f"[{part}]"
        else:
            out += ("." if out else "") + str(part)
    return out or "body"


def _make_response(
    request: Request,
    status: int,
    error: str,
    headers: dict[str, str] | None = None,
    errors: list[dict] | None = None,
) -> JSONResponse:
    """Error envelope. `errors` is the structured per-field list (422 only):
    {"success": false, "error": "<summary>", "errors": [{"field", "message"}]}."""
    response = JSONResponse(
        status_code=status,
        content={"success": False, "data": None, "error": error, "errors": errors or None, "metadata": None},
        headers=headers,
    )
    origin = request.headers.get("origin", "")
    if origin in settings.cors_origins:
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Access-Control-Allow-Credentials"] = "true"
    return response


def setup_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(NotFoundError)
    async def not_found_handler(request: Request, exc: NotFoundError):
        return _make_response(request, 404, str(exc))

    @app.exception_handler(AuthenticationError)
    async def auth_error_handler(request: Request, exc: AuthenticationError):
        return _make_response(request, 401, str(exc))

    @app.exception_handler(AuthorizationError)
    async def authz_error_handler(request: Request, exc: AuthorizationError):
        return _make_response(request, 403, str(exc))

    @app.exception_handler(AccountLockedError)
    async def account_locked_handler(request: Request, exc: AccountLockedError):
        return _make_response(
            request, 429, str(exc), headers={"Retry-After": str(exc.retry_after_seconds)}
        )

    @app.exception_handler(EmailNotVerifiedError)
    async def email_not_verified_handler(request: Request, exc: EmailNotVerifiedError):
        return _make_response(request, 403, str(exc))

    @app.exception_handler(AccountPendingApprovalError)
    async def account_pending_handler(request: Request, exc: AccountPendingApprovalError):
        return _make_response(request, 403, str(exc))

    @app.exception_handler(AccountDisabledError)
    async def account_disabled_handler(request: Request, exc: AccountDisabledError):
        return _make_response(request, 403, str(exc))

    @app.exception_handler(ConflictError)
    async def conflict_handler(request: Request, exc: ConflictError):
        return _make_response(request, 409, str(exc))

    @app.exception_handler(ValidationError)
    async def validation_handler(request: Request, exc: ValidationError):
        return _make_response(request, 422, str(exc), errors=exc.errors or None)

    @app.exception_handler(PayloadTooLargeError)
    async def payload_too_large_handler(request: Request, exc: PayloadTooLargeError):
        return _make_response(request, 413, str(exc))

    @app.exception_handler(InsufficientCreditsError)
    async def insufficient_credits_handler(request: Request, exc: InsufficientCreditsError):
        return _make_response(request, 402, str(exc))

    @app.exception_handler(RequestValidationError)
    async def request_validation_handler(request: Request, exc: RequestValidationError):
        errors = [{"field": loc_to_field(e["loc"]), "message": e["msg"]} for e in exc.errors()]
        summary = "; ".join(f"{e['field']}: {e['message']}" for e in errors)
        return _make_response(request, 422, summary or "Invalid request", errors=errors)

    @app.exception_handler(Exception)
    async def internal_error_handler(request: Request, exc: Exception):
        # Details stay in the server log (with the request id); clients get a generic message.
        logger.exception(
            "unhandled error request_id=%s path=%s",
            getattr(request.state, "request_id", None), request.url.path,
        )
        return _make_response(request, 500, "Internal server error")
