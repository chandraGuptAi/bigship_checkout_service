"""Domain error hierarchy and the single error envelope used by every response.

Modules raise subclasses of :class:`AppError`. Handlers translate those into ``{"error": {...}}`` with a stable
``code``. Unexpected exceptions become ``500 internal_error``: no stack trace, no provider message, no echoed input.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.logging import request_id_var

logger = logging.getLogger("app.errors")


class AppError(Exception):
    status_code: int = 400
    code: str = "bad_request"
    message: str = "The request could not be processed."
    fallback: bool = False

    def __init__(
        self,
        message: str | None = None,
        *,
        code: str | None = None,
        details: list[dict[str, Any]] | None = None,
        fallback: bool | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.message = message or self.message
        self.code = code or self.code
        self.details = details or []
        if fallback is not None:
            self.fallback = fallback
        self.headers = headers or {}
        super().__init__(self.message)


class BadRequest(AppError):
    pass


class Unauthenticated(AppError):
    status_code = 401
    code = "unauthenticated"
    message = "Authentication is required."


class Forbidden(AppError):
    status_code = 403
    code = "forbidden"
    message = "You do not have permission to perform this action."


class EntitlementRequired(Forbidden):
    code = "entitlement_required"
    message = "This feature is not enabled for this store."
    fallback = True


class FeatureDisabled(Forbidden):
    code = "feature_disabled"
    message = "The merchant has switched this feature off for this store."
    fallback = True


class ReauthenticationRequired(Forbidden):
    code = "reauthentication_required"
    message = "Verify the phone number again to make this change."


class NotFound(AppError):
    status_code = 404
    code = "not_found"
    message = "The requested resource was not found."


class Conflict(AppError):
    status_code = 409
    code = "conflict"
    message = "The request conflicts with the current state."


class InvalidStateTransition(Conflict):
    code = "invalid_state_transition"
    message = "This action is not allowed in the current state."


class Gone(AppError):
    status_code = 410
    code = "gone"
    message = "This resource is no longer available."


class PreconditionFailed(AppError):
    status_code = 412
    code = "precondition_failed"
    message = "The resource has changed. Fetch the latest version and retry."


class PreconditionRequired(AppError):
    status_code = 428
    code = "precondition_required"
    message = "An If-Match header with the current ETag is required."


class PayloadTooLarge(AppError):
    status_code = 413
    code = "payload_too_large"
    message = "The request body is too large."


class ValidationFailed(AppError):
    status_code = 422
    code = "validation_failed"
    message = "The request failed validation."


class RateLimited(AppError):
    status_code = 429
    code = "rate_limited"
    message = "Too many requests. Please retry later."

    def __init__(self, retry_after_s: int, **kwargs: Any) -> None:
        super().__init__(headers={"Retry-After": str(max(1, retry_after_s))}, **kwargs)


class DependencyUnavailable(AppError):
    status_code = 503
    code = "dependency_unavailable"
    message = "A required service is temporarily unavailable."
    fallback = True


def error_body(
    *, code: str, message: str, details: list[dict[str, Any]] | None = None, fallback: bool = False
) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message, "request_id": request_id_var.get()}
    if details:
        err["details"] = details
    if fallback:
        err["fallback"] = True
    return {"error": err}


def _sanitise_validation_errors(exc: RequestValidationError) -> list[dict[str, Any]]:
    """Field path + error type only. Never the submitted value or pydantic's message (which may quote input)."""
    out: list[dict[str, Any]] = []
    for err in exc.errors()[:20]:
        loc = [str(p) for p in err.get("loc", ())]
        out.append({"field": ".".join(loc), "issue": str(err.get("type", "invalid"))})
    return out


_HTTP_CODES = {
    400: "bad_request",
    401: "unauthenticated",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    406: "not_acceptable",
    409: "conflict",
    413: "payload_too_large",
    415: "unsupported_media_type",
    429: "rate_limited",
}
_HTTP_MESSAGES = {
    404: NotFound.message,
    405: "Method not allowed.",
    413: PayloadTooLarge.message,
    429: RateLimited.message,
}


def install_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(AppError)
    async def _app_error(_: Request, exc: AppError) -> JSONResponse:
        if exc.status_code >= 500:
            logger.warning("dependency failure", extra={"ctx": {"code": exc.code}})
        return JSONResponse(
            status_code=exc.status_code,
            content=error_body(code=exc.code, message=exc.message, details=exc.details, fallback=exc.fallback),
            headers=exc.headers,
        )

    @app.exception_handler(RequestValidationError)
    async def _validation(_: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content=error_body(
                code=ValidationFailed.code,
                message=ValidationFailed.message,
                details=_sanitise_validation_errors(exc),
            ),
        )

    @app.exception_handler(StarletteHTTPException)
    async def _http(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = _HTTP_CODES.get(exc.status_code, "internal_error" if exc.status_code >= 500 else "bad_request")
        # Fixed messages per status; framework detail strings are never forwarded.
        message = _HTTP_MESSAGES.get(exc.status_code, "Request failed.")
        return JSONResponse(
            status_code=exc.status_code,
            content=error_body(code=code, message=message),
            headers=getattr(exc, "headers", None),
        )

    @app.exception_handler(Exception)
    async def _unhandled(_: Request, exc: Exception) -> JSONResponse:
        logger.error("unhandled exception", exc_info=exc)
        return JSONResponse(
            status_code=500,
            content=error_body(code="internal_error", message="An unexpected error occurred."),
        )
