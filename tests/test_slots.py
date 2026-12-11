from collections.abc import AsyncGenerator
from datetime import datetime, timezone

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqladmin import ModelView
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from appointment_booking.admin import (
    DoctorAdmin,
    DoctorServiceAdmin,
    PatientAdmin,
    ServiceAdmin,
    SlotAdmin,
    setup_admin,
)
from appointment_booking.config import settings
from appointment_booking.models import Doctor, Slot, SlotStatus
from tests.db import test_engine


def _utc(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, 10, hour, minute, tzinfo=timezone.utc)


def _clinic_to_utc(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, 10, hour, minute, tzinfo=settings.clinic_tz).astimezone(
        timezone.utc
    )


def _pg_error_info(exc: IntegrityError) -> tuple[str | None, str | None]:
    orig = exc.orig
    pg_exc = getattr(orig, "__cause__", orig)
    sqlstate = getattr(pg_exc, "sqlstate", None) or getattr(orig, "sqlstate", None)
    constraint_name = getattr(pg_exc, "constraint_name", None) or getattr(
        orig, "constraint_name", None
    )
    return sqlstate, constraint_name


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
    end_time: datetime,
    room_number: str = "101",
    status: SlotStatus = SlotStatus.FREE,
) -> Slot:
    slot = Slot(
        doctor_id=doctor_id,
        room_number=room_number,
        start_time=start_time,
        end_time=end_time,
        status=status,
    )
    db_session.add(slot)
    await db_session.commit()
    await db_session.refresh(slot)
    return slot


@pytest.fixture
async def admin_client(clean_tables: None) -> AsyncGenerator[AsyncClient, None]:
    views = (PatientAdmin, DoctorAdmin, ServiceAdmin, DoctorServiceAdmin, SlotAdmin)
    prev_session_makers = {view: getattr(view, "session_maker", None) for view in views}

    admin_app = FastAPI()
    setup_admin(admin_app, test_engine)

    try:
        transport = ASGITransport(app=admin_app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            login_resp = await ac.post(
                "/admin/login",
                data={
                    "username": settings.ADMIN_USERNAME,
                    "password": settings.ADMIN_PASSWORD,
                },
            )
            assert login_resp.status_code == 302
            yield ac
    finally:
        for view, session_maker in prev_session_makers.items():
            if session_maker is not None:
                view.session_maker = session_maker


# --- DB constraints: doctor overlap ---


@pytest.mark.parametrize(
    ("first_range", "second_range"),
    [
        # частичное пересечение
        ((_utc(10, 0), _utc(10, 30)), (_utc(10, 15), _utc(10, 45))),
        # полное поглощение
        ((_utc(10, 0), _utc(11, 0)), (_utc(10, 15), _utc(10, 45))),
        # точное совпадение
        ((_utc(10, 0), _utc(10, 30)), (_utc(10, 0), _utc(10, 30))),
    ],
)
async def test_db_rejects_overlapping_slot_insert_for_same_doctor(
    db_session: AsyncSession,
    first_range: tuple[datetime, datetime],
    second_range: tuple[datetime, datetime],
) -> None:
    doctor = await _create_doctor(db_session)
    await _create_slot(db_session, doctor.doctor_id, *first_range, room_number="101")

    db_session.add(
        Slot(
            doctor_id=doctor.doctor_id,
            room_number="102",
            start_time=second_range[0],
            end_time=second_range[1],
            status=SlotStatus.FREE,
        )
    )
    with pytest.raises(IntegrityError) as exc_info:
        await db_session.commit()

    await db_session.rollback()
    sqlstate, constraint_name = _pg_error_info(exc_info.value)
    assert sqlstate == "23P01"
    assert constraint_name == "excl_slot_doctor_overlap"


async def test_db_rejects_overlapping_slot_update_for_same_doctor(
    db_session: AsyncSession,
) -> None:
    doctor = await _create_doctor(db_session)
    await _create_slot(
        db_session, doctor.doctor_id, _utc(10, 0), _utc(10, 30), room_number="101"
    )
    second_slot = await _create_slot(
        db_session, doctor.doctor_id, _utc(11, 0), _utc(11, 30), room_number="102"
    )

    second_slot.start_time = _utc(10, 15)
    second_slot.end_time = _utc(10, 45)
    with pytest.raises(IntegrityError) as exc_info:
        await db_session.commit()

    await db_session.rollback()
    sqlstate, constraint_name = _pg_error_info(exc_info.value)
    assert sqlstate == "23P01"
    assert constraint_name == "excl_slot_doctor_overlap"


async def test_db_allows_adjacent_slots_back_to_back(
    db_session: AsyncSession,
) -> None:
    doctor = await _create_doctor(db_session)
    slot1 = await _create_slot(
        db_session, doctor.doctor_id, _utc(10, 0), _utc(10, 30), room_number="101"
    )
    slot2 = await _create_slot(
        db_session, doctor.doctor_id, _utc(10, 30), _utc(11, 0), room_number="101"
    )

    assert slot1.slot_id is not None
    assert slot2.slot_id is not None


# --- DB constraints: room overlap ---


async def test_db_allows_overlapping_slots_for_different_doctors_in_different_rooms(
    db_session: AsyncSession,
) -> None:
    doctor1 = await _create_doctor(db_session, name="Иван Иванов")
    doctor2 = await _create_doctor(db_session, name="Анна Петрова")

    slot1 = await _create_slot(
        db_session, doctor1.doctor_id, _utc(10, 0), _utc(10, 30), room_number="101"
    )
    slot2 = await _create_slot(
        db_session, doctor2.doctor_id, _utc(10, 15), _utc(10, 45), room_number="102"
    )

    assert slot1.slot_id is not None
    assert slot2.slot_id is not None


async def test_db_rejects_overlapping_slot_insert_in_same_room(
    db_session: AsyncSession,
) -> None:
    doctor1 = await _create_doctor(db_session, name="Иван Иванов")
    doctor2 = await _create_doctor(db_session, name="Анна Петрова")
    await _create_slot(
        db_session, doctor1.doctor_id, _utc(10, 0), _utc(10, 30), room_number="101"
    )

    db_session.add(
        Slot(
            doctor_id=doctor2.doctor_id,
            room_number="101",
            start_time=_utc(10, 15),
            end_time=_utc(10, 45),
            status=SlotStatus.FREE,
        )
    )
    with pytest.raises(IntegrityError) as exc_info:
        await db_session.commit()

    await db_session.rollback()
    sqlstate, constraint_name = _pg_error_info(exc_info.value)
    assert sqlstate == "23P01"
    assert constraint_name == "excl_slot_room_overlap"


async def test_db_rejects_overlapping_slot_update_in_same_room(
    db_session: AsyncSession,
) -> None:
    doctor1 = await _create_doctor(db_session, name="Иван Иванов")
    doctor2 = await _create_doctor(db_session, name="Анна Петрова")
    await _create_slot(
        db_session, doctor1.doctor_id, _utc(10, 0), _utc(10, 30), room_number="101"
    )
    slot2 = await _create_slot(
        db_session, doctor2.doctor_id, _utc(10, 15), _utc(10, 45), room_number="102"
    )

    slot2.room_number = "101"
    with pytest.raises(IntegrityError) as exc_info:
        await db_session.commit()

    await db_session.rollback()
    sqlstate, constraint_name = _pg_error_info(exc_info.value)
    assert sqlstate == "23P01"
    assert constraint_name == "excl_slot_room_overlap"


# --- SlotAdmin: create & edit validation ---


async def test_admin_create_overlapping_doctor_slot_returns_400(
    db_session: AsyncSession,
    admin_client: AsyncClient,
) -> None:
    doctor = await _create_doctor(db_session)
    await _create_slot(
        db_session,
        doctor.doctor_id,
        _clinic_to_utc(10, 0),
        _clinic_to_utc(10, 30),
        room_number="101",
    )

    response = await admin_client.post(
        "/admin/slot/create",
        data={
            "doctor": str(doctor.doctor_id),
            "room_number": "102",
            "start_time": "2026-12-10 10:15:00",
            "end_time": "2026-12-10 10:45:00",
            "status": SlotStatus.FREE.name,
        },
    )

    assert response.status_code == 400
    assert "Doctor already has a slot during this time." in response.text


async def test_admin_create_overlapping_room_slot_returns_400(
    db_session: AsyncSession,
    admin_client: AsyncClient,
) -> None:
    doctor1 = await _create_doctor(db_session, name="Иван Иванов")
    doctor2 = await _create_doctor(db_session, name="Анна Петрова")
    await _create_slot(
        db_session,
        doctor1.doctor_id,
        _clinic_to_utc(10, 0),
        _clinic_to_utc(10, 30),
        room_number="101",
    )

    response = await admin_client.post(
        "/admin/slot/create",
        data={
            "doctor": str(doctor2.doctor_id),
            "room_number": "101",
            "start_time": "2026-12-10 10:15:00",
            "end_time": "2026-12-10 10:45:00",
            "status": SlotStatus.FREE.name,
        },
    )

    assert response.status_code == 400
    assert "Room is already occupied during this time." in response.text


async def test_admin_edit_overlapping_doctor_slot_returns_400(
    db_session: AsyncSession,
    admin_client: AsyncClient,
) -> None:
    doctor = await _create_doctor(db_session)
    await _create_slot(
        db_session,
        doctor.doctor_id,
        _clinic_to_utc(10, 0),
        _clinic_to_utc(10, 30),
        room_number="101",
    )
    second_slot = await _create_slot(
        db_session,
        doctor.doctor_id,
        _clinic_to_utc(11, 0),
        _clinic_to_utc(11, 30),
        room_number="102",
    )

    response = await admin_client.post(
        f"/admin/slot/edit/{second_slot.slot_id}",
        data={
            "doctor": str(doctor.doctor_id),
            "room_number": "102",
            "start_time": "2026-12-10 10:15:00",
            "end_time": "2026-12-10 10:45:00",
            "status": SlotStatus.FREE.name,
        },
    )

    assert response.status_code == 400
    assert "Doctor already has a slot during this time." in response.text


async def test_admin_edit_overlapping_room_slot_returns_400(
    db_session: AsyncSession,
    admin_client: AsyncClient,
) -> None:
    doctor1 = await _create_doctor(db_session, name="Иван Иванов")
    doctor2 = await _create_doctor(db_session, name="Анна Петрова")
    await _create_slot(
        db_session,
        doctor1.doctor_id,
        _clinic_to_utc(10, 0),
        _clinic_to_utc(10, 30),
        room_number="101",
    )
    slot2 = await _create_slot(
        db_session,
        doctor2.doctor_id,
        _clinic_to_utc(10, 15),
        _clinic_to_utc(10, 45),
        room_number="102",
    )

    response = await admin_client.post(
        f"/admin/slot/edit/{slot2.slot_id}",
        data={
            "doctor": str(doctor2.doctor_id),
            "room_number": "101",
            "start_time": "2026-12-10 10:15:00",
            "end_time": "2026-12-10 10:45:00",
            "status": SlotStatus.FREE.name,
        },
    )

    assert response.status_code == 400
    assert "Room is already occupied during this time." in response.text


async def test_admin_create_adjacent_slot_succeeds(
    db_session: AsyncSession,
    admin_client: AsyncClient,
) -> None:
    doctor = await _create_doctor(db_session)
    await _create_slot(
        db_session,
        doctor.doctor_id,
        _clinic_to_utc(10, 0),
        _clinic_to_utc(10, 30),
        room_number="101",
    )

    response = await admin_client.post(
        "/admin/slot/create",
        data={
            "doctor": str(doctor.doctor_id),
            "room_number": "101",
            "start_time": "2026-12-10 10:30:00",
            "end_time": "2026-12-10 11:00:00",
            "status": SlotStatus.FREE.name,
        },
    )

    assert response.status_code == 302


# --- DB check constraints & room normalization ---


@pytest.mark.parametrize(
    ("start_time", "end_time"),
    [
        # пустой интервал [10:00, 10:00)
        (_utc(10, 0), _utc(10, 0)),
        # end_time раньше start_time
        (_utc(10, 30), _utc(10, 0)),
    ],
)
async def test_db_rejects_empty_or_reversed_time_interval(
    db_session: AsyncSession,
    start_time: datetime,
    end_time: datetime,
) -> None:
    doctor = await _create_doctor(db_session)
    db_session.add(
        Slot(
            doctor_id=doctor.doctor_id,
            room_number="101",
            start_time=start_time,
            end_time=end_time,
            status=SlotStatus.FREE,
        )
    )
    with pytest.raises(IntegrityError) as exc_info:
        await db_session.commit()

    await db_session.rollback()
    sqlstate, constraint_name = _pg_error_info(exc_info.value)
    assert sqlstate == "23514"
    assert constraint_name == "ck_slot_time_order"


async def test_db_rejects_blank_room_number(
    db_session: AsyncSession,
) -> None:
    doctor = await _create_doctor(db_session)
    with pytest.raises(IntegrityError) as exc_info:
        await db_session.execute(
            text(
                "INSERT INTO slots (doctor_id, room_number, start_time, end_time, status) "
                "VALUES (:doctor_id, :room_number, :start_time, :end_time, 'FREE')"
            ),
            {
                "doctor_id": doctor.doctor_id,
                "room_number": "   ",
                "start_time": _utc(10, 0),
                "end_time": _utc(10, 30),
            },
        )
        await db_session.commit()

    await db_session.rollback()
    sqlstate, constraint_name = _pg_error_info(exc_info.value)
    assert sqlstate == "23514"
    assert constraint_name == "ck_slot_room_number_not_empty"


async def test_room_number_normalized_in_orm_and_db_constraint(
    db_session: AsyncSession,
) -> None:
    doctor1 = await _create_doctor(db_session, name="Иван Иванов")
    doctor2 = await _create_doctor(db_session, name="Анна Петрова")

    slot1 = await _create_slot(
        db_session, doctor1.doctor_id, _utc(10, 0), _utc(10, 30), room_number="  101a  "
    )
    assert slot1.room_number == "101A"

    # Прямой SQL с пробелами и нижним регистром всё равно блокируется excl_slot_room_overlap
    with pytest.raises(IntegrityError) as exc_info:
        await db_session.execute(
            text(
                "INSERT INTO slots (doctor_id, room_number, start_time, end_time, status) "
                "VALUES (:doctor_id, :room_number, :start_time, :end_time, 'FREE')"
            ),
            {
                "doctor_id": doctor2.doctor_id,
                "room_number": " 101a ",
                "start_time": _utc(10, 15),
                "end_time": _utc(10, 45),
            },
        )
        await db_session.commit()

    await db_session.rollback()
    sqlstate, constraint_name = _pg_error_info(exc_info.value)
    assert sqlstate == "23P01"
    assert constraint_name == "excl_slot_room_overlap"


# --- SlotAdmin: room normalization & fallback IntegrityError ---


async def test_admin_create_blank_room_number_returns_400(
    db_session: AsyncSession,
    admin_client: AsyncClient,
) -> None:
    doctor = await _create_doctor(db_session)

    response = await admin_client.post(
        "/admin/slot/create",
        data={
            "doctor": str(doctor.doctor_id),
            "room_number": "   ",
            "start_time": "2026-12-10 10:00:00",
            "end_time": "2026-12-10 10:30:00",
            "status": SlotStatus.FREE.name,
        },
    )

    assert response.status_code == 400
    assert "Room number cannot be empty." in response.text


async def test_admin_create_overlapping_room_with_spaces_and_case_returns_400(
    db_session: AsyncSession,
    admin_client: AsyncClient,
) -> None:
    doctor1 = await _create_doctor(db_session, name="Иван Иванов")
    doctor2 = await _create_doctor(db_session, name="Анна Петрова")
    await _create_slot(
        db_session,
        doctor1.doctor_id,
        _clinic_to_utc(10, 0),
        _clinic_to_utc(10, 30),
        room_number="101А",
    )

    response = await admin_client.post(
        "/admin/slot/create",
        data={
            "doctor": str(doctor2.doctor_id),
            "room_number": "  101а  ",
            "start_time": "2026-12-10 10:15:00",
            "end_time": "2026-12-10 10:45:00",
            "status": SlotStatus.FREE.name,
        },
    )

    assert response.status_code == 400
    assert "Room is already occupied during this time." in response.text


async def test_admin_other_integrity_error_returns_friendly_400(
    db_session: AsyncSession,
    admin_client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    doctor = await _create_doctor(db_session)

    async def _raise_integrity_error(*args: object, **kwargs: object) -> None:
        raise IntegrityError("INSERT INTO slots ...", {}, Exception("fk violation"))

    monkeypatch.setattr(ModelView, "insert_model", _raise_integrity_error)

    response = await admin_client.post(
        "/admin/slot/create",
        data={
            "doctor": str(doctor.doctor_id),
            "room_number": "101",
            "start_time": "2026-12-10 10:00:00",
            "end_time": "2026-12-10 10:30:00",
            "status": SlotStatus.FREE.name,
        },
    )

    assert response.status_code == 400
    assert "Failed to save slot" in response.text
