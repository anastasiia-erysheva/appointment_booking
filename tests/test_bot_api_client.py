import httpx
import pytest

from appointment_booking.bot.api_client import ApiClientError, BookingApiClient
from appointment_booking.schemas import DoctorRead


async def test_get_doctors_success() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/doctors"
        return httpx.Response(
            status_code=200,
            json=[
                {
                    "doctor_id": 1,
                    "name": "Alice Smith",
                    "specialty": "Cardiologist",
                },
                {
                    "doctor_id": 2,
                    "name": "Bob Jones",
                    "specialty": "Dermatologist",
                },
            ],
        )

    transport = httpx.MockTransport(handler)
    async with BookingApiClient(
        base_url="http://test-api",
        transport=transport,
    ) as api_client:
        doctors = await api_client.get_doctors()

    assert doctors == [
        DoctorRead(doctor_id=1, name="Alice Smith", specialty="Cardiologist"),
        DoctorRead(doctor_id=2, name="Bob Jones", specialty="Dermatologist"),
    ]


async def test_get_doctors_http_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status_code=500,
            json={"detail": "Internal database failure"},
        )

    transport = httpx.MockTransport(handler)
    async with BookingApiClient(
        base_url="http://test-api",
        transport=transport,
    ) as api_client:
        with pytest.raises(ApiClientError) as exc_info:
            await api_client.get_doctors()

    assert "Internal database failure" not in str(exc_info.value)


async def test_get_doctors_network_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Connection refused", request=request)

    transport = httpx.MockTransport(handler)
    async with BookingApiClient(
        base_url="http://test-api",
        transport=transport,
    ) as api_client:
        with pytest.raises(ApiClientError):
            await api_client.get_doctors()
