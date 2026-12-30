import asyncio
from datetime import UTC, datetime, timedelta
from typing import cast

import pytest
from aiogram.exceptions import (
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramServerError,
    TelegramUnauthorizedError,
)
from aiogram.methods import SendMessage
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request
from taskiq import TaskiqScheduler

from appointment_booking.admin import SlotAdmin
from appointment_booking.models import (
    Doctor,
    DoctorService,
    Patient,
    Service,
    Slot,
    SlotStatus,
)
from appointment_booking.tasks import (
    ReminderType,
    broker,
    create_broker,
    create_scheduler,
    dispatch_booking_reminders_task,
    send_booking_reminder_task,
)
from appointment_booking.tasks import reminders as reminders_module
from tests.db import test_session_maker as reminder_session_maker


async def _create_doctor_and_service(
    db_session: AsyncSession,
) -> tuple[Doctor, Service]:
    doctor = Doctor(name="Elena Smirnova", specialty="Cardiologist")
    service = Service(name="Checkup", duration_minutes=30, price=2000)
    db_session.add_all([doctor, service])
    await db_session.flush()
    db_session.add(
        DoctorService(doctor_id=doctor.doctor_id, service_id=service.service_id)
    )
    await db_session.commit()
    return doctor, service


async def _create_booked_slot(
    db_session: AsyncSession,
    *,
    doctor: Doctor,
    service: Service,
    start_time: datetime,
    booked_at: datetime | None,
    telegram_id: str | None = "123456789",
    telephone: str = "+905551112233",
    room_number: str = "204",
    cancel_token: str = "token-abc",
    status: SlotStatus = SlotStatus.BOOKED,
) -> Slot:
    patient = Patient(
        name="Anna Petrova",
        telephone=telephone,
        telegram_id=telegram_id,
    )
    db_session.add(patient)
    await db_session.flush()

    slot = Slot(
        doctor_id=doctor.doctor_id,
        service_id=service.service_id,
        patient_id=patient.patient_id if status == SlotStatus.BOOKED else None,
        room_number=room_number,
        start_time=start_time,
        end_time=start_time + timedelta(minutes=30),
        status=status,
        cancel_token=cancel_token,
        booked_at=booked_at,
    )
    db_session.add(slot)
    await db_session.commit()
    await db_session.refresh(slot)
    return slot


def test_reminder_tasks_and_scheduler_are_registered() -> None:
    registered_tasks = broker.get_all_tasks()

    assert send_booking_reminder_task.task_name in registered_tasks
    assert dispatch_booking_reminders_task.task_name in registered_tasks
    assert dispatch_booking_reminders_task.labels.get("schedule") == [
        {"cron": "* * * * *"}
    ]

    in_memory_broker = create_broker(use_in_memory=True)
    test_scheduler = create_scheduler(in_memory_broker)
    assert isinstance(test_scheduler, TaskiqScheduler)


async def test_dispatch_and_send_24h_and_2h_reminders_via_in_memory_broker(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    doctor, service = await _create_doctor_and_service(db_session)
    now = datetime(2026, 12, 30, 12, 0, tzinfo=UTC)

    slot_24h = await _create_booked_slot(
        db_session,
        doctor=doctor,
        service=service,
        start_time=now + timedelta(hours=23),
        booked_at=now - timedelta(hours=5),
        telegram_id="1001",
        telephone="+905551110001",
        room_number="101",
        cancel_token="tok-24h",
    )
    slot_2h = await _create_booked_slot(
        db_session,
        doctor=doctor,
        service=service,
        start_time=now + timedelta(hours=1, minutes=30),
        booked_at=now - timedelta(hours=5),
        telegram_id="1002",
        telephone="+905551110002",
        room_number="102",
        cancel_token="tok-2h",
    )
    # Слот слишком далеко (> 24 ч) — не должен попасть ни в одно окно.
    await _create_booked_slot(
        db_session,
        doctor=doctor,
        service=service,
        start_time=now + timedelta(hours=30),
        booked_at=now - timedelta(hours=1),
        telegram_id="1003",
        telephone="+905551110003",
        room_number="103",
        cancel_token="tok-future",
    )

    sent_messages: list[tuple[str, str]] = []

    async def fake_sender(chat_id: str, text: str) -> None:
        sent_messages.append((chat_id, text))

    monkeypatch.setattr(reminders_module, "async_session_maker", reminder_session_maker)
    monkeypatch.setattr(reminders_module, "send_telegram_message", fake_sender)

    in_memory_broker = create_broker(use_in_memory=True)

    async def _run_send(
        slot_id: int,
        reminder_type: str,
        expected_cancel_token: str | None = None,
    ) -> dict[str, object]:
        return await reminders_module.send_booking_reminder(
            slot_id=slot_id,
            reminder_type=reminder_type,
            expected_cancel_token=expected_cancel_token,
            session_factory=reminder_session_maker,
            sender=fake_sender,
            now=now,
        )

    send_task = in_memory_broker.register_task(
        _run_send,
        task_name=send_booking_reminder_task.task_name,
    )

    enqueued_handles = []

    async def enqueue_via_in_memory(
        slot_id: int,
        reminder_type: str,
        expected_cancel_token: str | None,
    ) -> None:
        handle = await send_task.kiq(
            slot_id=slot_id,
            reminder_type=reminder_type,
            expected_cancel_token=expected_cancel_token,
        )
        enqueued_handles.append(handle)

    await in_memory_broker.startup()
    try:
        counts = await reminders_module.dispatch_booking_reminders(
            session_factory=reminder_session_maker,
            enqueue=enqueue_via_in_memory,
            now=now,
        )
        results = [await handle.wait_result() for handle in enqueued_handles]
    finally:
        await in_memory_broker.shutdown()

    assert counts == {"24h": 1, "2h": 1}
    assert all(not res.is_err for res in results)
    assert [res.return_value["status"] for res in results] == ["sent", "sent"]
    assert len(sent_messages) == 2

    by_chat = dict(sent_messages)
    assert "Напоминаем о вашем приёме:" in by_chat["1001"]
    assert "Elena Smirnova" in by_chat["1001"]
    assert "101" in by_chat["1001"]
    assert "Напоминаем о вашем приёме:" in by_chat["1002"]
    assert "102" in by_chat["1002"]

    await db_session.refresh(slot_24h)
    await db_session.refresh(slot_2h)
    assert slot_24h.reminder_24h_sent_at == now
    assert slot_24h.reminder_2h_sent_at is None
    assert slot_2h.reminder_2h_sent_at == now
    assert slot_2h.reminder_24h_sent_at is None


async def test_cancelled_booking_does_not_receive_reminder(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    doctor, service = await _create_doctor_and_service(db_session)
    start_time = datetime.now(UTC) + timedelta(hours=30)
    slot = Slot(
        doctor_id=doctor.doctor_id,
        room_number="301",
        start_time=start_time,
        end_time=start_time + timedelta(minutes=30),
        status=SlotStatus.FREE,
    )
    db_session.add(slot)
    await db_session.commit()
    await db_session.refresh(slot)

    create_resp = await client.post(
        "/bookings",
        json={
            "slot_id": slot.slot_id,
            "service_id": service.service_id,
            "patient_name": "Anna Petrova",
            "telephone": "+905551110010",
            "telegram_id": "2001",
        },
    )
    assert create_resp.status_code == 201
    cancel_token = create_resp.json()["cancel_token"]

    cancel_resp = await client.patch(
        f"/bookings/{slot.slot_id}/cancel",
        json={"cancel_token": cancel_token},
    )
    assert cancel_resp.status_code == 200

    await db_session.refresh(slot)
    assert slot.booked_at is None
    assert slot.reminder_24h_sent_at is None
    assert slot.reminder_2h_sent_at is None

    sent: list[tuple[str, str]] = []

    async def fake_sender(chat_id: str, text: str) -> None:
        sent.append((chat_id, text))

    check_time = start_time - timedelta(hours=23)
    result = await reminders_module.send_booking_reminder(
        slot_id=slot.slot_id,
        reminder_type=ReminderType.BEFORE_24H,
        expected_cancel_token=cancel_token,
        session_factory=reminder_session_maker,
        sender=fake_sender,
        now=check_time,
    )

    assert result["status"] == "skipped"
    assert sent == []


async def test_rebooked_slot_with_new_cancel_token_skips_stale_reminder(
    db_session: AsyncSession,
) -> None:
    doctor, service = await _create_doctor_and_service(db_session)
    now = datetime(2026, 12, 30, 12, 0, tzinfo=UTC)
    slot = await _create_booked_slot(
        db_session,
        doctor=doctor,
        service=service,
        start_time=now + timedelta(hours=23),
        booked_at=now - timedelta(hours=5),
        telegram_id="2002",
        telephone="+905551110011",
        cancel_token="new-token",
    )

    sent: list[tuple[str, str]] = []

    async def fake_sender(chat_id: str, text: str) -> None:
        sent.append((chat_id, text))

    result = await reminders_module.send_booking_reminder(
        slot_id=slot.slot_id,
        reminder_type=ReminderType.BEFORE_24H,
        expected_cancel_token="old-token",
        session_factory=reminder_session_maker,
        sender=fake_sender,
        now=now,
    )

    assert result["status"] == "skipped"
    assert sent == []


async def test_booking_without_telegram_id_does_not_receive_reminder(
    db_session: AsyncSession,
) -> None:
    doctor, service = await _create_doctor_and_service(db_session)
    now = datetime(2026, 12, 30, 12, 0, tzinfo=UTC)
    slot = await _create_booked_slot(
        db_session,
        doctor=doctor,
        service=service,
        start_time=now + timedelta(hours=23),
        booked_at=now - timedelta(hours=5),
        telegram_id=None,
        telephone="+905551110020",
        cancel_token="tok-no-tg",
    )

    enqueued: list[tuple[int, str, str | None]] = []

    async def fake_enqueue(slot_id: int, reminder_type: str, token: str | None) -> None:
        enqueued.append((slot_id, reminder_type, token))

    counts = await reminders_module.dispatch_booking_reminders(
        session_factory=reminder_session_maker,
        enqueue=fake_enqueue,
        now=now,
    )
    assert counts == {"24h": 0, "2h": 0}
    assert enqueued == []

    sent: list[tuple[str, str]] = []

    async def fake_sender(chat_id: str, text: str) -> None:
        sent.append((chat_id, text))

    result = await reminders_module.send_booking_reminder(
        slot_id=slot.slot_id,
        reminder_type=ReminderType.BEFORE_24H,
        expected_cancel_token="tok-no-tg",
        session_factory=reminder_session_maker,
        sender=fake_sender,
        now=now,
    )
    assert result["status"] == "skipped"
    assert sent == []


async def test_passed_window_booking_does_not_send_missed_reminders(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    doctor, service = await _create_doctor_and_service(db_session)
    now = datetime.now(UTC)

    # Запись за 1 ч до приёма: оба окна (24 ч и 2 ч) уже прошли.
    slot_1h = Slot(
        doctor_id=doctor.doctor_id,
        room_number="401",
        start_time=now + timedelta(hours=1),
        end_time=now + timedelta(hours=1, minutes=30),
        status=SlotStatus.FREE,
    )
    # Запись за 10 ч до приёма: окно 24 ч прошло, но окно 2 ч ещё впереди.
    slot_10h = Slot(
        doctor_id=doctor.doctor_id,
        room_number="402",
        start_time=now + timedelta(hours=10),
        end_time=now + timedelta(hours=10, minutes=30),
        status=SlotStatus.FREE,
    )
    db_session.add_all([slot_1h, slot_10h])
    await db_session.commit()
    await db_session.refresh(slot_1h)
    await db_session.refresh(slot_10h)

    resp_1h = await client.post(
        "/bookings",
        json={
            "slot_id": slot_1h.slot_id,
            "service_id": service.service_id,
            "patient_name": "Late Patient",
            "telephone": "+905551110030",
            "telegram_id": "3001",
        },
    )
    assert resp_1h.status_code == 201

    resp_10h = await client.post(
        "/bookings",
        json={
            "slot_id": slot_10h.slot_id,
            "service_id": service.service_id,
            "patient_name": "Mid Patient",
            "telephone": "+905551110031",
            "telegram_id": "3002",
        },
    )
    assert resp_10h.status_code == 201

    enqueued: list[tuple[int, str, str | None]] = []

    async def fake_enqueue(slot_id: int, reminder_type: str, token: str | None) -> None:
        enqueued.append((slot_id, reminder_type, token))

    # Сразу после записи не должно быть ни 24h, ни 2h.
    counts_now = await reminders_module.dispatch_booking_reminders(
        session_factory=reminder_session_maker,
        enqueue=fake_enqueue,
        now=now + timedelta(minutes=1),
    )
    assert counts_now == {"24h": 0, "2h": 0}

    # За 1.5 ч до slot_10h должно запланироваться только "2h" для slot_10h.
    counts_before_2h = await reminders_module.dispatch_booking_reminders(
        session_factory=reminder_session_maker,
        enqueue=fake_enqueue,
        now=slot_10h.start_time - timedelta(hours=1, minutes=30),
    )
    assert counts_before_2h == {"24h": 0, "2h": 1}
    assert [(sid, rtype) for sid, rtype, _ in enqueued] == [(slot_10h.slot_id, "2h")]


async def test_duplicate_and_concurrent_reminder_sends_only_once(
    db_session: AsyncSession,
) -> None:
    doctor, service = await _create_doctor_and_service(db_session)
    now = datetime(2026, 12, 30, 12, 0, tzinfo=UTC)
    slot = await _create_booked_slot(
        db_session,
        doctor=doctor,
        service=service,
        start_time=now + timedelta(hours=23),
        booked_at=now - timedelta(hours=5),
        telegram_id="4001",
        telephone="+905551110040",
        cancel_token="tok-dedup",
    )

    sent: list[tuple[str, str]] = []

    async def fake_sender(chat_id: str, text: str) -> None:
        sent.append((chat_id, text))

    res_a, res_b = await asyncio.gather(
        reminders_module.send_booking_reminder(
            slot_id=slot.slot_id,
            reminder_type=ReminderType.BEFORE_24H,
            expected_cancel_token="tok-dedup",
            session_factory=reminder_session_maker,
            sender=fake_sender,
            now=now,
        ),
        reminders_module.send_booking_reminder(
            slot_id=slot.slot_id,
            reminder_type=ReminderType.BEFORE_24H,
            expected_cancel_token="tok-dedup",
            session_factory=reminder_session_maker,
            sender=fake_sender,
            now=now,
        ),
    )

    assert sorted([res_a["status"], res_b["status"]]) == ["sent", "skipped"]
    assert len(sent) == 1

    # Повторный тик диспетчера тоже не должен выбирать этот слот.
    enqueued: list[tuple[int, str, str | None]] = []

    async def fake_enqueue(slot_id: int, reminder_type: str, token: str | None) -> None:
        enqueued.append((slot_id, reminder_type, token))

    counts = await reminders_module.dispatch_booking_reminders(
        session_factory=reminder_session_maker,
        enqueue=fake_enqueue,
        now=now + timedelta(minutes=1),
    )
    assert counts == {"24h": 0, "2h": 0}


async def test_telegram_forbidden_error_is_not_retried(
    db_session: AsyncSession,
) -> None:
    doctor, service = await _create_doctor_and_service(db_session)
    now = datetime(2026, 12, 30, 12, 0, tzinfo=UTC)
    slot = await _create_booked_slot(
        db_session,
        doctor=doctor,
        service=service,
        start_time=now + timedelta(hours=23),
        booked_at=now - timedelta(hours=5),
        telegram_id="5001",
        telephone="+905551110050",
        cancel_token="tok-blocked",
    )

    async def blocked_sender(chat_id: str, text: str) -> None:
        raise TelegramForbiddenError(
            method=SendMessage(chat_id=chat_id, text=text),
            message="Forbidden: bot was blocked by the user",
        )

    result = await reminders_module.send_booking_reminder(
        slot_id=slot.slot_id,
        reminder_type=ReminderType.BEFORE_24H,
        expected_cancel_token="tok-blocked",
        session_factory=reminder_session_maker,
        sender=blocked_sender,
        now=now,
    )
    assert result["status"] == "permanent_error"

    await db_session.refresh(slot)
    assert slot.reminder_24h_sent_at == now


async def test_telegram_server_error_releases_claim_for_retry(
    db_session: AsyncSession,
) -> None:
    doctor, service = await _create_doctor_and_service(db_session)
    now = datetime(2026, 12, 30, 12, 0, tzinfo=UTC)
    slot = await _create_booked_slot(
        db_session,
        doctor=doctor,
        service=service,
        start_time=now + timedelta(hours=23),
        booked_at=now - timedelta(hours=5),
        telegram_id="5002",
        telephone="+905551110051",
        cancel_token="tok-server-err",
    )

    async def server_error_sender(chat_id: str, text: str) -> None:
        raise TelegramServerError(
            method=SendMessage(chat_id=chat_id, text=text),
            message="Bad Gateway",
        )

    result = await reminders_module.send_booking_reminder(
        slot_id=slot.slot_id,
        reminder_type=ReminderType.BEFORE_24H,
        expected_cancel_token="tok-server-err",
        session_factory=reminder_session_maker,
        sender=server_error_sender,
        now=now,
    )
    assert result["status"] == "transient_error"

    await db_session.refresh(slot)
    assert slot.reminder_24h_sent_at is None


async def test_telegram_unauthorized_error_releases_claim_for_retry(
    db_session: AsyncSession,
) -> None:
    doctor, service = await _create_doctor_and_service(db_session)
    now = datetime(2026, 12, 30, 12, 0, tzinfo=UTC)
    slot = await _create_booked_slot(
        db_session,
        doctor=doctor,
        service=service,
        start_time=now + timedelta(hours=23),
        booked_at=now - timedelta(hours=5),
        telegram_id="5005",
        telephone="+905551110055",
        cancel_token="tok-unauth",
    )

    async def unauthorized_sender(chat_id: str, text: str) -> None:
        raise TelegramUnauthorizedError(
            method=SendMessage(chat_id=chat_id, text=text),
            message="Unauthorized",
        )

    result = await reminders_module.send_booking_reminder(
        slot_id=slot.slot_id,
        reminder_type=ReminderType.BEFORE_24H,
        expected_cancel_token="tok-unauth",
        session_factory=reminder_session_maker,
        sender=unauthorized_sender,
        now=now,
    )
    assert result["status"] == "transient_error"

    await db_session.refresh(slot)
    assert slot.reminder_24h_sent_at is None


async def test_telegram_network_error_retains_claim_at_most_once(
    db_session: AsyncSession,
) -> None:
    doctor, service = await _create_doctor_and_service(db_session)
    now = datetime(2026, 12, 30, 12, 0, tzinfo=UTC)
    slot = await _create_booked_slot(
        db_session,
        doctor=doctor,
        service=service,
        start_time=now + timedelta(hours=23),
        booked_at=now - timedelta(hours=5),
        telegram_id="5003",
        telephone="+905551110052",
        cancel_token="tok-neterr",
    )

    async def flaky_sender(chat_id: str, text: str) -> None:
        raise TelegramNetworkError(
            method=SendMessage(chat_id=chat_id, text=text),
            message="Request timeout",
        )

    result = await reminders_module.send_booking_reminder(
        slot_id=slot.slot_id,
        reminder_type=ReminderType.BEFORE_24H,
        expected_cancel_token="tok-neterr",
        session_factory=reminder_session_maker,
        sender=flaky_sender,
        now=now,
    )
    assert result["status"] == "ambiguous_error"

    await db_session.refresh(slot)
    assert slot.reminder_24h_sent_at == now


async def test_send_telegram_message_requires_bot_token_lazily(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from appointment_booking.bot import config as bot_config

    monkeypatch.setattr(bot_config.bot_settings, "BOT_TOKEN", None)

    with pytest.raises(RuntimeError, match="BOT_TOKEN is not configured"):
        await reminders_module.send_telegram_message("12345", "hello")


async def test_malformed_bot_token_releases_claim_for_retry(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from appointment_booking.bot import config as bot_config

    doctor, service = await _create_doctor_and_service(db_session)
    now = datetime(2026, 12, 30, 12, 0, tzinfo=UTC)
    slot = await _create_booked_slot(
        db_session,
        doctor=doctor,
        service=service,
        start_time=now + timedelta(hours=23),
        booked_at=now - timedelta(hours=5),
        telegram_id="5004",
        telephone="+905551110053",
        cancel_token="tok-bad-token",
    )

    monkeypatch.setattr(bot_config.bot_settings, "BOT_TOKEN", "not-a-valid-token")

    result = await reminders_module.send_booking_reminder(
        slot_id=slot.slot_id,
        reminder_type=ReminderType.BEFORE_24H,
        expected_cancel_token="tok-bad-token",
        session_factory=reminder_session_maker,
        now=now,
    )
    assert result["status"] == "transient_error"

    await db_session.refresh(slot)
    assert slot.reminder_24h_sent_at is None


async def test_slot_admin_preserves_reminder_state_when_patient_id_is_string(
    db_session: AsyncSession,
) -> None:
    doctor, service = await _create_doctor_and_service(db_session)
    now = datetime(2026, 12, 30, 12, 0, tzinfo=UTC)
    booked_at = now - timedelta(hours=5)
    sent_24h = now - timedelta(hours=1)
    slot = await _create_booked_slot(
        db_session,
        doctor=doctor,
        service=service,
        start_time=now + timedelta(hours=1, minutes=59),
        booked_at=booked_at,
        telegram_id="6001",
        telephone="+905551110060",
        room_number="101",
        cancel_token="tok-admin",
    )
    slot.reminder_24h_sent_at = sent_24h
    await db_session.commit()
    await db_session.refresh(slot)

    admin_view = SlotAdmin()
    form_data = {
        "room_number": "205",
        "patient": str(slot.patient_id),
        "service": str(slot.service_id),
        "status": SlotStatus.BOOKED.name,
    }
    await admin_view.on_model_change(
        data=form_data,
        model=slot,
        is_created=False,
        request=cast(Request, object()),
    )

    assert slot.room_number == "205"
    assert slot.cancel_token == "tok-admin"
    assert slot.booked_at == booked_at
    assert slot.reminder_24h_sent_at == sent_24h
    assert slot.reminder_2h_sent_at is None
