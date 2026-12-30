import enum
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from aiogram import Bot
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
    TelegramUnauthorizedError,
)
from aiogram.utils.token import TokenValidationError
from sqlalchemy import and_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from appointment_booking.config import settings
from appointment_booking.database import async_session_maker
from appointment_booking.models import Patient, Slot, SlotStatus
from appointment_booking.tasks.broker import broker

logger = logging.getLogger(__name__)

REMINDER_24H_LEAD = timedelta(hours=24)
REMINDER_2H_LEAD = timedelta(hours=2)

TelegramSender = Callable[[str, str], Awaitable[None]]
ReminderEnqueuer = Callable[[int, str, str | None], Awaitable[Any]]


class ReminderType(str, enum.Enum):
    BEFORE_24H = "24h"
    BEFORE_2H = "2h"


def _get_bot_token() -> str:
    # Ленивое чтение, чтобы импорт модуля задач и тесты не требовали BOT_TOKEN.
    from appointment_booking.bot.config import bot_settings

    token = (bot_settings.BOT_TOKEN or "").strip()
    if not token:
        raise RuntimeError(
            "BOT_TOKEN is not configured; cannot send Telegram booking reminder."
        )
    return token


async def send_telegram_message(chat_id: str, text: str) -> None:
    token = _get_bot_token()
    try:
        bot = Bot(token=token)
    except TokenValidationError as exc:
        raise RuntimeError(
            "BOT_TOKEN is not a valid Telegram bot token; "
            "cannot send Telegram booking reminder."
        ) from exc
    try:
        await bot.send_message(chat_id=chat_id, text=text)
    finally:
        await bot.session.close()


def format_reminder_text(slot: Slot) -> str:
    local_start = slot.start_time.astimezone(settings.clinic_tz)
    date_str = local_start.strftime("%d.%m.%Y")
    time_str = local_start.strftime("%H:%M")
    doctor_name = slot.doctor.name if slot.doctor is not None else "врачу"
    service_name = slot.service.name if slot.service is not None else "приём"
    return (
        "Напоминаем о вашем приёме:\n"
        f"Дата и время: {date_str} в {time_str}\n"
        f"Врач: {doctor_name}\n"
        f"Услуга: {service_name}\n"
        f"Кабинет: {slot.room_number}"
    )


def _reminder_column(reminder_type: ReminderType) -> Any:
    if reminder_type is ReminderType.BEFORE_24H:
        return Slot.reminder_24h_sent_at
    return Slot.reminder_2h_sent_at


def _reminder_window_conditions(
    reminder_type: ReminderType,
    now: datetime,
) -> list[Any]:
    if reminder_type is ReminderType.BEFORE_24H:
        return [
            Slot.start_time > now + REMINDER_2H_LEAD,
            Slot.start_time <= now + REMINDER_24H_LEAD,
            or_(
                Slot.booked_at.is_(None),
                Slot.booked_at <= Slot.start_time - REMINDER_24H_LEAD,
            ),
        ]
    return [
        Slot.start_time > now,
        Slot.start_time <= now + REMINDER_2H_LEAD,
        or_(
            Slot.booked_at.is_(None),
            Slot.booked_at <= Slot.start_time - REMINDER_2H_LEAD,
        ),
    ]


def _has_telegram_id_condition() -> Any:
    return Slot.patient.has(
        and_(Patient.telegram_id.is_not(None), Patient.telegram_id != "")
    )


async def send_booking_reminder(
    slot_id: int,
    reminder_type: ReminderType | str,
    expected_cancel_token: str | None = None,
    *,
    session_factory: async_sessionmaker[AsyncSession] = async_session_maker,
    sender: TelegramSender = send_telegram_message,
    now: datetime | None = None,
) -> dict[str, Any]:
    parsed_type = ReminderType(reminder_type)
    current_time = (now or datetime.now(UTC)).astimezone(UTC)
    sent_column = _reminder_column(parsed_type)

    claim_conditions = [
        Slot.slot_id == slot_id,
        Slot.status == SlotStatus.BOOKED,
        Slot.patient_id.is_not(None),
        sent_column.is_(None),
        _has_telegram_id_condition(),
        *_reminder_window_conditions(parsed_type, current_time),
    ]
    if expected_cancel_token is not None:
        claim_conditions.append(Slot.cancel_token == expected_cancel_token)

    chat_id: str
    message_text: str

    async with session_factory() as session:
        claim_stmt = (
            update(Slot)
            .where(*claim_conditions)
            .values({sent_column.key: current_time})
            .returning(Slot.slot_id)
        )
        claimed_id = (await session.execute(claim_stmt)).scalar_one_or_none()
        if claimed_id is None:
            await session.rollback()
            return {
                "status": "skipped",
                "slot_id": slot_id,
                "reminder_type": parsed_type.value,
            }

        slot_stmt = (
            select(Slot)
            .where(Slot.slot_id == slot_id)
            .options(
                selectinload(Slot.doctor),
                selectinload(Slot.service),
                selectinload(Slot.patient),
            )
        )
        slot = (await session.execute(slot_stmt)).scalar_one()
        if slot.patient is None or not slot.patient.telegram_id:
            await session.rollback()
            return {
                "status": "skipped",
                "slot_id": slot_id,
                "reminder_type": parsed_type.value,
            }

        chat_id = slot.patient.telegram_id
        message_text = format_reminder_text(slot)
        # Фиксируем отметку отправки до сетевого вызова, чтобы не держать
        # открытую транзакцию БД на время HTTP-запроса в Telegram.
        await session.commit()

    try:
        await sender(chat_id, message_text)
    except (TelegramForbiddenError, TelegramBadRequest) as exc:
        logger.warning(
            "Permanent Telegram error sending %s reminder for slot %s: %s",
            parsed_type.value,
            slot_id,
            exc,
        )
        return {
            "status": "permanent_error",
            "slot_id": slot_id,
            "reminder_type": parsed_type.value,
        }
    except (
        TelegramRetryAfter,
        TelegramServerError,
        TelegramUnauthorizedError,
        TokenValidationError,
        RuntimeError,
    ) as exc:
        logger.warning(
            "Retryable error sending %s reminder for slot %s; releasing claim: %s",
            parsed_type.value,
            slot_id,
            exc,
        )
        async with session_factory() as session:
            await session.execute(
                update(Slot)
                .where(
                    Slot.slot_id == slot_id,
                    sent_column == current_time,
                )
                .values({sent_column.key: None})
            )
            await session.commit()
        return {
            "status": "transient_error",
            "slot_id": slot_id,
            "reminder_type": parsed_type.value,
        }
    except (TelegramNetworkError, TelegramAPIError, OSError) as exc:
        # Политика at-most-once: при сетевом сбое запрос уже мог дойти до Telegram,
        # поэтому отметку сохраняем, чтобы не отправить пациенту дубль.
        logger.warning(
            "Ambiguous error sending %s reminder for slot %s; keeping claim: %s",
            parsed_type.value,
            slot_id,
            exc,
        )
        return {
            "status": "ambiguous_error",
            "slot_id": slot_id,
            "reminder_type": parsed_type.value,
        }

    return {
        "status": "sent",
        "slot_id": slot_id,
        "reminder_type": parsed_type.value,
    }


async def _default_enqueue(
    slot_id: int,
    reminder_type: str,
    expected_cancel_token: str | None,
) -> Any:
    return await send_booking_reminder_task.kiq(
        slot_id=slot_id,
        reminder_type=reminder_type,
        expected_cancel_token=expected_cancel_token,
    )


async def dispatch_booking_reminders(
    *,
    session_factory: async_sessionmaker[AsyncSession] = async_session_maker,
    enqueue: ReminderEnqueuer = _default_enqueue,
    now: datetime | None = None,
) -> dict[str, int]:
    current_time = (now or datetime.now(UTC)).astimezone(UTC)
    counts = {
        ReminderType.BEFORE_24H.value: 0,
        ReminderType.BEFORE_2H.value: 0,
    }

    async with session_factory() as session:
        for reminder_type in (ReminderType.BEFORE_24H, ReminderType.BEFORE_2H):
            sent_column = _reminder_column(reminder_type)
            stmt = (
                select(Slot.slot_id, Slot.cancel_token)
                .join(Patient, Slot.patient_id == Patient.patient_id)
                .where(
                    Slot.status == SlotStatus.BOOKED,
                    sent_column.is_(None),
                    Patient.telegram_id.is_not(None),
                    Patient.telegram_id != "",
                    *_reminder_window_conditions(reminder_type, current_time),
                )
                .order_by(Slot.start_time.asc(), Slot.slot_id.asc())
            )
            rows = (await session.execute(stmt)).all()
            for slot_id, cancel_token in rows:
                await enqueue(slot_id, reminder_type.value, cancel_token)
                counts[reminder_type.value] += 1

    return counts


@broker.task
async def send_booking_reminder_task(
    slot_id: int,
    reminder_type: str,
    expected_cancel_token: str | None = None,
) -> dict[str, Any]:
    """Send a single Telegram booking reminder after re-checking DB state."""
    return await send_booking_reminder(
        slot_id=slot_id,
        reminder_type=reminder_type,
        expected_cancel_token=expected_cancel_token,
    )


@broker.task(schedule=[{"cron": "* * * * *"}])
async def dispatch_booking_reminders_task() -> dict[str, int]:
    """Periodically find due bookings and enqueue Telegram reminder tasks."""
    return await dispatch_booking_reminders()
