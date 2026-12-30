import secrets
from datetime import UTC, datetime
from typing import Any, NoReturn

from fastapi import FastAPI
from sqladmin import Admin, ModelView
from sqladmin.authentication import AuthenticationBackend
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.orm.attributes import flag_modified
from starlette.requests import Request
from wtforms import ValidationError

from appointment_booking.config import settings
from appointment_booking.models import (
    Doctor,
    DoctorService,
    Patient,
    Service,
    Slot,
    SlotStatus,
)


class AdminAuth(AuthenticationBackend):
    async def login(self, request: Request) -> bool:
        form = await request.form()
        username = str(form.get("username", ""))
        password = str(form.get("password", ""))

        is_valid_user = secrets.compare_digest(username, settings.ADMIN_USERNAME)
        is_valid_pass = secrets.compare_digest(password, settings.ADMIN_PASSWORD)

        if is_valid_user and is_valid_pass:
            request.session.update({"authenticated": True})
            return True
        return False

    async def logout(self, request: Request) -> bool:
        request.session.clear()
        return True

    async def authenticate(self, request: Request) -> bool:
        return bool(request.session.get("authenticated", False))


class PatientAdmin(ModelView, model=Patient):
    column_list = [
        Patient.patient_id,
        Patient.name,
        Patient.gender,
        Patient.telephone,
        Patient.email,
        Patient.telegram_id,
    ]
    column_searchable_list = [Patient.name, Patient.telephone, Patient.email]
    column_sortable_list = [Patient.patient_id, Patient.name]
    form_excluded_columns = [Patient.slots]
    can_delete = False
    name = "Patient"
    name_plural = "Patients"
    icon = "fa-solid fa-hospital-user"

    async def on_model_change(
        self, data: dict[str, Any], model: Patient, is_created: bool, request: Request
    ) -> None:
        for field in ("email", "telegram_id"):
            value = data.get(field)
            if isinstance(value, str) and not value.strip():
                data[field] = None
                setattr(model, field, None)


class DoctorAdmin(ModelView, model=Doctor):
    column_list = [
        Doctor.doctor_id,
        Doctor.name,
        Doctor.specialty,
    ]
    column_searchable_list = [Doctor.name, Doctor.specialty]
    column_sortable_list = [Doctor.doctor_id, Doctor.name, Doctor.specialty]
    form_excluded_columns = [Doctor.doctor_services, Doctor.slots]
    can_delete = False
    name = "Doctor"
    name_plural = "Doctors"
    icon = "fa-solid fa-user-doctor"


class ServiceAdmin(ModelView, model=Service):
    column_list = [
        Service.service_id,
        Service.name,
        Service.duration_minutes,
        Service.price,
    ]
    column_searchable_list = [Service.name]
    column_sortable_list = [
        Service.service_id,
        Service.name,
        Service.duration_minutes,
        Service.price,
    ]
    form_excluded_columns = [Service.doctor_services, Service.slots]
    can_delete = False
    name = "Service"
    name_plural = "Services"
    icon = "fa-solid fa-stethoscope"

    async def on_model_change(
        self, data: dict[str, Any], model: Service, is_created: bool, request: Request
    ) -> None:
        price = data.get("price") if data.get("price") is not None else model.price
        duration = (
            data.get("duration_minutes")
            if data.get("duration_minutes") is not None
            else model.duration_minutes
        )
        if price is not None and price < 0:
            raise ValidationError("Price must be greater than or equal to 0.")
        if duration is not None and duration <= 0:
            raise ValidationError("Duration must be greater than 0 minutes.")


class DoctorServiceAdmin(ModelView, model=DoctorService):
    column_list = [
        DoctorService.doctor_service_id,
        DoctorService.doctor,
        DoctorService.service,
    ]
    column_sortable_list = [DoctorService.doctor_service_id]
    name = "Doctor Service"
    name_plural = "Doctor Services"
    icon = "fa-solid fa-link"


class SlotAdmin(ModelView, model=Slot):
    column_list = [
        Slot.slot_id,
        Slot.doctor,
        Slot.service,
        Slot.patient,
        Slot.room_number,
        Slot.start_time,
        Slot.end_time,
        Slot.status,
    ]
    column_searchable_list = [Slot.room_number]
    column_sortable_list = [
        Slot.slot_id,
        Slot.room_number,
        Slot.start_time,
        Slot.end_time,
        Slot.status,
    ]
    form_excluded_columns = [
        Slot.cancel_token,
        Slot.booked_at,
        Slot.reminder_24h_sent_at,
        Slot.reminder_2h_sent_at,
    ]
    name = "Slot"
    name_plural = "Slots"
    icon = "fa-solid fa-calendar-check"

    column_labels = {
        Slot.start_time: f"Start time ({settings.CLINIC_TIMEZONE})",
        Slot.end_time: f"End time ({settings.CLINIC_TIMEZONE})",
    }

    @staticmethod
    def _to_clinic_tz(value: datetime | None) -> datetime | None:
        if value is not None and value.tzinfo is not None:
            return value.astimezone(settings.clinic_tz)
        return value

    column_formatters = {
        Slot.start_time: lambda m, a: SlotAdmin._to_clinic_tz(m.start_time),
        Slot.end_time: lambda m, a: SlotAdmin._to_clinic_tz(m.end_time),
    }
    column_formatters_detail = column_formatters

    async def get_form_data_for_edit(self, obj: Any) -> dict[str, Any]:
        data = await super().get_form_data_for_edit(obj)
        for field in ("start_time", "end_time"):
            data[field] = self._to_clinic_tz(data.get(field))
        return data

    @staticmethod
    def _extract_patient_id(patient: Any) -> int | None:
        if patient is None or isinstance(patient, bool):
            return None
        if isinstance(patient, int):
            return patient
        if isinstance(patient, str):
            stripped = patient.strip()
            return int(stripped) if stripped.isdigit() else None
        patient_id = getattr(patient, "patient_id", None)
        return patient_id if isinstance(patient_id, int) else None

    @staticmethod
    def _normalize_status(raw_status: Any) -> SlotStatus | None:
        if isinstance(raw_status, SlotStatus):
            return raw_status
        if isinstance(raw_status, str):
            if raw_status in SlotStatus.__members__:
                return SlotStatus[raw_status]
            try:
                return SlotStatus(raw_status.lower())
            except ValueError:
                return None
        return None

    async def on_model_change(
        self, data: dict[str, Any], model: Slot, is_created: bool, request: Request
    ) -> None:
        if "room_number" in data or model.room_number is not None:
            raw_room = (
                data["room_number"] if "room_number" in data else model.room_number
            )
            if isinstance(raw_room, str):
                normalized_room = raw_room.strip().upper()
                if not normalized_room:
                    raise ValidationError("Room number cannot be empty.")
                data["room_number"] = normalized_room
                model.room_number = normalized_room

        prev_start_time = None if is_created else model.start_time

        for field in ("start_time", "end_time"):
            dt = data.get(field)
            if isinstance(dt, datetime):
                # sqladmin отдаёт время из формы с tzinfo=UTC, хотя оператор ввёл
                # часы клиники, поэтому подменяем пояс, а не конвертируем.
                dt_utc = dt.replace(tzinfo=settings.clinic_tz).astimezone(UTC)
                data[field] = dt_utc
                setattr(model, field, dt_utc)

        start_time = data.get("start_time") or model.start_time
        end_time = data.get("end_time") or model.end_time
        if start_time and end_time and end_time <= start_time:
            raise ValidationError("End time must be after start time.")

        patient = data["patient"] if "patient" in data else model.patient
        service = data["service"] if "service" in data else model.service
        raw_status = data["status"] if "status" in data else model.status
        status = self._normalize_status(raw_status) or SlotStatus.FREE

        has_patient = bool(patient)
        has_service = bool(service)

        if has_patient:
            if not has_service:
                raise ValidationError("Service is required when a patient is assigned.")
            if status == SlotStatus.UNAVAILABLE:
                raise ValidationError(
                    "Cannot set status to UNAVAILABLE when a patient is assigned."
                )
            prev_status = None if is_created else model.status
            prev_patient_id = None if is_created else model.patient_id
            new_patient_id = self._extract_patient_id(patient)
            is_new_booking = (
                not model.cancel_token
                or prev_status != SlotStatus.BOOKED
                or new_patient_id != prev_patient_id
            )
            if is_new_booking:
                model.cancel_token = secrets.token_urlsafe(32)
                model.booked_at = datetime.now(UTC)
                model.reminder_24h_sent_at = None
                model.reminder_2h_sent_at = None
                flag_modified(model, "reminder_24h_sent_at")
                flag_modified(model, "reminder_2h_sent_at")
            elif prev_start_time != start_time:
                model.booked_at = datetime.now(UTC)
                model.reminder_24h_sent_at = None
                model.reminder_2h_sent_at = None
                flag_modified(model, "reminder_24h_sent_at")
                flag_modified(model, "reminder_2h_sent_at")
            data["status"] = SlotStatus.BOOKED.name
            model.status = SlotStatus.BOOKED
        else:
            prev_has_patient = not is_created and bool(
                model.patient_id or model.patient
            )
            if status == SlotStatus.BOOKED:
                if prev_has_patient:
                    status = SlotStatus.FREE
                else:
                    raise ValidationError(
                        "Cannot set status to BOOKED without an assigned patient."
                    )
            data["status"] = status.name
            model.status = status
            data["service"] = None
            model.service_id = None
            if prev_has_patient:
                model.cancel_token = None
            model.booked_at = None
            model.reminder_24h_sent_at = None
            model.reminder_2h_sent_at = None

    _OVERLAP_ERROR_MESSAGES: dict[str, str] = {
        "excl_slot_doctor_overlap": "Doctor already has a slot during this time.",
        "excl_slot_room_overlap": "Room is already occupied during this time.",
    }

    @classmethod
    def _handle_integrity_error(cls, exc: IntegrityError) -> NoReturn:
        orig = exc.orig
        pg_exc = getattr(orig, "__cause__", orig)
        sqlstate = (
            getattr(pg_exc, "sqlstate", None)
            or getattr(orig, "sqlstate", None)
            or getattr(orig, "pgcode", None)
        )
        if sqlstate == "23P01":
            constraint_name = getattr(pg_exc, "constraint_name", None) or getattr(
                orig, "constraint_name", None
            )
            message = cls._OVERLAP_ERROR_MESSAGES.get(
                constraint_name,
                "Slot overlaps with an existing slot.",
            )
            raise ValidationError(message) from exc
        raise ValidationError("Failed to save slot") from exc

    async def insert_model(self, request: Request, data: dict[str, Any]) -> Any:
        try:
            return await super().insert_model(request, data)
        except IntegrityError as exc:
            self._handle_integrity_error(exc)

    async def update_model(
        self, request: Request, pk: str, data: dict[str, Any]
    ) -> Any:
        try:
            return await super().update_model(request, pk, data)
        except IntegrityError as exc:
            self._handle_integrity_error(exc)


def setup_admin(app: FastAPI, engine: AsyncEngine) -> Admin:
    authentication_backend = AdminAuth(secret_key=settings.ADMIN_SECRET_KEY)
    admin = Admin(app, engine, authentication_backend=authentication_backend)
    admin.add_view(PatientAdmin)
    admin.add_view(DoctorAdmin)
    admin.add_view(ServiceAdmin)
    admin.add_view(DoctorServiceAdmin)
    admin.add_view(SlotAdmin)
    return admin
