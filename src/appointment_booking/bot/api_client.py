import logging
from types import TracebackType
from typing import Self

import httpx
from pydantic import BaseModel, TypeAdapter, ValidationError

logger = logging.getLogger(__name__)

DEFAULT_DOCTORS_PAGE_SIZE = 100


class Doctor(BaseModel):
    doctor_id: int
    name: str
    specialty: str


_DOCTORS_ADAPTER = TypeAdapter(list[Doctor])


class ApiClientError(Exception):
    """Raised when a backend API request fails or returns invalid data."""


class BookingApiClient:
    def __init__(
        self,
        base_url: str,
        *,
        timeout: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            timeout=timeout,
            transport=transport,
        )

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
