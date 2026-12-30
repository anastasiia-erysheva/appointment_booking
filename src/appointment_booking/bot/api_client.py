import logging
from datetime import datetime
from types import TracebackType
from typing import Self

import httpx
from pydantic import BaseModel, TypeAdapter, ValidationError

logger = logging.getLogger(__name__)

DEFAULT_DOCTORS_PAGE_SIZE = 100


class ClinicMeta(BaseModel):
    clinic_timezone: str


class Doctor(BaseModel):
    doctor_id: int
    name: str
    specialty: str


class Service(BaseModel):
    service_id: int
    name: str
    duration_minutes: int
    price: int


class Slot(BaseModel):
    slot_id: int
    doctor_id: int
    room_number: str
    start_time: datetime
    end_time: datetime
    status: str


class Patient(BaseModel):
    patient_id: int
    name: str
    telephone: str


class BookingRequest(BaseModel):
    slot_id: int
    service_id: int
    patient_name: str
    telephone: str
    telegram_id: str | None = None


class Booking(BaseModel):
    slot_id: int
    doctor_id: int
    service_id: int
    patient_id: int
    room_number: str
    start_time: datetime
    end_time: datetime
    status: str
    cancel_token: str | None = None
    doctor: Doctor
    service: Service
    patient: Patient


_DOCTORS_ADAPTER = TypeAdapter(list[Doctor])
_SERVICES_ADAPTER = TypeAdapter(list[Service])
_SLOTS_ADAPTER = TypeAdapter(list[Slot])
_BOOKINGS_ADAPTER = TypeAdapter(list[Booking])


class ApiClientError(Exception):
    """Raised when a backend API request fails or returns invalid data."""


class BookingConflictError(ApiClientError):
    """Raised when a booking request conflicts with current state (HTTP 409)."""

    def __init__(self, message: str, *, error_code: str | None = None) -> None:
        super().__init__(message)
        self.error_code = error_code


class BookingForbiddenError(ApiClientError):
    """Raised when a user is not allowed to act on a booking (HTTP 403)."""

    def __init__(self, message: str, *, error_code: str | None = None) -> None:
        super().__init__(message)
        self.error_code = error_code


class BookingValidationError(ApiClientError):
    """Raised when a booking request is rejected as invalid or stale (HTTP 404/422)."""

    def __init__(self, message: str, *, error_code: str | None = None) -> None:
        super().__init__(message)
        self.error_code = error_code


def _extract_error_code(response: httpx.Response) -> str | None:
    try:
        body = response.json()
    except ValueError:
        return None
    if not isinstance(body, dict):
        return None
    detail = body.get("detail")
    if isinstance(detail, dict):
        code = detail.get("code")
        if isinstance(code, str):
            return code
    return None


class BookingApiClient:
    def __init__(
        self,
        base_url: str,
        *,
        service_token: str | None = None,
        timeout: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._service_token = (service_token or "").strip() or None
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            timeout=timeout,
            transport=transport,
        )

    def _service_headers(self) -> dict[str, str]:
        if self._service_token is None:
            return {}
        return {"X-Service-Token": self._service_token}

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    async def get_doctors_page(
        self,
        *,
        limit: int,
        offset: int = 0,
    ) -> list[Doctor]:
        if limit < 1:
            raise ValueError("limit must be at least 1")
        if offset < 0:
            raise ValueError("offset must be non-negative")

        try:
            response = await self._client.get(
                "/doctors",
                params={"limit": limit, "offset": offset},
            )
            response.raise_for_status()
            return _DOCTORS_ADAPTER.validate_python(response.json())
        except httpx.HTTPStatusError as exc:
            logger.warning(
                "Backend returned HTTP %s for GET /doctors",
                exc.response.status_code,
            )
            raise ApiClientError("Backend service returned an error.") from exc
        except httpx.RequestError as exc:
            logger.warning("Network error while calling GET /doctors: %s", exc)
            raise ApiClientError("Unable to reach the backend service.") from exc
        except (ValueError, ValidationError) as exc:
            logger.warning("Invalid response payload from GET /doctors: %s", exc)
            raise ApiClientError(
                "Received an unexpected response from the backend."
            ) from exc

    async def get_doctors(
        self,
        *,
        page_size: int = DEFAULT_DOCTORS_PAGE_SIZE,
    ) -> list[Doctor]:
        if page_size < 1:
            raise ValueError("page_size must be at least 1")

        doctors: list[Doctor] = []
        offset = 0

        while True:
            page = await self.get_doctors_page(limit=page_size, offset=offset)
            doctors.extend(page)
            if len(page) < page_size:
                break
            offset += len(page)

        return doctors

    async def get_doctor_services(self, doctor_id: int) -> list[Service]:
        if doctor_id < 1:
            raise ValueError("doctor_id must be at least 1")

        try:
            response = await self._client.get(f"/doctors/{doctor_id}/services")
            response.raise_for_status()
            return _SERVICES_ADAPTER.validate_python(response.json())
        except httpx.HTTPStatusError as exc:
            logger.warning(
                "Backend returned HTTP %s for GET /doctors/%s/services",
                exc.response.status_code,
                doctor_id,
            )
            raise ApiClientError("Backend service returned an error.") from exc
        except httpx.RequestError as exc:
            logger.warning(
                "Network error while calling GET /doctors/%s/services: %s",
                doctor_id,
                exc,
            )
            raise ApiClientError("Unable to reach the backend service.") from exc
        except (ValueError, ValidationError) as exc:
            logger.warning(
                "Invalid response payload from GET /doctors/%s/services: %s",
                doctor_id,
                exc,
            )
            raise ApiClientError(
                "Received an unexpected response from the backend."
            ) from exc

    async def get_doctor_slots_page(
        self,
        doctor_id: int,
        *,
        limit: int,
        offset: int = 0,
        only_free: bool = True,
    ) -> list[Slot]:
        if doctor_id < 1:
            raise ValueError("doctor_id must be at least 1")
        if limit < 1:
            raise ValueError("limit must be at least 1")
        if offset < 0:
            raise ValueError("offset must be non-negative")

        try:
            response = await self._client.get(
                f"/doctors/{doctor_id}/slots",
                params={
                    "only_free": only_free,
                    "limit": limit,
                    "offset": offset,
                },
            )
            response.raise_for_status()
            return _SLOTS_ADAPTER.validate_python(response.json())
        except httpx.HTTPStatusError as exc:
            logger.warning(
                "Backend returned HTTP %s for GET /doctors/%s/slots",
                exc.response.status_code,
                doctor_id,
            )
            raise ApiClientError("Backend service returned an error.") from exc
        except httpx.RequestError as exc:
            logger.warning(
                "Network error while calling GET /doctors/%s/slots: %s",
                doctor_id,
                exc,
            )
            raise ApiClientError("Unable to reach the backend service.") from exc
        except (ValueError, ValidationError) as exc:
            logger.warning(
                "Invalid response payload from GET /doctors/%s/slots: %s",
                doctor_id,
                exc,
            )
            raise ApiClientError(
                "Received an unexpected response from the backend."
            ) from exc

    async def create_booking(self, payload: BookingRequest) -> Booking:
        try:
            response = await self._client.post(
                "/bookings",
                json=payload.model_dump(exclude_none=True),
            )
            response.raise_for_status()
            return Booking.model_validate(response.json())
        except httpx.HTTPStatusError as exc:
            status_code = exc.response.status_code
            error_code = _extract_error_code(exc.response)
            logger.warning(
                "Backend returned HTTP %s (code=%s) for POST /bookings",
                status_code,
                error_code,
            )
            if status_code == 409:
                raise BookingConflictError(
                    "Booking conflict occurred.",
                    error_code=error_code,
                ) from exc
            if status_code in (404, 422):
                raise BookingValidationError(
                    "Booking request could not be processed.",
                    error_code=error_code,
                ) from exc
            raise ApiClientError("Backend service returned an error.") from exc
        except httpx.RequestError as exc:
            logger.warning("Network error while calling POST /bookings: %s", exc)
            raise ApiClientError("Unable to reach the backend service.") from exc
        except (ValueError, ValidationError) as exc:
            logger.warning("Invalid response payload from POST /bookings: %s", exc)
            raise ApiClientError(
                "Received an unexpected response from the backend."
            ) from exc

    async def get_bookings_by_telegram(
        self,
        telegram_id: str,
        *,
        limit: int = 20,
        offset: int = 0,
    ) -> list[Booking]:
        cleaned_telegram_id = telegram_id.strip()
        if not cleaned_telegram_id:
            raise ValueError("telegram_id must not be empty")
        if limit < 1:
            raise ValueError("limit must be at least 1")
        if offset < 0:
            raise ValueError("offset must be non-negative")

        try:
            response = await self._client.get(
                f"/bookings/by-telegram/{cleaned_telegram_id}",
                params={"limit": limit, "offset": offset},
                headers=self._service_headers(),
            )
            response.raise_for_status()
            return _BOOKINGS_ADAPTER.validate_python(response.json())
        except httpx.HTTPStatusError as exc:
            logger.warning(
                "Backend returned HTTP %s for GET /bookings/by-telegram/%s",
                exc.response.status_code,
                cleaned_telegram_id,
            )
            raise ApiClientError("Backend service returned an error.") from exc
        except httpx.RequestError as exc:
            logger.warning(
                "Network error while calling GET /bookings/by-telegram/%s: %s",
                cleaned_telegram_id,
                exc,
            )
            raise ApiClientError("Unable to reach the backend service.") from exc
        except (ValueError, ValidationError) as exc:
            logger.warning(
                "Invalid response payload from GET /bookings/by-telegram/%s: %s",
                cleaned_telegram_id,
                exc,
            )
            raise ApiClientError(
                "Received an unexpected response from the backend."
            ) from exc

    async def cancel_booking(
        self,
        slot_id: int,
        *,
        telegram_id: str,
        cancel_token_prefix: str | None = None,
    ) -> Slot:
        if slot_id < 1:
            raise ValueError("slot_id must be at least 1")
        cleaned_telegram_id = telegram_id.strip()
        if not cleaned_telegram_id:
            raise ValueError("telegram_id must not be empty")

        payload: dict[str, str] = {"telegram_id": cleaned_telegram_id}
        if cancel_token_prefix is not None:
            cleaned_prefix = cancel_token_prefix.strip()
            if not cleaned_prefix:
                raise ValueError("cancel_token_prefix must not be empty")
            payload["cancel_token_prefix"] = cleaned_prefix

        try:
            response = await self._client.patch(
                f"/bookings/{slot_id}/cancel",
                json=payload,
                headers=self._service_headers(),
            )
            response.raise_for_status()
            return Slot.model_validate(response.json())
        except httpx.HTTPStatusError as exc:
            status_code = exc.response.status_code
            error_code = _extract_error_code(exc.response)
            logger.warning(
                "Backend returned HTTP %s (code=%s) for PATCH /bookings/%s/cancel",
                status_code,
                error_code,
                slot_id,
            )
            if status_code == 403:
                raise BookingForbiddenError(
                    "You can only cancel your own bookings.",
                    error_code=error_code,
                ) from exc
            if status_code == 409:
                raise BookingConflictError(
                    "Booking conflict occurred.",
                    error_code=error_code,
                ) from exc
            if status_code in (404, 422):
                raise BookingValidationError(
                    "Booking cancellation could not be processed.",
                    error_code=error_code,
                ) from exc
            raise ApiClientError("Backend service returned an error.") from exc
        except httpx.RequestError as exc:
            logger.warning(
                "Network error while calling PATCH /bookings/%s/cancel: %s",
                slot_id,
                exc,
            )
            raise ApiClientError("Unable to reach the backend service.") from exc
        except (ValueError, ValidationError) as exc:
            logger.warning(
                "Invalid response payload from PATCH /bookings/%s/cancel: %s",
                slot_id,
                exc,
            )
            raise ApiClientError(
                "Received an unexpected response from the backend."
            ) from exc

    async def get_clinic_timezone(self) -> str:
        try:
            response = await self._client.get("/meta")
            response.raise_for_status()
            meta = ClinicMeta.model_validate(response.json())
            tz_name = meta.clinic_timezone.strip()
            if not tz_name:
                raise ValueError("clinic_timezone must not be empty")
            return tz_name
        except httpx.HTTPStatusError as exc:
            logger.warning(
                "Backend returned HTTP %s for GET /meta",
                exc.response.status_code,
            )
            raise ApiClientError("Backend service returned an error.") from exc
        except httpx.RequestError as exc:
            logger.warning("Network error while calling GET /meta: %s", exc)
            raise ApiClientError("Unable to reach the backend service.") from exc
        except (ValueError, ValidationError) as exc:
            logger.warning(
                "Invalid response payload from GET /meta: %s",
                exc,
            )
            raise ApiClientError(
                "Received an unexpected response from the backend."
            ) from exc
