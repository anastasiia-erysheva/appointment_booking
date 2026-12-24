import httpx
import pytest

from appointment_booking.bot.api_client import ApiClientError, BookingApiClient, Doctor


async def test_get_doctors_page_success() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/doctors"
        assert request.url.params["limit"] == "11"
        assert request.url.params["offset"] == "10"
        return httpx.Response(
            status_code=200,
            json=[
                {
                    "doctor_id": 11,
                    "name": "Alice Smith",
                    "specialty": "Cardiologist",
                },
            ],
        )

    transport = httpx.MockTransport(handler)
    async with BookingApiClient(
        base_url="http://test-api",
        transport=transport,
    ) as api_client:
        doctors = await api_client.get_doctors_page(limit=11, offset=10)

    assert doctors == [
        Doctor(doctor_id=11, name="Alice Smith", specialty="Cardiologist"),
    ]


async def test_get_doctors_page_invalid_args() -> None:
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json=[]))
    async with BookingApiClient(
        base_url="http://test-api",
        transport=transport,
    ) as api_client:
        with pytest.raises(ValueError, match="limit"):
            await api_client.get_doctors_page(limit=0)
        with pytest.raises(ValueError, match="offset"):
            await api_client.get_doctors_page(limit=10, offset=-1)


async def test_get_doctors_success() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/doctors"
        assert request.url.params["limit"] == "100"
        assert request.url.params["offset"] == "0"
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
        Doctor(doctor_id=1, name="Alice Smith", specialty="Cardiologist"),
        Doctor(doctor_id=2, name="Bob Jones", specialty="Dermatologist"),
    ]


async def test_get_doctors_pagination() -> None:
    all_doctors = [
        {"doctor_id": 1, "name": "Alice Smith", "specialty": "Cardiologist"},
        {"doctor_id": 2, "name": "Bob Jones", "specialty": "Dermatologist"},
        {"doctor_id": 3, "name": "Carol White", "specialty": "Neurologist"},
    ]
    seen_requests: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/doctors"
        limit = int(request.url.params["limit"])
        offset = int(request.url.params["offset"])
        seen_requests.append(
            (request.url.params["limit"], request.url.params["offset"])
        )
        return httpx.Response(
            status_code=200,
            json=all_doctors[offset : offset + limit],
        )

    transport = httpx.MockTransport(handler)
    async with BookingApiClient(
        base_url="http://test-api",
        transport=transport,
    ) as api_client:
        doctors = await api_client.get_doctors(page_size=2)

    assert seen_requests == [("2", "0"), ("2", "2")]
    assert doctors == [Doctor.model_validate(item) for item in all_doctors]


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
