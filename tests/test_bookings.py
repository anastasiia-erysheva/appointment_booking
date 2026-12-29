import asyncio
import hashlib
from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from appointment_booking.config import settings
from appointment_booking.models import (
    Doctor,
    DoctorService,
    Patient,
    Service,
    Slot,
    SlotStatus,
)
from appointment_booking.routers import bookings as bookings_router

PHONE = "+905551234567"


async def _create_doctor_with_service(
    db_session: AsyncSession,
) -> tuple[Doctor, Service]:
    doctor = Doctor(name="Ivan Ivanov", specialty="Therapist")
    service = Service(name="Consultation", duration_minutes=30, price=1000)
    db_session.add_all([doctor, service])
    await db_session.flush()
    db_session.add(
        DoctorService(doctor_id=doctor.doctor_id, service_id=service.service_id)
    )
    await db_session.commit()
    return doctor, service


async def _create_slot(
    db_session: AsyncSession,
    doctor_id: int,
    start_time: datetime | None = None,
    room_number: str = "101",
    status: SlotStatus = SlotStatus.FREE,
    duration_minutes: int = 30,
) -> Slot:
    start = start_time or datetime.now(UTC) + timedelta(days=1)
    slot = Slot(
        doctor_id=doctor_id,
        room_number=room_number,
        start_time=start,
        end_time=start + timedelta(minutes=duration_minutes),
        status=status,
    )
    db_session.add(slot)
    await db_session.commit()
    await db_session.refresh(slot)
    return slot


def _payload(slot_id: int, service_id: int, **overrides: object) -> dict:
    data: dict = {
        "slot_id": slot_id,
        "service_id": service_id,
        "patient_name": "Anna Ivanova",
        "telephone": PHONE,
    }
    data.update(overrides)
    return data


def _error(response: Response) -> dict:
    return response.json()["detail"]


async def _count_patients(db_session: AsyncSession) -> int:
    result = await db_session.execute(select(func.count()).select_from(Patient))
    return result.scalar_one()


# --- POST /bookings: success ---


async def test_create_booking_success(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    doctor, service = await _create_doctor_with_service(db_session)
    slot = await _create_slot(db_session, doctor.doctor_id)

    response = await client.post(
        "/bookings",
        json=_payload(
            slot.slot_id,
            service.service_id,
            telephone="+90 (555) 123-45-67",
            email="",
            telegram_id="  ",
        ),
    )

    assert response.status_code == 201
    body = response.json()
    assert body["slot_id"] == slot.slot_id
    assert body["doctor_id"] == doctor.doctor_id
    assert body["service_id"] == service.service_id
    assert body["room_number"] == "101"
    assert body["status"] == "booked"

    patient = (await db_session.execute(select(Patient))).scalar_one()
    assert body["patient_id"] == patient.patient_id
    assert body["doctor"] == {
        "doctor_id": doctor.doctor_id,
        "name": "Ivan Ivanov",
        "specialty": "Therapist",
    }
    assert body["service"] == {
        "service_id": service.service_id,
        "name": "Consultation",
        "duration_minutes": 30,
        "price": 1000,
    }
    assert body["patient"] == {
        "patient_id": patient.patient_id,
        "name": "Anna Ivanova",
        "telephone": PHONE,
    }
    assert patient.telephone == PHONE
    assert patient.email is None
    assert patient.telegram_id is None

    await db_session.refresh(slot)
    assert slot.status == SlotStatus.BOOKED
    assert slot.patient_id == patient.patient_id
    assert slot.service_id == service.service_id
    assert isinstance(body["cancel_token"], str)
    assert len(body["cancel_token"]) >= 32
    assert slot.cancel_token == body["cancel_token"]


async def test_create_booking_reuses_existing_patient(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    doctor, service = await _create_doctor_with_service(db_session)
    slot_1 = await _create_slot(db_session, doctor.doctor_id, room_number="101")
    slot_2 = await _create_slot(
        db_session,
        doctor.doctor_id,
        start_time=datetime.now(UTC) + timedelta(days=2),
        room_number="102",
    )

    first = await client.post(
        "/bookings", json=_payload(slot_1.slot_id, service.service_id)
    )
    second = await client.post(
        "/bookings",
        json=_payload(slot_2.slot_id, service.service_id, telephone="+905551234567"),
    )

    assert first.status_code == 201
    assert second.status_code == 201
    assert first.json()["patient_id"] == second.json()["patient_id"]
    assert await _count_patients(db_session) == 1


# --- POST /bookings: business errors ---


async def test_create_booking_slot_taken(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    doctor, service = await _create_doctor_with_service(db_session)
    slot = await _create_slot(db_session, doctor.doctor_id)

    first = await client.post(
        "/bookings", json=_payload(slot.slot_id, service.service_id)
    )
    second = await client.post(
        "/bookings",
        json=_payload(slot.slot_id, service.service_id, telephone="+4915123456789"),
    )

    assert first.status_code == 201
    assert second.status_code == 409
    assert _error(second) == {
        "code": "slot_taken",
        "message": "Slot is not available for booking",
    }


@pytest.mark.parametrize("slot_status", [SlotStatus.BOOKED, SlotStatus.UNAVAILABLE])
async def test_create_booking_slot_not_free_status(
    client: AsyncClient, db_session: AsyncSession, slot_status: SlotStatus
) -> None:
    doctor, service = await _create_doctor_with_service(db_session)
    slot = await _create_slot(db_session, doctor.doctor_id, status=slot_status)

    response = await client.post(
        "/bookings", json=_payload(slot.slot_id, service.service_id)
    )

    assert response.status_code == 409
    assert _error(response)["code"] == "slot_taken"


async def test_create_booking_slot_not_found(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    _, service = await _create_doctor_with_service(db_session)

    response = await client.post("/bookings", json=_payload(999999, service.service_id))

    assert response.status_code == 404
    assert _error(response) == {
        "code": "slot_not_found",
        "message": "Slot not found",
    }


async def test_create_booking_slot_in_past(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    doctor, service = await _create_doctor_with_service(db_session)
    slot = await _create_slot(
        db_session,
        doctor.doctor_id,
        start_time=datetime.now(UTC) - timedelta(hours=1),
    )

    response = await client.post(
        "/bookings", json=_payload(slot.slot_id, service.service_id)
    )

    assert response.status_code == 422
    assert _error(response) == {
        "code": "slot_in_past",
        "message": "Cannot book a slot in the past",
    }
    await db_session.refresh(slot)
    assert slot.status == SlotStatus.FREE


async def test_create_booking_service_not_found(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    doctor, _ = await _create_doctor_with_service(db_session)
    slot = await _create_slot(db_session, doctor.doctor_id)

    response = await client.post("/bookings", json=_payload(slot.slot_id, 999999))

    assert response.status_code == 404
    assert _error(response) == {
        "code": "service_not_found",
        "message": "Service not found",
    }


async def test_create_booking_service_not_provided_by_doctor(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    doctor, _ = await _create_doctor_with_service(db_session)
    other_service = Service(name="MRI", duration_minutes=60, price=8000)
    db_session.add(other_service)
    await db_session.commit()
    slot = await _create_slot(db_session, doctor.doctor_id)

    response = await client.post(
        "/bookings", json=_payload(slot.slot_id, other_service.service_id)
    )

    assert response.status_code == 422
    assert _error(response) == {
        "code": "service_not_provided",
        "message": "Doctor does not provide the selected service",
    }
    assert await _count_patients(db_session) == 0


async def test_create_booking_missing_service_id_is_validation_error(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    doctor, _ = await _create_doctor_with_service(db_session)
    slot = await _create_slot(db_session, doctor.doctor_id)

    response = await client.post(
        "/bookings",
        json={
            "slot_id": slot.slot_id,
            "patient_name": "Anna Ivanova",
            "telephone": PHONE,
        },
    )

    assert response.status_code == 422
    # Native FastAPI validation format is intentionally untouched.
    assert isinstance(response.json()["detail"], list)


# --- POST /bookings: patient contact conflicts ---


async def test_create_booking_email_conflict(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    doctor, service = await _create_doctor_with_service(db_session)
    slot = await _create_slot(db_session, doctor.doctor_id)
    db_session.add(
        Patient(name="Other Patient", telephone="+4915123456789", email="a@b.com")
    )
    await db_session.commit()

    response = await client.post(
        "/bookings",
        json=_payload(slot.slot_id, service.service_id, email="a@b.com"),
    )

    assert response.status_code == 409
    assert _error(response)["code"] == "patient_email_conflict"
    await db_session.refresh(slot)
    assert slot.status == SlotStatus.FREE
    assert await _count_patients(db_session) == 1


async def test_create_booking_telegram_conflict(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    doctor, service = await _create_doctor_with_service(db_session)
    slot = await _create_slot(db_session, doctor.doctor_id)
    db_session.add(
        Patient(name="Other Patient", telephone="+4915123456789", telegram_id="@tg")
    )
    await db_session.commit()

    response = await client.post(
        "/bookings",
        json=_payload(slot.slot_id, service.service_id, telegram_id="@tg"),
    )

    assert response.status_code == 409
    assert _error(response)["code"] == "patient_telegram_conflict"
    await db_session.refresh(slot)
    assert slot.status == SlotStatus.FREE
    assert await _count_patients(db_session) == 1


# --- POST /bookings: telephone validation ---


@pytest.mark.parametrize(
    "telephone",
    ["89991234567", "+0123456789", "+7999", "+1234567890123456", "abc", ""],
)
async def test_create_booking_invalid_telephone(
    client: AsyncClient, db_session: AsyncSession, telephone: str
) -> None:
    doctor, service = await _create_doctor_with_service(db_session)
    slot = await _create_slot(db_session, doctor.doctor_id)

    response = await client.post(
        "/bookings",
        json=_payload(slot.slot_id, service.service_id, telephone=telephone),
    )

    assert response.status_code == 422
    await db_session.refresh(slot)
    assert slot.status == SlotStatus.FREE


# --- POST /bookings: concurrency ---


async def test_concurrent_bookings_same_slot(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    doctor, service = await _create_doctor_with_service(db_session)
    slot = await _create_slot(db_session, doctor.doctor_id)

    responses = await asyncio.gather(
        client.post(
            "/bookings",
            json=_payload(slot.slot_id, service.service_id, telephone="+905551234567"),
        ),
        client.post(
            "/bookings",
            json=_payload(slot.slot_id, service.service_id, telephone="+4915123456789"),
        ),
    )

    codes = sorted(r.status_code for r in responses)
    assert codes == [201, 409]
    loser = next(r for r in responses if r.status_code == 409)
    assert _error(loser)["code"] == "slot_taken"
    await db_session.refresh(slot)
    assert slot.status == SlotStatus.BOOKED


async def test_concurrent_bookings_same_new_patient_different_slots(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Force the race deterministically: both requests must see "no such patient"
    # before either of them inserts one. The first two lookups wait on a barrier;
    # a third lookup can only come from the IntegrityError recovery branch.
    barrier = asyncio.Barrier(2)
    original_lookup = bookings_router._get_patient_by_telephone
    lookup_calls = 0

    async def lookup_with_barrier(session: AsyncSession, telephone: str):
        nonlocal lookup_calls
        lookup_calls += 1
        is_initial_lookup = lookup_calls <= 2
        patient = await original_lookup(session, telephone)
        if is_initial_lookup:
            await barrier.wait()
        return patient

    monkeypatch.setattr(
        bookings_router, "_get_patient_by_telephone", lookup_with_barrier
    )

    doctor, service = await _create_doctor_with_service(db_session)
    slot_1 = await _create_slot(db_session, doctor.doctor_id, room_number="101")
    slot_2 = await _create_slot(
        db_session,
        doctor.doctor_id,
        start_time=datetime.now(UTC) + timedelta(days=2),
        room_number="102",
    )

    responses = await asyncio.gather(
        client.post("/bookings", json=_payload(slot_1.slot_id, service.service_id)),
        client.post("/bookings", json=_payload(slot_2.slot_id, service.service_id)),
    )

    assert [r.status_code for r in responses] == [201, 201]
    assert responses[0].json()["patient_id"] == responses[1].json()["patient_id"]
    assert await _count_patients(db_session) == 1
    # 2 initial lookups + 1 re-lookup after IntegrityError proves the branch ran.
    assert lookup_calls == 3


async def test_concurrent_retry_same_slot_same_phone_is_idempotent(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    doctor, service = await _create_doctor_with_service(db_session)
    slot = await _create_slot(db_session, doctor.doctor_id)

    responses = await asyncio.gather(
        client.post("/bookings", json=_payload(slot.slot_id, service.service_id)),
        client.post("/bookings", json=_payload(slot.slot_id, service.service_id)),
    )

    assert sorted(r.status_code for r in responses) == [200, 201]
    assert responses[0].json() == responses[1].json()
    assert await _count_patients(db_session) == 1


# --- POST /bookings: idempotent retry ---


async def test_create_booking_idempotent_retry_returns_200(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    doctor, service = await _create_doctor_with_service(db_session)
    slot = await _create_slot(db_session, doctor.doctor_id)
    body = _payload(slot.slot_id, service.service_id)

    first = await client.post("/bookings", json=body)
    retry = await client.post(
        "/bookings", json={**body, "telephone": "+90 555 123 45 67"}
    )

    assert first.status_code == 201
    assert retry.status_code == 200
    assert retry.json() == first.json()
    assert await _count_patients(db_session) == 1


async def test_create_booking_retry_with_other_phone_is_slot_taken(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    doctor, service = await _create_doctor_with_service(db_session)
    slot = await _create_slot(db_session, doctor.doctor_id)

    await client.post("/bookings", json=_payload(slot.slot_id, service.service_id))
    other = await client.post(
        "/bookings",
        json=_payload(slot.slot_id, service.service_id, telephone="+4915123456789"),
    )

    assert other.status_code == 409
    assert _error(other)["code"] == "slot_taken"


async def test_create_booking_idempotent_retry_for_past_slot(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    doctor, service = await _create_doctor_with_service(db_session)
    patient = Patient(name="Anna Ivanova", telephone=PHONE)
    db_session.add(patient)
    await db_session.flush()
    slot = await _create_slot(
        db_session,
        doctor.doctor_id,
        start_time=datetime.now(UTC) - timedelta(hours=1),
        status=SlotStatus.BOOKED,
    )
    slot.patient_id = patient.patient_id
    slot.service_id = service.service_id
    await db_session.commit()

    response = await client.post(
        "/bookings", json=_payload(slot.slot_id, service.service_id)
    )

    assert response.status_code == 200
    assert response.json()["patient_id"] == patient.patient_id


async def test_create_booking_idempotent_retry_with_same_telegram_id_returns_200(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    doctor, service = await _create_doctor_with_service(db_session)
    slot = await _create_slot(db_session, doctor.doctor_id)
    body = _payload(slot.slot_id, service.service_id, telegram_id="123456")

    first = await client.post("/bookings", json=body)
    retry = await client.post("/bookings", json=body)

    assert first.status_code == 201
    assert retry.status_code == 200
    assert retry.json() == first.json()
    assert await _count_patients(db_session) == 1


@pytest.mark.parametrize("retry_telegram_id", ["999999", None])
async def test_create_booking_idempotent_retry_with_mismatched_telegram_id_is_rejected(
    client: AsyncClient,
    db_session: AsyncSession,
    retry_telegram_id: str | None,
) -> None:
    doctor, service = await _create_doctor_with_service(db_session)
    slot = await _create_slot(db_session, doctor.doctor_id)

    first = await client.post(
        "/bookings",
        json=_payload(slot.slot_id, service.service_id, telegram_id="123456"),
    )
    retry = await client.post(
        "/bookings",
        json=_payload(
            slot.slot_id,
            service.service_id,
            patient_name="Other Person",
            telegram_id=retry_telegram_id,
        ),
    )

    assert first.status_code == 201
    assert retry.status_code == 409
    assert _error(retry) == {
        "code": "slot_taken",
        "message": "Slot is not available for booking",
    }
    for secret in ("Anna Ivanova", PHONE, "Consultation", first.json()["cancel_token"]):
        assert secret not in retry.text


# --- POST /bookings: order of checks and service duration ---


async def test_service_errors_take_priority_over_slot_taken(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    doctor, _ = await _create_doctor_with_service(db_session)
    other_service = Service(name="MRI", duration_minutes=30, price=8000)
    db_session.add(other_service)
    await db_session.commit()
    slot = await _create_slot(
        db_session, doctor.doctor_id, status=SlotStatus.UNAVAILABLE
    )

    not_provided = await client.post(
        "/bookings", json=_payload(slot.slot_id, other_service.service_id)
    )
    not_found = await client.post("/bookings", json=_payload(slot.slot_id, 999999))

    assert not_provided.status_code == 422
    assert _error(not_provided)["code"] == "service_not_provided"
    assert not_found.status_code == 404
    assert _error(not_found)["code"] == "service_not_found"


async def test_create_booking_service_too_long_for_slot(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    doctor, service = await _create_doctor_with_service(db_session)  # 30 minutes
    slot = await _create_slot(db_session, doctor.doctor_id, duration_minutes=29)

    response = await client.post(
        "/bookings", json=_payload(slot.slot_id, service.service_id)
    )

    assert response.status_code == 422
    assert _error(response)["code"] == "service_too_long"
    await db_session.refresh(slot)
    assert slot.status == SlotStatus.FREE


async def test_create_booking_service_fits_slot_exactly(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    doctor, service = await _create_doctor_with_service(db_session)  # 30 minutes
    slot = await _create_slot(db_session, doctor.doctor_id, duration_minutes=30)

    response = await client.post(
        "/bookings", json=_payload(slot.slot_id, service.service_id)
    )

    assert response.status_code == 201


# --- POST /bookings: updating contacts of an existing patient ---


async def test_create_booking_updates_changed_email_and_telegram(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    doctor, service = await _create_doctor_with_service(db_session)
    slot_1 = await _create_slot(db_session, doctor.doctor_id, room_number="101")
    slot_2 = await _create_slot(
        db_session,
        doctor.doctor_id,
        start_time=datetime.now(UTC) + timedelta(days=2),
        room_number="102",
    )

    first = await client.post(
        "/bookings",
        json=_payload(slot_1.slot_id, service.service_id, email="old@b.com"),
    )
    second = await client.post(
        "/bookings",
        json=_payload(
            slot_2.slot_id,
            service.service_id,
            email="new@b.com",
            telegram_id="@new",
        ),
    )

    assert first.status_code == 201
    assert second.status_code == 201
    assert "email" not in second.json()["patient"]
    assert "telegram_id" not in second.json()["patient"]
    patient = (await db_session.execute(select(Patient))).scalar_one()
    await db_session.refresh(patient)
    assert patient.email == "new@b.com"
    assert patient.telegram_id == "@new"


async def test_create_booking_does_not_wipe_contacts_with_none(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    doctor, service = await _create_doctor_with_service(db_session)
    slot_1 = await _create_slot(db_session, doctor.doctor_id, room_number="101")
    slot_2 = await _create_slot(
        db_session,
        doctor.doctor_id,
        start_time=datetime.now(UTC) + timedelta(days=2),
        room_number="102",
    )

    await client.post(
        "/bookings",
        json=_payload(
            slot_1.slot_id,
            service.service_id,
            email="keep@b.com",
            telegram_id="@keep",
        ),
    )
    second = await client.post(
        "/bookings",
        json=_payload(slot_2.slot_id, service.service_id, email="", telegram_id=None),
    )

    assert second.status_code == 201
    patient = (await db_session.execute(select(Patient))).scalar_one()
    await db_session.refresh(patient)
    assert patient.email == "keep@b.com"
    assert patient.telegram_id == "@keep"


@pytest.mark.parametrize(
    ("field", "value", "code"),
    [
        ("email", "taken@b.com", "patient_email_conflict"),
        ("telegram_id", "@taken", "patient_telegram_conflict"),
    ],
)
async def test_create_booking_contact_update_conflicts_with_other_patient(
    client: AsyncClient,
    db_session: AsyncSession,
    field: str,
    value: str,
    code: str,
) -> None:
    doctor, service = await _create_doctor_with_service(db_session)
    slot = await _create_slot(db_session, doctor.doctor_id)
    db_session.add_all(
        [
            Patient(name="Anna Ivanova", telephone=PHONE),
            Patient(
                name="Other Patient",
                telephone="+4915123456789",
                email="taken@b.com",
                telegram_id="@taken",
            ),
        ]
    )
    await db_session.commit()

    response = await client.post(
        "/bookings",
        json=_payload(slot.slot_id, service.service_id, **{field: value}),
    )

    assert response.status_code == 409
    assert _error(response)["code"] == code
    await db_session.refresh(slot)
    assert slot.status == SlotStatus.FREE


async def test_create_booking_protects_existing_patient_from_other_telegram_id(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    doctor, service = await _create_doctor_with_service(db_session)
    slot_1 = await _create_slot(db_session, doctor.doctor_id, room_number="101")
    slot_2 = await _create_slot(
        db_session,
        doctor.doctor_id,
        start_time=datetime.now(UTC) + timedelta(days=2),
        room_number="102",
    )

    first = await client.post(
        "/bookings",
        json=_payload(
            slot_1.slot_id,
            service.service_id,
            patient_name="Anna Ivanova",
            email="anna@example.com",
            telegram_id="123456",
        ),
    )
    second = await client.post(
        "/bookings",
        json=_payload(
            slot_2.slot_id,
            service.service_id,
            patient_name="Other Person",
            email="other@example.com",
            telegram_id="999999",
        ),
    )

    assert first.status_code == 201
    assert second.status_code == 409
    assert _error(second) == {
        "code": "patient_telegram_conflict",
        "message": "Unable to complete booking",
    }
    for pii in ("Anna Ivanova", PHONE, "anna@example.com", "123456", "Consultation"):
        assert pii not in second.text

    await db_session.refresh(slot_2)
    assert slot_2.status == SlotStatus.FREE
    assert slot_2.patient_id is None

    patient = (await db_session.execute(select(Patient))).scalar_one()
    await db_session.refresh(patient)
    assert patient.name == "Anna Ivanova"
    assert patient.email == "anna@example.com"
    assert patient.telegram_id == "123456"


# --- POST /bookings: input normalization ---


@pytest.mark.parametrize(
    "telephone",
    [
        "+90.555.123.45.67",
        "+90\u00a0555\u00a0123\u00a045\u00a067",
        "+90 (555) 123-45-67",
    ],
)
async def test_create_booking_normalizes_telephone_separators(
    client: AsyncClient, db_session: AsyncSession, telephone: str
) -> None:
    doctor, service = await _create_doctor_with_service(db_session)
    slot = await _create_slot(db_session, doctor.doctor_id)

    response = await client.post(
        "/bookings",
        json=_payload(slot.slot_id, service.service_id, telephone=telephone),
    )

    assert response.status_code == 201
    assert response.json()["patient"]["telephone"] == PHONE


@pytest.mark.parametrize("name", ["A", " ", "x" * 101, "Anna 123"])
async def test_create_booking_invalid_patient_name(
    client: AsyncClient, db_session: AsyncSession, name: str
) -> None:
    doctor, service = await _create_doctor_with_service(db_session)
    slot = await _create_slot(db_session, doctor.doctor_id)

    response = await client.post(
        "/bookings",
        json=_payload(slot.slot_id, service.service_id, patient_name=name),
    )

    assert response.status_code == 422


async def test_create_booking_commit_integrity_error_returns_slot_taken(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    doctor, service = await _create_doctor_with_service(db_session)
    slot = await _create_slot(db_session, doctor.doctor_id)

    async def fail_commit(self: AsyncSession) -> None:
        raise IntegrityError("UPDATE slots ...", {}, Exception("unique violation"))

    monkeypatch.setattr(AsyncSession, "commit", fail_commit)

    response = await client.post(
        "/bookings", json=_payload(slot.slot_id, service.service_id)
    )

    assert response.status_code == 409
    assert _error(response) == {
        "code": "slot_taken",
        "message": "Slot is already taken",
    }
    await db_session.refresh(slot)
    assert slot.status == SlotStatus.FREE


@pytest.mark.parametrize(
    ("constraint_name", "expected_code"),
    [
        ("patients_email_key", "patient_email_conflict"),
        ("patients_telegram_id_key", "patient_telegram_conflict"),
    ],
)
async def test_create_booking_commit_integrity_error_by_constraint_name(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    constraint_name: str,
    expected_code: str,
) -> None:
    doctor, service = await _create_doctor_with_service(db_session)
    slot = await _create_slot(db_session, doctor.doctor_id)

    class FakePgError(Exception):
        def __init__(self, name: str) -> None:
            self.constraint_name = name

    async def fail_commit(self: AsyncSession) -> None:
        cause = FakePgError(constraint_name)
        orig = Exception("unique violation")
        orig.__cause__ = cause
        raise IntegrityError("UPDATE patients ...", {}, orig)

    monkeypatch.setattr(AsyncSession, "commit", fail_commit)

    response = await client.post(
        "/bookings", json=_payload(slot.slot_id, service.service_id)
    )

    assert response.status_code == 409
    assert _error(response)["code"] == expected_code
    await db_session.refresh(slot)
    assert slot.status == SlotStatus.FREE


async def test_create_booking_retry_same_phone_different_service_is_slot_taken(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    doctor, service_1 = await _create_doctor_with_service(db_session)
    service_2 = Service(name="Checkup", duration_minutes=30, price=1500)
    db_session.add(service_2)
    await db_session.flush()
    db_session.add(
        DoctorService(doctor_id=doctor.doctor_id, service_id=service_2.service_id)
    )
    await db_session.commit()
    slot = await _create_slot(db_session, doctor.doctor_id)

    first = await client.post(
        "/bookings", json=_payload(slot.slot_id, service_1.service_id)
    )
    second = await client.post(
        "/bookings", json=_payload(slot.slot_id, service_2.service_id)
    )

    assert first.status_code == 201
    assert second.status_code == 409
    assert _error(second)["code"] == "slot_taken"


async def test_create_booking_updates_patient_name_on_repeat_booking(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    doctor, service = await _create_doctor_with_service(db_session)
    slot_1 = await _create_slot(db_session, doctor.doctor_id, room_number="101")
    slot_2 = await _create_slot(
        db_session,
        doctor.doctor_id,
        start_time=datetime.now(UTC) + timedelta(days=2),
        room_number="102",
    )

    first = await client.post(
        "/bookings",
        json=_payload(slot_1.slot_id, service.service_id, patient_name="Anna Ivanova"),
    )
    second = await client.post(
        "/bookings",
        json=_payload(slot_2.slot_id, service.service_id, patient_name="Anna Petrova"),
    )

    assert first.status_code == 201
    assert second.status_code == 201
    assert second.json()["patient"]["name"] == "Anna Petrova"
    patient = (await db_session.execute(select(Patient))).scalar_one()
    await db_session.refresh(patient)
    assert patient.name == "Anna Petrova"


# --- PATCH /bookings/{slot_id}/cancel ---


async def test_cancel_booking_success_and_regenerates_token_on_rebooking(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    doctor, service = await _create_doctor_with_service(db_session)
    slot = await _create_slot(db_session, doctor.doctor_id)

    booked = await client.post(
        "/bookings", json=_payload(slot.slot_id, service.service_id)
    )
    assert booked.status_code == 201
    first_token = booked.json()["cancel_token"]
    assert first_token

    response = await client.patch(
        f"/bookings/{slot.slot_id}/cancel",
        json={"cancel_token": first_token},
    )

    assert response.status_code == 200
    body = response.json()
    assert body == {
        "slot_id": slot.slot_id,
        "doctor_id": doctor.doctor_id,
        "room_number": "101",
        "start_time": body["start_time"],
        "end_time": body["end_time"],
        "status": "free",
    }

    await db_session.refresh(slot)
    assert slot.status == SlotStatus.FREE
    assert slot.patient_id is None
    assert slot.service_id is None
    assert await _count_patients(db_session) == 1

    # Released slot can be booked again by another patient with a brand new token.
    rebooked = await client.post(
        "/bookings",
        json=_payload(slot.slot_id, service.service_id, telephone="+4915123456789"),
    )
    assert rebooked.status_code == 201
    second_token = rebooked.json()["cancel_token"]
    assert second_token
    assert second_token != first_token

    # The previous patient's token can no longer cancel the new booking.
    stale_cancel = await client.patch(
        f"/bookings/{slot.slot_id}/cancel",
        json={"cancel_token": first_token},
    )
    assert stale_cancel.status_code == 404
    assert _error(stale_cancel) == {
        "code": "slot_not_found",
        "message": "Slot not found",
    }


async def test_cancel_booking_wrong_token_returns_404(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    doctor, service = await _create_doctor_with_service(db_session)
    slot = await _create_slot(db_session, doctor.doctor_id)

    booked = await client.post(
        "/bookings", json=_payload(slot.slot_id, service.service_id)
    )
    assert booked.status_code == 201

    response = await client.patch(
        f"/bookings/{slot.slot_id}/cancel",
        json={"cancel_token": "wrong-token"},
    )

    assert response.status_code == 404
    assert _error(response) == {
        "code": "slot_not_found",
        "message": "Slot not found",
    }
    await db_session.refresh(slot)
    assert slot.status == SlotStatus.BOOKED


async def test_cancel_booking_slot_not_found(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    response = await client.patch(
        "/bookings/999999/cancel", json={"cancel_token": "any-token"}
    )

    assert response.status_code == 404
    assert _error(response) == {
        "code": "slot_not_found",
        "message": "Slot not found",
    }


async def test_cancel_booking_free_slot_without_token_returns_404(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    doctor, _ = await _create_doctor_with_service(db_session)
    slot = await _create_slot(db_session, doctor.doctor_id, status=SlotStatus.FREE)

    response = await client.patch(
        f"/bookings/{slot.slot_id}/cancel",
        json={"cancel_token": "some-token"},
    )

    assert response.status_code == 404
    assert _error(response) == {
        "code": "slot_not_found",
        "message": "Slot not found",
    }
    await db_session.refresh(slot)
    assert slot.status == SlotStatus.FREE


async def test_cancel_booking_unavailable_slot_returns_conflict(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    doctor, _ = await _create_doctor_with_service(db_session)
    slot = await _create_slot(
        db_session, doctor.doctor_id, status=SlotStatus.UNAVAILABLE
    )
    slot.cancel_token = "valid-token"
    await db_session.commit()

    response = await client.patch(
        f"/bookings/{slot.slot_id}/cancel",
        json={"cancel_token": "valid-token"},
    )

    assert response.status_code == 409
    assert _error(response) == {
        "code": "slot_not_booked",
        "message": "Slot is not booked",
    }
    await db_session.refresh(slot)
    assert slot.status == SlotStatus.UNAVAILABLE


async def test_cancel_booking_repeated_cancel_is_idempotent(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    doctor, service = await _create_doctor_with_service(db_session)
    slot = await _create_slot(db_session, doctor.doctor_id)

    booked = await client.post(
        "/bookings", json=_payload(slot.slot_id, service.service_id)
    )
    token = booked.json()["cancel_token"]

    first = await client.patch(
        f"/bookings/{slot.slot_id}/cancel", json={"cancel_token": token}
    )
    second = await client.patch(
        f"/bookings/{slot.slot_id}/cancel", json={"cancel_token": token}
    )

    assert first.status_code == 200
    assert second.status_code == 200
    assert second.json() == first.json()


async def test_cancel_booking_slot_in_past(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    doctor, service = await _create_doctor_with_service(db_session)
    patient = Patient(name="Anna Ivanova", telephone=PHONE)
    db_session.add(patient)
    await db_session.flush()
    slot = await _create_slot(
        db_session,
        doctor.doctor_id,
        start_time=datetime.now(UTC) - timedelta(hours=1),
        status=SlotStatus.BOOKED,
    )
    slot.patient_id = patient.patient_id
    slot.service_id = service.service_id
    slot.cancel_token = "past-slot-token"
    await db_session.commit()

    response = await client.patch(
        f"/bookings/{slot.slot_id}/cancel",
        json={"cancel_token": "past-slot-token"},
    )

    assert response.status_code == 422
    assert _error(response) == {
        "code": "slot_in_past",
        "message": "Cannot cancel a booking in the past",
    }
    await db_session.refresh(slot)
    assert slot.status == SlotStatus.BOOKED
    assert slot.patient_id == patient.patient_id
    assert slot.service_id == service.service_id


@pytest.mark.parametrize("raw_slot_id", ["abc", "0", "-1", "2147483648"])
async def test_cancel_booking_invalid_slot_id(
    client: AsyncClient, raw_slot_id: str
) -> None:
    response = await client.patch(
        f"/bookings/{raw_slot_id}/cancel", json={"cancel_token": "any-token"}
    )

    assert response.status_code == 422
    assert isinstance(response.json()["detail"], list)


@pytest.mark.parametrize("payload", [{}, {"cancel_token": ""}])
async def test_cancel_booking_invalid_token_payload(
    client: AsyncClient, payload: dict
) -> None:
    response = await client.patch("/bookings/1/cancel", json=payload)

    assert response.status_code == 422
    assert isinstance(response.json()["detail"], list)


async def test_concurrent_cancel_same_slot(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    doctor, service = await _create_doctor_with_service(db_session)
    slot = await _create_slot(db_session, doctor.doctor_id)
    booked = await client.post(
        "/bookings", json=_payload(slot.slot_id, service.service_id)
    )
    assert booked.status_code == 201
    token = booked.json()["cancel_token"]

    responses = await asyncio.gather(
        client.patch(f"/bookings/{slot.slot_id}/cancel", json={"cancel_token": token}),
        client.patch(f"/bookings/{slot.slot_id}/cancel", json={"cancel_token": token}),
    )

    assert [r.status_code for r in responses] == [200, 200]
    assert responses[0].json() == responses[1].json()
    await db_session.refresh(slot)
    assert slot.status == SlotStatus.FREE
    assert slot.patient_id is None
    assert slot.service_id is None


async def test_cancel_booking_commit_error_returns_500_and_rolls_back(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    doctor, service = await _create_doctor_with_service(db_session)
    slot = await _create_slot(db_session, doctor.doctor_id)
    booked = await client.post(
        "/bookings", json=_payload(slot.slot_id, service.service_id)
    )
    assert booked.status_code == 201
    token = booked.json()["cancel_token"]

    async def fail_commit(self: AsyncSession) -> None:
        raise SQLAlchemyError("database connection lost")

    monkeypatch.setattr(AsyncSession, "commit", fail_commit)

    response = await client.patch(
        f"/bookings/{slot.slot_id}/cancel", json={"cancel_token": token}
    )

    assert response.status_code == 500
    assert _error(response) == {
        "code": "internal_error",
        "message": "Failed to cancel booking",
    }
    await db_session.refresh(slot)
    assert slot.status == SlotStatus.BOOKED
    assert slot.patient_id is not None
    assert slot.service_id == service.service_id


# --- GET /bookings/by-telegram/{telegram_id} ---

SERVICE_TOKEN = "test-bot-service-token"
SERVICE_HEADERS = {"X-Service-Token": SERVICE_TOKEN}


def _token_prefix(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()[:16]


async def test_list_bookings_by_telegram_returns_only_active_upcoming(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "BOT_SERVICE_TOKEN", SERVICE_TOKEN)
    doctor, service = await _create_doctor_with_service(db_session)
    now = datetime.now(UTC)

    later_slot = await _create_slot(
        db_session,
        doctor.doctor_id,
        start_time=now + timedelta(days=2),
        room_number="101",
    )
    sooner_slot = await _create_slot(
        db_session,
        doctor.doctor_id,
        start_time=now + timedelta(days=1),
        room_number="102",
    )
    other_patient_slot = await _create_slot(
        db_session,
        doctor.doctor_id,
        start_time=now + timedelta(days=3),
        room_number="103",
    )
    cancelled_slot = await _create_slot(
        db_session,
        doctor.doctor_id,
        start_time=now + timedelta(days=4),
        room_number="104",
    )

    first = await client.post(
        "/bookings",
        json=_payload(later_slot.slot_id, service.service_id, telegram_id="123456"),
    )
    second = await client.post(
        "/bookings",
        json=_payload(sooner_slot.slot_id, service.service_id, telegram_id="123456"),
    )
    other = await client.post(
        "/bookings",
        json=_payload(
            other_patient_slot.slot_id,
            service.service_id,
            telephone="+4915123456789",
            telegram_id="999999",
        ),
    )
    to_cancel = await client.post(
        "/bookings",
        json=_payload(cancelled_slot.slot_id, service.service_id, telegram_id="123456"),
    )
    assert all(r.status_code == 201 for r in (first, second, other, to_cancel))

    cancel_res = await client.patch(
        f"/bookings/{cancelled_slot.slot_id}/cancel",
        json={
            "telegram_id": "123456",
            "cancel_token_prefix": _token_prefix(to_cancel.json()["cancel_token"]),
        },
        headers=SERVICE_HEADERS,
    )
    assert cancel_res.status_code == 200

    # Add a past booked slot for the same patient directly in DB.
    patient_id = first.json()["patient_id"]
    past_slot = await _create_slot(
        db_session,
        doctor.doctor_id,
        start_time=now - timedelta(hours=2),
        room_number="105",
        status=SlotStatus.BOOKED,
    )
    past_slot.patient_id = patient_id
    past_slot.service_id = service.service_id
    await db_session.commit()

    response = await client.get("/bookings/by-telegram/123456", headers=SERVICE_HEADERS)

    assert response.status_code == 200
    body = response.json()
    assert [item["slot_id"] for item in body] == [
        sooner_slot.slot_id,
        later_slot.slot_id,
    ]
    assert body[0]["doctor"]["name"] == "Ivan Ivanov"
    assert body[0]["service"]["name"] == "Consultation"
    assert body[0]["status"] == "booked"


async def test_list_bookings_by_telegram_empty(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "BOT_SERVICE_TOKEN", SERVICE_TOKEN)
    response = await client.get(
        "/bookings/by-telegram/nonexistent_tg", headers=SERVICE_HEADERS
    )

    assert response.status_code == 200
    assert response.json() == []


@pytest.mark.parametrize(
    "headers",
    [{}, {"X-Service-Token": "wrong-token"}, [(b"x-service-token", b"\xe9")]],
)
async def test_list_bookings_by_telegram_requires_valid_service_token(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    headers: dict[str, str] | list[tuple[bytes, bytes]],
) -> None:
    monkeypatch.setattr(settings, "BOT_SERVICE_TOKEN", SERVICE_TOKEN)
    response = await client.get("/bookings/by-telegram/123456", headers=headers)

    assert response.status_code == 401
    assert _error(response) == {
        "code": "unauthorized",
        "message": "Invalid or missing service token",
    }


# --- PATCH /bookings/{slot_id}/cancel by telegram_id ---


@pytest.mark.parametrize(
    "headers",
    [{}, {"X-Service-Token": "wrong-token"}, [(b"x-service-token", b"\xe9")]],
)
async def test_cancel_booking_by_telegram_requires_valid_service_token(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    headers: dict[str, str] | list[tuple[bytes, bytes]],
) -> None:
    monkeypatch.setattr(settings, "BOT_SERVICE_TOKEN", SERVICE_TOKEN)
    response = await client.patch(
        "/bookings/1/cancel",
        json={"telegram_id": "123456"},
        headers=headers,
    )

    assert response.status_code == 401
    assert _error(response) == {
        "code": "unauthorized",
        "message": "Invalid or missing service token",
    }


async def test_cancel_booking_by_telegram_success(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "BOT_SERVICE_TOKEN", SERVICE_TOKEN)
    doctor, service = await _create_doctor_with_service(db_session)
    slot = await _create_slot(db_session, doctor.doctor_id)
    booked = await client.post(
        "/bookings",
        json=_payload(slot.slot_id, service.service_id, telegram_id="123456"),
    )
    assert booked.status_code == 201

    response = await client.patch(
        f"/bookings/{slot.slot_id}/cancel",
        json={
            "telegram_id": "123456",
            "cancel_token_prefix": _token_prefix(booked.json()["cancel_token"]),
        },
        headers=SERVICE_HEADERS,
    )

    assert response.status_code == 200
    body = response.json()
    assert body["slot_id"] == slot.slot_id
    assert body["status"] == "free"

    await db_session.refresh(slot)
    assert slot.status == SlotStatus.FREE
    assert slot.patient_id is None
    assert slot.service_id is None
    assert slot.cancel_token is None


async def test_cancel_booking_by_telegram_rejects_missing_prefix_when_token_exists(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "BOT_SERVICE_TOKEN", SERVICE_TOKEN)
    doctor, service = await _create_doctor_with_service(db_session)
    slot = await _create_slot(db_session, doctor.doctor_id)
    booked = await client.post(
        "/bookings",
        json=_payload(slot.slot_id, service.service_id, telegram_id="123456"),
    )
    assert booked.status_code == 201

    response = await client.patch(
        f"/bookings/{slot.slot_id}/cancel",
        json={"telegram_id": "123456"},
        headers=SERVICE_HEADERS,
    )

    assert response.status_code == 409
    assert _error(response) == {
        "code": "slot_not_booked",
        "message": "This booking is no longer active",
    }
    await db_session.refresh(slot)
    assert slot.status == SlotStatus.BOOKED


async def test_cancel_booking_by_telegram_with_matching_and_mismatched_token_prefix(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "BOT_SERVICE_TOKEN", SERVICE_TOKEN)
    doctor, service = await _create_doctor_with_service(db_session)
    slot = await _create_slot(db_session, doctor.doctor_id)
    booked = await client.post(
        "/bookings",
        json=_payload(slot.slot_id, service.service_id, telegram_id="123456"),
    )
    assert booked.status_code == 201
    cancel_token = booked.json()["cancel_token"]
    valid_prefix = hashlib.sha256(cancel_token.encode()).hexdigest()[:16]

    mismatch = await client.patch(
        f"/bookings/{slot.slot_id}/cancel",
        json={"telegram_id": "123456", "cancel_token_prefix": "0" * 16},
        headers=SERVICE_HEADERS,
    )
    assert mismatch.status_code == 409
    assert _error(mismatch)["code"] == "slot_not_booked"

    match = await client.patch(
        f"/bookings/{slot.slot_id}/cancel",
        json={"telegram_id": "123456", "cancel_token_prefix": valid_prefix},
        headers=SERVICE_HEADERS,
    )
    assert match.status_code == 200
    assert match.json()["status"] == "free"


async def test_cancel_booking_by_telegram_forbidden_for_other_user(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "BOT_SERVICE_TOKEN", SERVICE_TOKEN)
    doctor, service = await _create_doctor_with_service(db_session)
    slot = await _create_slot(db_session, doctor.doctor_id)
    booked = await client.post(
        "/bookings",
        json=_payload(slot.slot_id, service.service_id, telegram_id="123456"),
    )
    assert booked.status_code == 201

    response = await client.patch(
        f"/bookings/{slot.slot_id}/cancel",
        json={"telegram_id": "999999"},
        headers=SERVICE_HEADERS,
    )

    assert response.status_code == 403
    assert _error(response) == {
        "code": "booking_forbidden",
        "message": "You can only cancel your own bookings",
    }
    await db_session.refresh(slot)
    assert slot.status == SlotStatus.BOOKED
    assert slot.patient_id is not None


async def test_cancel_booking_by_telegram_repeated_returns_409(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "BOT_SERVICE_TOKEN", SERVICE_TOKEN)
    doctor, service = await _create_doctor_with_service(db_session)
    slot = await _create_slot(db_session, doctor.doctor_id)
    booked = await client.post(
        "/bookings",
        json=_payload(slot.slot_id, service.service_id, telegram_id="123456"),
    )
    assert booked.status_code == 201

    prefix = _token_prefix(booked.json()["cancel_token"])
    first = await client.patch(
        f"/bookings/{slot.slot_id}/cancel",
        json={"telegram_id": "123456", "cancel_token_prefix": prefix},
        headers=SERVICE_HEADERS,
    )
    second = await client.patch(
        f"/bookings/{slot.slot_id}/cancel",
        json={"telegram_id": "123456", "cancel_token_prefix": prefix},
        headers=SERVICE_HEADERS,
    )

    assert first.status_code == 200
    assert second.status_code == 409
    assert _error(second) == {
        "code": "slot_not_booked",
        "message": "Slot is not booked",
    }


async def test_cancel_booking_by_telegram_not_found(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "BOT_SERVICE_TOKEN", SERVICE_TOKEN)
    response = await client.patch(
        "/bookings/999999/cancel",
        json={"telegram_id": "123456"},
        headers=SERVICE_HEADERS,
    )

    assert response.status_code == 404
    assert _error(response) == {
        "code": "slot_not_found",
        "message": "Slot not found",
    }


async def test_cancel_booking_by_telegram_slot_in_past(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "BOT_SERVICE_TOKEN", SERVICE_TOKEN)
    doctor, service = await _create_doctor_with_service(db_session)
    patient = Patient(name="Anna Ivanova", telephone=PHONE, telegram_id="123456")
    db_session.add(patient)
    await db_session.flush()
    slot = await _create_slot(
        db_session,
        doctor.doctor_id,
        start_time=datetime.now(UTC) - timedelta(hours=1),
        status=SlotStatus.BOOKED,
    )
    slot.patient_id = patient.patient_id
    slot.service_id = service.service_id
    slot.cancel_token = "past-tg-slot-token"
    await db_session.commit()

    response = await client.patch(
        f"/bookings/{slot.slot_id}/cancel",
        json={
            "telegram_id": "123456",
            "cancel_token_prefix": _token_prefix("past-tg-slot-token"),
        },
        headers=SERVICE_HEADERS,
    )

    assert response.status_code == 422
    assert _error(response) == {
        "code": "slot_in_past",
        "message": "Cannot cancel a booking in the past",
    }
    await db_session.refresh(slot)
    assert slot.status == SlotStatus.BOOKED


@pytest.mark.parametrize(
    "payload",
    [
        {"telegram_id": "   "},
        {"cancel_token": "tok", "telegram_id": "123456"},
        {"cancel_token": "tok", "cancel_token_prefix": "0123456789abcdef"},
        {"telegram_id": "123456", "cancel_token_prefix": "   0123456   "},
        {"telegram_id": "123456", "cancel_token_prefix": "é" * 16},
        {"telegram_id": "123456", "cancel_token_prefix": "zzzzzzzz"},
    ],
)
async def test_cancel_booking_invalid_mixed_or_blank_payload(
    client: AsyncClient, payload: dict
) -> None:
    response = await client.patch("/bookings/1/cancel", json=payload)

    assert response.status_code == 422
    assert isinstance(response.json()["detail"], list)


async def test_cancel_booking_non_ascii_cancel_token_returns_404(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    doctor, service = await _create_doctor_with_service(db_session)
    slot = await _create_slot(db_session, doctor.doctor_id)
    booked = await client.post(
        "/bookings", json=_payload(slot.slot_id, service.service_id)
    )
    assert booked.status_code == 201

    response = await client.patch(
        f"/bookings/{slot.slot_id}/cancel", json={"cancel_token": "tóken"}
    )

    assert response.status_code == 404
    assert _error(response) == {
        "code": "slot_not_found",
        "message": "Slot not found",
    }


async def test_list_bookings_by_telegram_backfills_missing_cancel_token(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "BOT_SERVICE_TOKEN", SERVICE_TOKEN)
    doctor, service = await _create_doctor_with_service(db_session)
    patient = Patient(name="Anna Ivanova", telephone=PHONE, telegram_id="123456")
    db_session.add(patient)
    await db_session.flush()
    slot = await _create_slot(
        db_session,
        doctor.doctor_id,
        status=SlotStatus.BOOKED,
    )
    slot.patient_id = patient.patient_id
    slot.service_id = service.service_id
    slot.cancel_token = None
    await db_session.commit()

    # Without a prefix, cancellation is rejected even for a legacy tokenless slot.
    rejected = await client.patch(
        f"/bookings/{slot.slot_id}/cancel",
        json={"telegram_id": "123456"},
        headers=SERVICE_HEADERS,
    )
    assert rejected.status_code == 409

    # Listing via /by-telegram backfills a cancel_token so the bot can cancel it safely.
    listed = await client.get("/bookings/by-telegram/123456", headers=SERVICE_HEADERS)
    assert listed.status_code == 200
    token = listed.json()[0]["cancel_token"]
    assert isinstance(token, str) and len(token) >= 32

    cancelled = await client.patch(
        f"/bookings/{slot.slot_id}/cancel",
        json={"telegram_id": "123456", "cancel_token_prefix": _token_prefix(token)},
        headers=SERVICE_HEADERS,
    )
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "free"
