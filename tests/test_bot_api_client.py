import json
from datetime import UTC, datetime

import httpx
import pytest

from appointment_booking.bot.api_client import (
    ApiClientError,
    Booking,
    BookingApiClient,
    BookingConflictError,
    BookingForbiddenError,
    BookingRequest,
    BookingValidationError,
    Doctor,
    Patient,
    Service,
    Slot,
)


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


async def test_get_doctor_services_success() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/doctors/3/services"
        return httpx.Response(
            status_code=200,
            json=[
                {
                    "service_id": 10,
                    "name": "Consultation",
                    "duration_minutes": 30,
                    "price": 1500,
                }
            ],
        )

    transport = httpx.MockTransport(handler)
    async with BookingApiClient(
        base_url="http://test-api",
        transport=transport,
    ) as api_client:
        services = await api_client.get_doctor_services(3)

    assert services == [
        Service(service_id=10, name="Consultation", duration_minutes=30, price=1500)
    ]


async def test_get_doctor_services_invalid_id() -> None:
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json=[]))
    async with BookingApiClient(
        base_url="http://test-api",
        transport=transport,
    ) as api_client:
        with pytest.raises(ValueError, match="doctor_id"):
            await api_client.get_doctor_services(0)


async def test_get_doctor_slots_page_success() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/doctors/5/slots"
        assert request.url.params["only_free"] == "true"
        assert request.url.params["limit"] == "11"
        assert request.url.params["offset"] == "10"
        return httpx.Response(
            status_code=200,
            json=[
                {
                    "slot_id": 42,
                    "doctor_id": 5,
                    "room_number": "101",
                    "start_time": "2027-01-10T09:00:00Z",
                    "end_time": "2027-01-10T09:30:00Z",
                    "status": "free",
                }
            ],
        )

    transport = httpx.MockTransport(handler)
    async with BookingApiClient(
        base_url="http://test-api",
        transport=transport,
    ) as api_client:
        slots = await api_client.get_doctor_slots_page(5, limit=11, offset=10)

    assert slots == [
        Slot(
            slot_id=42,
            doctor_id=5,
            room_number="101",
            start_time=datetime(2027, 1, 10, 9, 0, tzinfo=UTC),
            end_time=datetime(2027, 1, 10, 9, 30, tzinfo=UTC),
            status="free",
        )
    ]


async def test_get_doctor_slots_page_invalid_args() -> None:
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json=[]))
    async with BookingApiClient(
        base_url="http://test-api",
        transport=transport,
    ) as api_client:
        with pytest.raises(ValueError, match="doctor_id"):
            await api_client.get_doctor_slots_page(0, limit=10)
        with pytest.raises(ValueError, match="limit"):
            await api_client.get_doctor_slots_page(1, limit=0)
        with pytest.raises(ValueError, match="offset"):
            await api_client.get_doctor_slots_page(1, limit=10, offset=-1)


def _sample_booking_response() -> dict[str, object]:
    return {
        "slot_id": 42,
        "doctor_id": 5,
        "service_id": 10,
        "patient_id": 7,
        "room_number": "101",
        "start_time": "2027-01-10T09:00:00Z",
        "end_time": "2027-01-10T09:30:00Z",
        "status": "booked",
        "cancel_token": "tok_abc",
        "doctor": {
            "doctor_id": 5,
            "name": "Alice Smith",
            "specialty": "Cardiologist",
        },
        "service": {
            "service_id": 10,
            "name": "Consultation",
            "duration_minutes": 30,
            "price": 1500,
        },
        "patient": {
            "patient_id": 7,
            "name": "Jane Doe",
            "telephone": "+905551234567",
        },
    }


async def test_create_booking_success_201() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/bookings"
        body = json.loads(request.content.decode())
        assert body == {
            "slot_id": 42,
            "service_id": 10,
            "patient_name": "Jane Doe",
            "telephone": "+905551234567",
            "telegram_id": "999888",
        }
        return httpx.Response(status_code=201, json=_sample_booking_response())

    transport = httpx.MockTransport(handler)
    async with BookingApiClient(
        base_url="http://test-api",
        transport=transport,
    ) as api_client:
        booking = await api_client.create_booking(
            BookingRequest(
                slot_id=42,
                service_id=10,
                patient_name="Jane Doe",
                telephone="+905551234567",
                telegram_id="999888",
            )
        )

    assert booking == Booking(
        slot_id=42,
        doctor_id=5,
        service_id=10,
        patient_id=7,
        room_number="101",
        start_time=datetime(2027, 1, 10, 9, 0, tzinfo=UTC),
        end_time=datetime(2027, 1, 10, 9, 30, tzinfo=UTC),
        status="booked",
        cancel_token="tok_abc",
        doctor=Doctor(doctor_id=5, name="Alice Smith", specialty="Cardiologist"),
        service=Service(
            service_id=10, name="Consultation", duration_minutes=30, price=1500
        ),
        patient=Patient(patient_id=7, name="Jane Doe", telephone="+905551234567"),
    )


async def test_create_booking_idempotent_200() -> None:
    transport = httpx.MockTransport(
        lambda _: httpx.Response(status_code=200, json=_sample_booking_response())
    )
    async with BookingApiClient(
        base_url="http://test-api",
        transport=transport,
    ) as api_client:
        booking = await api_client.create_booking(
            BookingRequest(
                slot_id=42,
                service_id=10,
                patient_name="Jane Doe",
                telephone="+905551234567",
            )
        )

    assert booking.slot_id == 42


async def test_create_booking_conflict_slot_taken() -> None:
    transport = httpx.MockTransport(
        lambda _: httpx.Response(
            status_code=409,
            json={
                "detail": {
                    "code": "slot_taken",
                    "message": "Slot is not available for booking",
                }
            },
        )
    )
    async with BookingApiClient(
        base_url="http://test-api",
        transport=transport,
    ) as api_client:
        with pytest.raises(BookingConflictError) as exc_info:
            await api_client.create_booking(
                BookingRequest(
                    slot_id=42,
                    service_id=10,
                    patient_name="Jane Doe",
                    telephone="+905551234567",
                )
            )

    assert exc_info.value.error_code == "slot_taken"


async def test_create_booking_conflict_telegram() -> None:
    transport = httpx.MockTransport(
        lambda _: httpx.Response(
            status_code=409,
            json={
                "detail": {
                    "code": "patient_telegram_conflict",
                    "message": "Patient with this telegram_id already exists",
                }
            },
        )
    )
    async with BookingApiClient(
        base_url="http://test-api",
        transport=transport,
    ) as api_client:
        with pytest.raises(BookingConflictError) as exc_info:
            await api_client.create_booking(
                BookingRequest(
                    slot_id=42,
                    service_id=10,
                    patient_name="Jane Doe",
                    telephone="+905551234567",
                    telegram_id="999888",
                )
            )

    assert exc_info.value.error_code == "patient_telegram_conflict"


async def test_create_booking_validation_error_422() -> None:
    transport = httpx.MockTransport(
        lambda _: httpx.Response(
            status_code=422,
            json={
                "detail": {
                    "code": "slot_in_past",
                    "message": "Cannot book a slot in the past",
                }
            },
        )
    )
    async with BookingApiClient(
        base_url="http://test-api",
        transport=transport,
    ) as api_client:
        with pytest.raises(BookingValidationError) as exc_info:
            await api_client.create_booking(
                BookingRequest(
                    slot_id=42,
                    service_id=10,
                    patient_name="Jane Doe",
                    telephone="+905551234567",
                )
            )

    assert exc_info.value.error_code == "slot_in_past"


async def test_create_booking_network_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Connection refused", request=request)

    transport = httpx.MockTransport(handler)
    async with BookingApiClient(
        base_url="http://test-api",
        transport=transport,
    ) as api_client:
        with pytest.raises(ApiClientError):
            await api_client.create_booking(
                BookingRequest(
                    slot_id=42,
                    service_id=10,
                    patient_name="Jane Doe",
                    telephone="+905551234567",
                )
            )


async def test_get_bookings_by_telegram_success() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/bookings/by-telegram/999888"
        assert request.url.params["limit"] == "20"
        assert request.url.params["offset"] == "0"
        assert request.headers["X-Service-Token"] == "secret-svc-token"
        return httpx.Response(status_code=200, json=[_sample_booking_response()])

    transport = httpx.MockTransport(handler)
    async with BookingApiClient(
        base_url="http://test-api",
        service_token="secret-svc-token",
        transport=transport,
    ) as api_client:
        bookings = await api_client.get_bookings_by_telegram("999888")

    assert len(bookings) == 1
    assert bookings[0] == Booking.model_validate(_sample_booking_response())


async def test_get_bookings_by_telegram_invalid_args() -> None:
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json=[]))
    async with BookingApiClient(
        base_url="http://test-api",
        transport=transport,
    ) as api_client:
        with pytest.raises(ValueError, match="telegram_id"):
            await api_client.get_bookings_by_telegram("   ")
        with pytest.raises(ValueError, match="limit"):
            await api_client.get_bookings_by_telegram("123", limit=0)
        with pytest.raises(ValueError, match="offset"):
            await api_client.get_bookings_by_telegram("123", offset=-1)


async def test_get_bookings_by_telegram_http_error() -> None:
    transport = httpx.MockTransport(
        lambda _: httpx.Response(status_code=500, json={"detail": "boom"})
    )
    async with BookingApiClient(
        base_url="http://test-api",
        transport=transport,
    ) as api_client:
        with pytest.raises(ApiClientError):
            await api_client.get_bookings_by_telegram("999888")


async def test_cancel_booking_success() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "PATCH"
        assert request.url.path == "/bookings/42/cancel"
        assert request.headers["X-Service-Token"] == "secret-svc-token"
        assert json.loads(request.content.decode()) == {
            "telegram_id": "999888",
            "cancel_token_prefix": "0123456789abcdef",
        }
        return httpx.Response(
            status_code=200,
            json={
                "slot_id": 42,
                "doctor_id": 5,
                "room_number": "101",
                "start_time": "2027-01-10T09:00:00Z",
                "end_time": "2027-01-10T09:30:00Z",
                "status": "free",
            },
        )

    transport = httpx.MockTransport(handler)
    async with BookingApiClient(
        base_url="http://test-api",
        service_token="secret-svc-token",
        transport=transport,
    ) as api_client:
        slot = await api_client.cancel_booking(
            42,
            telegram_id="999888",
            cancel_token_prefix="0123456789abcdef",
        )

    assert slot.slot_id == 42
    assert slot.status == "free"


async def test_cancel_booking_forbidden_403() -> None:
    transport = httpx.MockTransport(
        lambda _: httpx.Response(
            status_code=403,
            json={
                "detail": {
                    "code": "booking_forbidden",
                    "message": "You can only cancel your own bookings",
                }
            },
        )
    )
    async with BookingApiClient(
        base_url="http://test-api",
        transport=transport,
    ) as api_client:
        with pytest.raises(BookingForbiddenError) as exc_info:
            await api_client.cancel_booking(42, telegram_id="999888")

    assert exc_info.value.error_code == "booking_forbidden"


async def test_cancel_booking_conflict_409() -> None:
    transport = httpx.MockTransport(
        lambda _: httpx.Response(
            status_code=409,
            json={
                "detail": {
                    "code": "slot_not_booked",
                    "message": "Slot is not booked",
                }
            },
        )
    )
    async with BookingApiClient(
        base_url="http://test-api",
        transport=transport,
    ) as api_client:
        with pytest.raises(BookingConflictError) as exc_info:
            await api_client.cancel_booking(42, telegram_id="999888")

    assert exc_info.value.error_code == "slot_not_booked"


async def test_cancel_booking_validation_error_404() -> None:
    transport = httpx.MockTransport(
        lambda _: httpx.Response(
            status_code=404,
            json={"detail": {"code": "slot_not_found", "message": "Slot not found"}},
        )
    )
    async with BookingApiClient(
        base_url="http://test-api",
        transport=transport,
    ) as api_client:
        with pytest.raises(BookingValidationError) as exc_info:
            await api_client.cancel_booking(42, telegram_id="999888")

    assert exc_info.value.error_code == "slot_not_found"


async def test_cancel_booking_invalid_args() -> None:
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json={}))
    async with BookingApiClient(
        base_url="http://test-api",
        transport=transport,
    ) as api_client:
        with pytest.raises(ValueError, match="slot_id"):
            await api_client.cancel_booking(0, telegram_id="123")
        with pytest.raises(ValueError, match="telegram_id"):
            await api_client.cancel_booking(1, telegram_id=" ")
