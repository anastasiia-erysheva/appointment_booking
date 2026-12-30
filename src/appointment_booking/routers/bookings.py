import hashlib
import secrets
from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Path, Query, Response, status
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from appointment_booking.config import settings
from appointment_booking.database import get_session
from appointment_booking.errors import AppError, ErrorCode
from appointment_booking.models import (
    DoctorService,
    Patient,
    Service,
    Slot,
    SlotStatus,
)
from appointment_booking.schemas import (
    BookingCancel,
    BookingCreate,
    BookingRead,
    SlotRead,
)

router = APIRouter(prefix="/bookings", tags=["bookings"])

SlotIdPath = Annotated[int, Path(..., ge=1, le=2_147_483_647)]
TelegramIdPath = Annotated[str, Path(..., min_length=1, max_length=64)]
ServiceTokenHeader = Annotated[str | None, Header(alias="X-Service-Token")]


def _verify_service_token(service_token: str | None) -> None:
    expected = settings.BOT_SERVICE_TOKEN.strip()
    provided = (service_token or "").strip()
    if (
        not expected
        or not provided
        or not expected.isascii()
        or not provided.isascii()
        or not secrets.compare_digest(
            provided.encode("utf-8"), expected.encode("utf-8")
        )
    ):
        raise AppError(
            status.HTTP_401_UNAUTHORIZED,
            ErrorCode.UNAUTHORIZED,
            "Invalid or missing service token",
        )


def _matches_cancel_token_prefix(
    cancel_token: str | None,
    prefix: str,
) -> bool:
    if not cancel_token or not prefix.isascii():
        return False
    digest = hashlib.sha256(cancel_token.encode()).hexdigest()
    return secrets.compare_digest(
        digest[: len(prefix)].encode("ascii"),
        prefix.lower().encode("ascii"),
    )


def _email_conflict() -> AppError:
    return AppError(
        status.HTTP_409_CONFLICT,
        ErrorCode.PATIENT_EMAIL_CONFLICT,
        "Patient with this email already exists",
    )


def _telegram_conflict() -> AppError:
    return AppError(
        status.HTTP_409_CONFLICT,
        ErrorCode.PATIENT_TELEGRAM_CONFLICT,
        "Unable to complete booking",
    )


async def _get_patient_by_telephone(
    session: AsyncSession, telephone: str
) -> Patient | None:
    result = await session.execute(
        select(Patient).where(Patient.telephone == telephone)
    )
    return result.scalar_one_or_none()


async def _ensure_contacts_are_free(
    session: AsyncSession,
    email: str | None,
    telegram_id: str | None,
    exclude_patient_id: int | None = None,
) -> None:
    """Raise a conflict error if email or telegram_id belongs to another patient."""
    if email is not None:
        stmt = select(Patient.patient_id).where(Patient.email == email)
        if exclude_patient_id is not None:
            stmt = stmt.where(Patient.patient_id != exclude_patient_id)
        if (await session.execute(stmt)).first() is not None:
            raise _email_conflict()

    if telegram_id is not None:
        stmt = select(Patient.patient_id).where(Patient.telegram_id == telegram_id)
        if exclude_patient_id is not None:
            stmt = stmt.where(Patient.patient_id != exclude_patient_id)
        if (await session.execute(stmt)).first() is not None:
            raise _telegram_conflict()


async def _update_patient_data(
    session: AsyncSession, patient: Patient, payload: BookingCreate
) -> None:
    """Store updated data of an existing patient; never overwrite contacts with None."""
    if (
        patient.telegram_id is not None
        and payload.telegram_id is not None
        and payload.telegram_id != patient.telegram_id
    ):
        raise _telegram_conflict()

    new_email = payload.email if payload.email != patient.email else None
    new_telegram = (
        payload.telegram_id if payload.telegram_id != patient.telegram_id else None
    )
    if new_email is not None or new_telegram is not None:
        # Checks must run before assigning: autoflush would send the UPDATE first.
        await _ensure_contacts_are_free(
            session, new_email, new_telegram, exclude_patient_id=patient.patient_id
        )
        if new_email is not None:
            patient.email = new_email
        if new_telegram is not None:
            patient.telegram_id = new_telegram

    if patient.name != payload.patient_name:
        patient.name = payload.patient_name


async def _create_patient(session: AsyncSession, payload: BookingCreate) -> Patient:
    """Create a patient, or return the one a concurrent request has just created.

    The INSERT runs inside a SAVEPOINT, so a unique violation rolls back only the
    INSERT and the row lock on the slot (FOR UPDATE) is kept. The flush happens
    when the SAVEPOINT block exits.
    """
    try:
        async with session.begin_nested():
            patient = Patient(
                name=payload.patient_name,
                telephone=payload.telephone,
                email=payload.email,
                telegram_id=payload.telegram_id,
            )
            session.add(patient)
    except IntegrityError:
        existing = await _get_patient_by_telephone(session, payload.telephone)
        if existing is not None:
            # A parallel request created this patient first: reuse the record.
            await _update_patient_data(session, existing, payload)
            return existing
        # Otherwise the violation came from email / telegram_id of another patient.
        await _ensure_contacts_are_free(session, payload.email, payload.telegram_id)
        raise
    return patient


async def _load_booking(session: AsyncSession, slot_id: int) -> Slot:
    """Load a slot with all relations needed by BookingRead (no lazy loading)."""
    stmt = (
        select(Slot)
        .where(Slot.slot_id == slot_id)
        .options(
            selectinload(Slot.doctor),
            selectinload(Slot.service),
            selectinload(Slot.patient),
        )
        .execution_options(populate_existing=True)
    )
    return (await session.execute(stmt)).scalar_one()


@router.post(
    "",
    response_model=BookingRead,
    status_code=status.HTTP_201_CREATED,
    operation_id="createBooking",
)
async def create_booking(
    payload: BookingCreate,
    response: Response,
    session: AsyncSession = Depends(get_session),
) -> Slot:
    """Book an available slot for a patient.

    Returns 201 for a new booking. A repeated request for an already booked slot
    with matching telephone, service_id, and telegram_id returns the existing
    booking with 200 (idempotent retry); any other request for a taken slot
    (including a mismatched telegram_id) is rejected with 409 (slot_taken).
    """
    slot_stmt = select(Slot).where(Slot.slot_id == payload.slot_id).with_for_update()
    slot = (await session.execute(slot_stmt)).scalar_one_or_none()

    if slot is None:
        raise AppError(
            status.HTTP_404_NOT_FOUND,
            ErrorCode.SLOT_NOT_FOUND,
            "Slot not found",
        )

    service_result = await session.execute(
        select(Service).where(Service.service_id == payload.service_id)
    )
    service = service_result.scalar_one_or_none()
    if service is None:
        raise AppError(
            status.HTTP_404_NOT_FOUND,
            ErrorCode.SERVICE_NOT_FOUND,
            "Service not found",
        )

    doctor_service_result = await session.execute(
        select(DoctorService).where(
            DoctorService.doctor_id == slot.doctor_id,
            DoctorService.service_id == payload.service_id,
        )
    )
    if doctor_service_result.scalar_one_or_none() is None:
        raise AppError(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            ErrorCode.SERVICE_NOT_PROVIDED,
            "Doctor does not provide the selected service",
        )

    if slot.end_time - slot.start_time < timedelta(minutes=service.duration_minutes):
        raise AppError(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            ErrorCode.SERVICE_TOO_LONG,
            "Service duration does not fit into the slot",
        )

    if slot.status != SlotStatus.FREE or slot.patient_id is not None:
        if slot.status == SlotStatus.BOOKED and slot.patient_id is not None:
            booked_patient = await session.get(Patient, slot.patient_id)
            if booked_patient is not None and (
                booked_patient.telephone == payload.telephone
                and slot.service_id == payload.service_id
                and booked_patient.telegram_id == payload.telegram_id
            ):
                # Idempotent retry of an already completed booking.
                response.status_code = status.HTTP_200_OK
                return await _load_booking(session, slot.slot_id)
        raise AppError(
            status.HTTP_409_CONFLICT,
            ErrorCode.SLOT_TAKEN,
            "Slot is not available for booking",
        )

    if slot.start_time < datetime.now(UTC):
        raise AppError(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            ErrorCode.SLOT_IN_PAST,
            "Cannot book a slot in the past",
        )

    patient = await _get_patient_by_telephone(session, payload.telephone)
    if patient is not None:
        await _update_patient_data(session, patient, payload)
    else:
        await _ensure_contacts_are_free(session, payload.email, payload.telegram_id)
        patient = await _create_patient(session, payload)

    try:
        slot.patient_id = patient.patient_id
        slot.service_id = payload.service_id
        slot.status = SlotStatus.BOOKED
        slot.cancel_token = secrets.token_urlsafe(32)
        slot.booked_at = datetime.now(UTC)
        slot.reminder_24h_sent_at = None
        slot.reminder_2h_sent_at = None
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        orig = getattr(exc, "orig", None)
        cause = getattr(orig, "__cause__", orig)
        constraint = (getattr(cause, "constraint_name", None) or "").lower()
        if "email" in constraint:
            raise _email_conflict() from exc
        if "telegram" in constraint:
            raise _telegram_conflict() from exc
        raise AppError(
            status.HTTP_409_CONFLICT,
            ErrorCode.SLOT_TAKEN,
            "Slot is already taken",
        ) from exc

    return await _load_booking(session, slot.slot_id)


@router.get(
    "/by-telegram/{telegram_id}",
    response_model=list[BookingRead],
    status_code=status.HTTP_200_OK,
    operation_id="listBookingsByTelegram",
)
async def list_bookings_by_telegram(
    telegram_id: TelegramIdPath,
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    x_service_token: ServiceTokenHeader = None,
    session: AsyncSession = Depends(get_session),
) -> list[Slot]:
    """Return active upcoming bookings for a patient identified by telegram_id."""
    _verify_service_token(x_service_token)
    cleaned_telegram_id = telegram_id.strip()
    if not cleaned_telegram_id:
        raise AppError(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            ErrorCode.BAD_REQUEST,
            "telegram_id must not be empty",
        )

    stmt = (
        select(Slot)
        .join(Patient, Slot.patient_id == Patient.patient_id)
        .where(
            Patient.telegram_id == cleaned_telegram_id,
            Slot.status == SlotStatus.BOOKED,
            Slot.start_time >= datetime.now(UTC),
        )
        .options(
            selectinload(Slot.doctor),
            selectinload(Slot.service),
            selectinload(Slot.patient),
        )
        .order_by(Slot.start_time.asc(), Slot.slot_id.asc())
        .offset(offset)
        .limit(limit)
    )
    result = await session.execute(stmt)
    slots = list(result.scalars().all())
    missing_slots = [slot for slot in slots if slot.cancel_token is None]
    if missing_slots:
        for slot in missing_slots:
            candidate = secrets.token_urlsafe(32)
            await session.execute(
                update(Slot)
                .where(Slot.slot_id == slot.slot_id, Slot.cancel_token.is_(None))
                .values(cancel_token=candidate)
            )
        await session.commit()
        refreshed = await session.execute(
            select(Slot.slot_id, Slot.cancel_token).where(
                Slot.slot_id.in_([slot.slot_id for slot in missing_slots])
            )
        )
        token_by_slot_id = dict(refreshed.all())
        for slot in missing_slots:
            slot.cancel_token = token_by_slot_id.get(slot.slot_id)
    return slots


@router.patch(
    "/{slot_id}/cancel",
    response_model=SlotRead,
    status_code=status.HTTP_200_OK,
    operation_id="cancelBooking",
)
async def cancel_booking(
    slot_id: SlotIdPath,
    payload: BookingCancel,
    x_service_token: ServiceTokenHeader = None,
    session: AsyncSession = Depends(get_session),
) -> Slot:
    """Cancel an existing booking and release the slot back to FREE."""
    if payload.telegram_id is not None:
        _verify_service_token(x_service_token)

    slot_stmt = select(Slot).where(Slot.slot_id == slot_id).with_for_update()
    slot = (await session.execute(slot_stmt)).scalar_one_or_none()

    if payload.cancel_token is not None:
        if (
            slot is None
            or slot.cancel_token is None
            or not secrets.compare_digest(
                slot.cancel_token.encode("utf-8"),
                payload.cancel_token.encode("utf-8"),
            )
        ):
            raise AppError(
                status.HTTP_404_NOT_FOUND,
                ErrorCode.SLOT_NOT_FOUND,
                "Slot not found",
            )

        if slot.status == SlotStatus.FREE and slot.patient_id is None:
            # Idempotent retry: the booking with this cancel_token was already cancelled.
            return slot

        if slot.status != SlotStatus.BOOKED:
            raise AppError(
                status.HTTP_409_CONFLICT,
                ErrorCode.SLOT_NOT_BOOKED,
                "Slot is not booked",
            )
    else:
        if slot is None:
            raise AppError(
                status.HTTP_404_NOT_FOUND,
                ErrorCode.SLOT_NOT_FOUND,
                "Slot not found",
            )

        if slot.status != SlotStatus.BOOKED or slot.patient_id is None:
            raise AppError(
                status.HTTP_409_CONFLICT,
                ErrorCode.SLOT_NOT_BOOKED,
                "Slot is not booked",
            )

        patient = await session.get(Patient, slot.patient_id)
        if patient is None or patient.telegram_id != payload.telegram_id:
            raise AppError(
                status.HTTP_403_FORBIDDEN,
                ErrorCode.BOOKING_FORBIDDEN,
                "You can only cancel your own bookings",
            )

        if payload.cancel_token_prefix is None or not _matches_cancel_token_prefix(
            slot.cancel_token, payload.cancel_token_prefix
        ):
            raise AppError(
                status.HTTP_409_CONFLICT,
                ErrorCode.SLOT_NOT_BOOKED,
                "This booking is no longer active",
            )

    if slot.start_time < datetime.now(UTC):
        raise AppError(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            ErrorCode.SLOT_IN_PAST,
            "Cannot cancel a booking in the past",
        )

    try:
        slot.status = SlotStatus.FREE
        slot.patient_id = None
        slot.service_id = None
        slot.booked_at = None
        slot.reminder_24h_sent_at = None
        slot.reminder_2h_sent_at = None
        if payload.telegram_id is not None:
            slot.cancel_token = None
        await session.commit()
    except SQLAlchemyError as exc:
        await session.rollback()
        raise AppError(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            ErrorCode.INTERNAL_ERROR,
            "Failed to cancel booking",
        ) from exc

    return slot
