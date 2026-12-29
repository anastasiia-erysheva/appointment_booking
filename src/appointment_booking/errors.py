from enum import Enum
from typing import Any

from fastapi import HTTPException, Request, status
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException


class ErrorCode(str, Enum):
    """Machine-readable error codes returned to API clients."""

    # Booking-specific business errors
    SLOT_NOT_FOUND = "slot_not_found"
    SLOT_TAKEN = "slot_taken"
    SLOT_NOT_BOOKED = "slot_not_booked"
    SLOT_IN_PAST = "slot_in_past"
    BOOKING_FORBIDDEN = "booking_forbidden"
    SERVICE_NOT_FOUND = "service_not_found"
    SERVICE_NOT_PROVIDED = "service_not_provided"
    SERVICE_TOO_LONG = "service_too_long"
    PATIENT_EMAIL_CONFLICT = "patient_email_conflict"
    PATIENT_TELEGRAM_CONFLICT = "patient_telegram_conflict"

    # Fallbacks for plain HTTPException
    UNAUTHORIZED = "unauthorized"
    NOT_FOUND = "not_found"
    CONFLICT = "conflict"
    BAD_REQUEST = "bad_request"
    INTERNAL_ERROR = "internal_error"


class AppError(HTTPException):
    """HTTP error carrying a stable machine-readable code and a human message."""

    def __init__(self, status_code: int, code: ErrorCode, message: str) -> None:
        super().__init__(
            status_code=status_code,
            detail={"code": code.value, "message": message},
        )


def _fallback_code(status_code: int) -> ErrorCode:
    if status_code == status.HTTP_401_UNAUTHORIZED:
        return ErrorCode.UNAUTHORIZED
    if status_code == status.HTTP_404_NOT_FOUND:
        return ErrorCode.NOT_FOUND
    if status_code == status.HTTP_409_CONFLICT:
        return ErrorCode.CONFLICT
    return ErrorCode.BAD_REQUEST


async def http_exception_handler(
    request: Request, exc: StarletteHTTPException
) -> JSONResponse:
    """Render every HTTPException as {"detail": {"code": ..., "message": ...}}."""
    detail: Any = exc.detail
    if not (isinstance(detail, dict) and {"code", "message"} <= detail.keys()):
        detail = {
            "code": _fallback_code(exc.status_code).value,
            "message": str(detail),
        }
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": detail},
        headers=getattr(exc, "headers", None),
    )
