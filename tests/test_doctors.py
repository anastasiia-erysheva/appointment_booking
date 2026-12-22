from datetime import UTC, datetime, time, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from appointment_booking.config import settings
from appointment_booking.models import Doctor, DoctorService, Service, Slot, SlotStatus


async def _create_doctor(
    db_session: AsyncSession,
    name: str = "Иван Иванов",
    specialty: str = "Терапевт",
) -> Doctor:
    doctor = Doctor(name=name, specialty=specialty)
    db_session.add(doctor)
    await db_session.commit()
    await db_session.refresh(doctor)
    return doctor


async def _create_slot(
    db_session: AsyncSession,
    doctor_id: int,
    start_time: datetime,
    duration_minutes: int = 30,
    room_number: str = "101",
    status: SlotStatus = SlotStatus.FREE,
    duration: timedelta | None = None,
) -> Slot:
    slot_duration = (
        duration if duration is not None else timedelta(minutes=duration_minutes)
    )
    slot = Slot(
        doctor_id=doctor_id,
        room_number=room_number,
        start_time=start_time,
        end_time=start_time + slot_duration,
        status=status,
    )
    db_session.add(slot)
    await db_session.commit()
    await db_session.refresh(slot)
    return slot


async def _create_service(
    db_session: AsyncSession,
    name: str = "Первичный приём",
    duration_minutes: int = 30,
    price: int = 2000,
) -> Service:
    service = Service(
        name=name,
        duration_minutes=duration_minutes,
        price=price,
    )
    db_session.add(service)
    await db_session.commit()
    await db_session.refresh(service)
    return service


async def _link_doctor_service(
    db_session: AsyncSession,
    doctor_id: int,
    service_id: int,
) -> DoctorService:
    link = DoctorService(doctor_id=doctor_id, service_id=service_id)
    db_session.add(link)
    await db_session.commit()
    await db_session.refresh(link)
    return link


# --- POST /doctors ---


async def test_create_doctor_success_and_strip_whitespace(client: AsyncClient) -> None:
    response = await client.post(
        "/doctors",
        json={
            "name": "   Анна Петрова-Сидорова   ",
            "specialty": "  Кардиолог  ",
        },
    )

    assert response.status_code == 201
    data = response.json()
    assert data["doctor_id"] == 1
    assert data["name"] == "Анна Петрова-Сидорова"
    assert data["specialty"] == "Кардиолог"


@pytest.mark.parametrize(
    "payload",
    [
        {"name": "А", "specialty": "Терапевт"},
        {"name": "   А   ", "specialty": "Терапевт"},
        {"name": "   ", "specialty": "Терапевт"},
        {"name": "Иван123", "specialty": "Терапевт"},
        {"name": "Иван@Петров", "specialty": "Терапевт"},
        {"name": "Иван Иванов", "specialty": "Х"},
        {"name": "Иван Иванов", "specialty": "Хирург!"},
        {"name": "Иван Иванов"},
        {"specialty": "Терапевт"},
        {},
        {"name": "А" * 101, "specialty": "Терапевт"},
        {"name": "Иван Иванов", "specialty": "Б" * 101},
    ],
)
async def test_create_doctor_validation_error(
    client: AsyncClient,
    payload: dict[str, str],
) -> None:
    response = await client.post("/doctors", json=payload)

    assert response.status_code == 422


async def test_create_doctor_max_length_boundary(client: AsyncClient) -> None:
    max_name = "А" * 100
    max_specialty = "Б" * 100

    response = await client.post(
        "/doctors",
        json={"name": max_name, "specialty": max_specialty},
    )

    assert response.status_code == 201
    data = response.json()
    assert data["name"] == max_name
    assert data["specialty"] == max_specialty


# --- GET /doctors ---


async def test_get_doctors_empty(client: AsyncClient) -> None:
    response = await client.get("/doctors")

    assert response.status_code == 200
    assert response.json() == []


async def test_get_doctors_ordered_by_doctor_id(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    first = await _create_doctor(db_session, name="Яковлев Яков", specialty="Хирург")
    second = await _create_doctor(
        db_session, name="Абрамов Антон", specialty="Терапевт"
    )
    third = await _create_doctor(
        db_session, name="Морозов Максим", specialty="Невролог"
    )

    response = await client.get("/doctors")

    assert response.status_code == 200
    data = response.json()
    assert [item["doctor_id"] for item in data] == [
        first.doctor_id,
        second.doctor_id,
        third.doctor_id,
    ]
    assert [item["name"] for item in data] == [
        "Яковлев Яков",
        "Абрамов Антон",
        "Морозов Максим",
    ]


async def test_get_doctors_pagination(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    created = [
        await _create_doctor(db_session, name=f"Врач {letter}", specialty="Терапевт")
        for letter in ("А", "Б", "В", "Г", "Д")
    ]

    response = await client.get("/doctors", params={"limit": 2, "offset": 1})

    assert response.status_code == 200
    data = response.json()
    assert len(data) == 2
    assert [item["doctor_id"] for item in data] == [
        created[1].doctor_id,
        created[2].doctor_id,
    ]

    tail_response = await client.get("/doctors", params={"limit": 2, "offset": 4})
    assert tail_response.status_code == 200
    tail_data = tail_response.json()
    assert [item["doctor_id"] for item in tail_data] == [created[4].doctor_id]


@pytest.mark.parametrize(
    "params",
    [
        {"limit": 0},
        {"limit": 101},
        {"offset": -1},
    ],
)
async def test_get_doctors_invalid_pagination(
    client: AsyncClient,
    params: dict[str, int],
) -> None:
    response = await client.get("/doctors", params=params)

    assert response.status_code == 422


# --- GET /doctors/{doctor_id}/slots ---


async def test_get_doctor_slots_not_found(client: AsyncClient) -> None:
    response = await client.get("/doctors/999/slots")

    assert response.status_code == 404
    assert response.json()["detail"] == {
        "code": "not_found",
        "message": "Doctor not found",
    }


async def test_get_doctor_slots_invalid_date_range(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    doctor = await _create_doctor(db_session)

    response = await client.get(
        f"/doctors/{doctor.doctor_id}/slots",
        params={"date_from": "2027-05-10", "date_to": "2027-05-05"},
    )

    assert response.status_code == 422
    assert response.json()["detail"] == {
        "code": "bad_request",
        "message": "date_from cannot be greater than date_to",
    }


async def test_get_doctor_slots_returns_only_target_doctor_slots(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    doctor_1 = await _create_doctor(
        db_session, name="Иван Иванов", specialty="Терапевт"
    )
    doctor_2 = await _create_doctor(db_session, name="Пётр Петров", specialty="Хирург")
    base_time = datetime.now(UTC).replace(microsecond=0) + timedelta(days=1)

    slot_late = await _create_slot(
        db_session, doctor_1.doctor_id, base_time + timedelta(hours=2)
    )
    slot_early = await _create_slot(
        db_session, doctor_1.doctor_id, base_time + timedelta(hours=1)
    )
    await _create_slot(
        db_session,
        doctor_2.doctor_id,
        base_time + timedelta(hours=1),
        room_number="102",
    )

    response = await client.get(f"/doctors/{doctor_1.doctor_id}/slots")

    assert response.status_code == 200
    data = response.json()
    assert [item["slot_id"] for item in data] == [slot_early.slot_id, slot_late.slot_id]
    assert all(item["doctor_id"] == doctor_1.doctor_id for item in data)


async def test_get_doctor_slots_only_free_filter(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    doctor = await _create_doctor(db_session)
    now = datetime.now(UTC).replace(microsecond=0)

    past_free = await _create_slot(
        db_session,
        doctor.doctor_id,
        now - timedelta(hours=2),
        status=SlotStatus.FREE,
    )
    future_free = await _create_slot(
        db_session,
        doctor.doctor_id,
        now + timedelta(hours=2),
        status=SlotStatus.FREE,
    )
    future_booked = await _create_slot(
        db_session,
        doctor.doctor_id,
        now + timedelta(hours=3),
        status=SlotStatus.BOOKED,
    )
    future_unavailable = await _create_slot(
        db_session,
        doctor.doctor_id,
        now + timedelta(hours=4),
        status=SlotStatus.UNAVAILABLE,
    )

    only_free_response = await client.get(
        f"/doctors/{doctor.doctor_id}/slots",
        params={"only_free": True},
    )
    assert only_free_response.status_code == 200
    only_free_data = only_free_response.json()
    assert [item["slot_id"] for item in only_free_data] == [future_free.slot_id]
    assert only_free_data[0]["status"] == SlotStatus.FREE.value

    all_slots_response = await client.get(
        f"/doctors/{doctor.doctor_id}/slots",
        params={"only_free": False},
    )
    assert all_slots_response.status_code == 200
    all_slots_data = all_slots_response.json()
    assert [item["slot_id"] for item in all_slots_data] == [
        past_free.slot_id,
        future_free.slot_id,
        future_booked.slot_id,
        future_unavailable.slot_id,
    ]


async def test_get_doctor_slots_date_filters_and_boundaries(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    doctor = await _create_doctor(db_session)
    day_before = datetime.now(settings.clinic_tz).date() + timedelta(days=10)
    target_day = day_before + timedelta(days=1)
    day_after = target_day + timedelta(days=1)

    slot_before = await _create_slot(
        db_session,
        doctor.doctor_id,
        datetime.combine(day_before, time(23, 59, 59), tzinfo=settings.clinic_tz),
        duration=timedelta(seconds=1),
    )
    slot_day_start = await _create_slot(
        db_session,
        doctor.doctor_id,
        datetime.combine(target_day, time(0, 0, 0), tzinfo=settings.clinic_tz),
    )
    slot_day_mid = await _create_slot(
        db_session,
        doctor.doctor_id,
        datetime.combine(target_day, time(12, 0, 0), tzinfo=settings.clinic_tz),
    )
    slot_day_end = await _create_slot(
        db_session,
        doctor.doctor_id,
        datetime.combine(target_day, time(23, 59, 59), tzinfo=settings.clinic_tz),
        duration=timedelta(seconds=1),
    )
    slot_after = await _create_slot(
        db_session,
        doctor.doctor_id,
        datetime.combine(day_after, time(0, 0, 0), tzinfo=settings.clinic_tz),
    )

    both_bounds = await client.get(
        f"/doctors/{doctor.doctor_id}/slots",
        params={
            "date_from": target_day.isoformat(),
            "date_to": target_day.isoformat(),
        },
    )
    assert both_bounds.status_code == 200
    assert [item["slot_id"] for item in both_bounds.json()] == [
        slot_day_start.slot_id,
        slot_day_mid.slot_id,
        slot_day_end.slot_id,
    ]

    from_only = await client.get(
        f"/doctors/{doctor.doctor_id}/slots",
        params={"date_from": target_day.isoformat()},
    )
    assert from_only.status_code == 200
    assert [item["slot_id"] for item in from_only.json()] == [
        slot_day_start.slot_id,
        slot_day_mid.slot_id,
        slot_day_end.slot_id,
        slot_after.slot_id,
    ]

    to_only = await client.get(
        f"/doctors/{doctor.doctor_id}/slots",
        params={"date_to": target_day.isoformat()},
    )
    assert to_only.status_code == 200
    assert [item["slot_id"] for item in to_only.json()] == [
        slot_before.slot_id,
        slot_day_start.slot_id,
        slot_day_mid.slot_id,
        slot_day_end.slot_id,
    ]


async def test_get_doctor_slots_pagination(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    doctor = await _create_doctor(db_session)
    base_time = datetime.now(UTC).replace(microsecond=0) + timedelta(days=2)

    slots = [
        await _create_slot(
            db_session,
            doctor.doctor_id,
            base_time + timedelta(hours=hour),
        )
        for hour in range(5)
    ]

    response = await client.get(
        f"/doctors/{doctor.doctor_id}/slots",
        params={"limit": 2, "offset": 1},
    )

    assert response.status_code == 200
    data = response.json()
    assert len(data) == 2
    assert [item["slot_id"] for item in data] == [slots[1].slot_id, slots[2].slot_id]


async def test_get_doctor_slots_empty_for_existing_doctor(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    doctor = await _create_doctor(db_session)

    response = await client.get(f"/doctors/{doctor.doctor_id}/slots")

    assert response.status_code == 200
    assert response.json() == []


async def test_get_doctor_slots_response_structure(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    doctor = await _create_doctor(db_session)
    start_time = datetime.now(UTC).replace(microsecond=0) + timedelta(days=1)
    slot = await _create_slot(
        db_session,
        doctor.doctor_id,
        start_time=start_time,
        duration_minutes=45,
        room_number="205А",
        status=SlotStatus.FREE,
    )

    response = await client.get(f"/doctors/{doctor.doctor_id}/slots")

    assert response.status_code == 200
    data = response.json()
    assert len(data) == 1
    assert set(data[0].keys()) == {
        "slot_id",
        "doctor_id",
        "room_number",
        "start_time",
        "end_time",
        "status",
    }
    assert data[0]["slot_id"] == slot.slot_id
    assert data[0]["doctor_id"] == doctor.doctor_id
    assert data[0]["room_number"] == "205А"
    assert datetime.fromisoformat(data[0]["start_time"]) == start_time
    assert datetime.fromisoformat(data[0]["end_time"]) == start_time + timedelta(
        minutes=45
    )
    assert data[0]["status"] == SlotStatus.FREE.value


async def test_get_doctor_slots_only_free_false_with_date_range(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    doctor = await _create_doctor(db_session)
    now = datetime.now(settings.clinic_tz).replace(microsecond=0)
    past_day = (now - timedelta(days=5)).date()
    mid_day = (now - timedelta(days=2)).date()
    future_day = (now + timedelta(days=3)).date()

    await _create_slot(
        db_session,
        doctor.doctor_id,
        datetime.combine(past_day, time(10, 0), tzinfo=settings.clinic_tz),
        status=SlotStatus.FREE,
    )
    in_range_past_booked = await _create_slot(
        db_session,
        doctor.doctor_id,
        datetime.combine(mid_day, time(10, 0), tzinfo=settings.clinic_tz),
        status=SlotStatus.BOOKED,
    )
    in_range_future_free = await _create_slot(
        db_session,
        doctor.doctor_id,
        datetime.combine(future_day, time(10, 0), tzinfo=settings.clinic_tz),
        status=SlotStatus.FREE,
    )
    await _create_slot(
        db_session,
        doctor.doctor_id,
        datetime.combine(
            future_day + timedelta(days=2), time(10, 0), tzinfo=settings.clinic_tz
        ),
        status=SlotStatus.FREE,
    )

    response = await client.get(
        f"/doctors/{doctor.doctor_id}/slots",
        params={
            "only_free": False,
            "date_from": mid_day.isoformat(),
            "date_to": future_day.isoformat(),
        },
    )

    assert response.status_code == 200
    assert [item["slot_id"] for item in response.json()] == [
        in_range_past_booked.slot_id,
        in_range_future_free.slot_id,
    ]


@pytest.mark.parametrize(
    ("doctor_id", "params"),
    [
        ("abc", {}),
        ("0", {}),
        ("-1", {}),
        ("2147483648", {}),
        ("1", {"limit": 0}),
        ("1", {"limit": 101}),
        ("1", {"offset": -1}),
        ("1", {"date_from": "not-a-date"}),
        ("1", {"date_to": "2027/05/10"}),
    ],
)
async def test_get_doctor_slots_invalid_query_or_path_params(
    client: AsyncClient,
    doctor_id: str,
    params: dict[str, str | int],
) -> None:
    response = await client.get(f"/doctors/{doctor_id}/slots", params=params)

    assert response.status_code == 422


# --- GET /doctors/{doctor_id}/services ---


async def test_get_doctor_services_returns_only_target_doctor_services(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    doctor_1 = await _create_doctor(
        db_session, name="Иван Иванов", specialty="Терапевт"
    )
    doctor_2 = await _create_doctor(db_session, name="Пётр Петров", specialty="Хирург")

    service_1 = await _create_service(
        db_session, name="Первичный приём", duration_minutes=30, price=2000
    )
    service_2 = await _create_service(
        db_session, name="Повторный приём", duration_minutes=20, price=1500
    )
    service_other = await _create_service(
        db_session, name="Перевязка", duration_minutes=15, price=1000
    )
    await _create_service(
        db_session, name="Непривязанная услуга", duration_minutes=45, price=3000
    )

    # Привязываем в обратном порядке, чтобы проверить сортировку по service_id
    await _link_doctor_service(db_session, doctor_1.doctor_id, service_2.service_id)
    await _link_doctor_service(db_session, doctor_1.doctor_id, service_1.service_id)
    await _link_doctor_service(db_session, doctor_2.doctor_id, service_other.service_id)

    response = await client.get(f"/doctors/{doctor_1.doctor_id}/services")

    assert response.status_code == 200
    data = response.json()
    assert data == [
        {
            "service_id": service_1.service_id,
            "name": "Первичный приём",
            "duration_minutes": 30,
            "price": 2000,
        },
        {
            "service_id": service_2.service_id,
            "name": "Повторный приём",
            "duration_minutes": 20,
            "price": 1500,
        },
    ]


async def test_get_doctor_services_empty_for_existing_doctor(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    doctor = await _create_doctor(db_session)
    await _create_service(db_session, name="УЗИ", duration_minutes=30, price=2500)

    response = await client.get(f"/doctors/{doctor.doctor_id}/services")

    assert response.status_code == 200
    assert response.json() == []


async def test_get_doctor_services_not_found(client: AsyncClient) -> None:
    response = await client.get("/doctors/999/services")

    assert response.status_code == 404
    assert response.json()["detail"] == {
        "code": "not_found",
        "message": "Doctor not found",
    }


@pytest.mark.parametrize(
    "doctor_id",
    [
        "abc",
        "0",
        "-1",
        "2147483648",
    ],
)
async def test_get_doctor_services_invalid_doctor_id(
    client: AsyncClient,
    doctor_id: str,
) -> None:
    response = await client.get(f"/doctors/{doctor_id}/services")

    assert response.status_code == 422
