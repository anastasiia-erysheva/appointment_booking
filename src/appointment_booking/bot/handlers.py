import asyncio
import hashlib
import itertools
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from functools import partial
from zoneinfo import ZoneInfo

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)

from appointment_booking.bot.api_client import (
    ApiClientError,
    Booking,
    BookingApiClient,
    BookingConflictError,
    BookingForbiddenError,
    BookingRequest,
    BookingValidationError,
    Doctor,
    Service,
    Slot,
)
from appointment_booking.bot.config import bot_settings
from appointment_booking.bot.states import BookingStates

DOCTORS_PER_PAGE = 10
SLOTS_PER_PAGE = 10
MY_BOOKINGS_PER_PAGE = 5
TELEGRAM_MESSAGE_LIMIT = 4096
CANCEL_TOKEN_PREFIX_LEN = 16

DOCTORS_PAGE_PREFIX = "doctors_page:"
DOCTOR_PREFIX = "doctor:"
SERVICE_PREFIX = "service:"
SLOT_PREFIX = "slot:"
SLOTS_PAGE_PREFIX = "slots_page:"

ACTION_BACK = "booking:back"
ACTION_CANCEL = "booking:cancel"
ACTION_CONFIRM = "booking:confirm"

MY_BOOKING_CANCEL_PREFIX = "my_booking_cancel:"
MY_BOOKING_CANCEL_CONFIRM_PREFIX = "my_booking_cancel_confirm:"
MY_BOOKING_BACK = "my_booking:back"
MY_BOOKINGS_PAGE_PREFIX = "my_bookings_page:"

NO_BOOKINGS_TEXT = "You have no upcoming bookings. Send /start to book an appointment."
CANCEL_OUTCOME_UNKNOWN_TEXT = (
    "We could not confirm whether your booking was cancelled. "
    "Please send /my_bookings to check your current bookings."
)

NAME_PATTERN = re.compile(r"^[А-Яа-яЁёA-Za-z\s-]+$")
PHONE_PATTERN = re.compile(r"^\+[1-9]\d{7,14}$")

UNAVAILABLE_TEXT = (
    "Sorry, the clinic service is temporarily unavailable. Please try again later."
)
SESSION_EXPIRED_TEXT = (
    "Your booking session has expired. Please send /start to begin again."
)
BOOKING_IN_PROGRESS_TEXT = "Booking is being processed. Please wait..."
OUTDATED_MENU_TEXT = "This menu is outdated. Please use the latest message."
SHARE_CONTACT_BUTTON_TEXT = "Share phone number"
SHARE_CONTACT_PROMPT_TEXT = (
    "Tap the button below to share your phone number, or type it manually "
    "in international E.164 format (e.g., +905551234567)."
)
PHONE_RECEIVED_TEXT = "Phone number received."


class PageNavigationTracker:
    """Tracks the latest in-flight page navigation request per (chat_id, message_id)."""

    def __init__(self) -> None:
        self._counter = itertools.count(1)
        self._latest: dict[tuple[int, int], int] = {}

    def next_token(self, message_key: tuple[int, int]) -> int:
        token = next(self._counter)
        self._latest[message_key] = token
        return token

    def is_latest(self, message_key: tuple[int, int], token: int) -> bool:
        return self._latest.get(message_key) == token

    def release(self, message_key: tuple[int, int], token: int) -> None:
        if self._latest.get(message_key) == token:
            self._latest.pop(message_key, None)

    def invalidate_chat(self, chat_id: int) -> None:
        for key in [k for k in self._latest if k[0] == chat_id]:
            self._latest.pop(key, None)


class UserLockManager:
    """Per-user asyncio.Lock registry that cleans up idle locks."""

    def __init__(self) -> None:
        self._locks: dict[int, asyncio.Lock] = {}
        self._waiters: dict[int, int] = {}

    @asynccontextmanager
    async def lock(self, user_key: int) -> AsyncIterator[None]:
        lock = self._locks.get(user_key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[user_key] = lock
        self._waiters[user_key] = self._waiters.get(user_key, 0) + 1
        try:
            async with lock:
                yield
        finally:
            remaining = self._waiters.get(user_key, 1) - 1
            if remaining <= 0:
                self._waiters.pop(user_key, None)
                self._locks.pop(user_key, None)
            else:
                self._waiters[user_key] = remaining


def validate_patient_name(raw_name: str) -> str | None:
    cleaned = raw_name.strip()
    if len(cleaned) < 2 or len(cleaned) > 100:
        return None
    if not NAME_PATTERN.fullmatch(cleaned):
        return None
    return cleaned


def normalize_telephone(raw_phone: str) -> str | None:
    cleaned = re.sub(r"[^\d+]", "", raw_phone.strip())
    if not PHONE_PATTERN.fullmatch(cleaned):
        return None
    return cleaned


def format_slot_label(slot: Slot, tz: ZoneInfo | None = None) -> str:
    target_tz = tz or bot_settings.clinic_tz
    start_local = slot.start_time.astimezone(target_tz)
    end_local = slot.end_time.astimezone(target_tz)
    return f"{start_local:%b %d, %H:%M}-{end_local:%H:%M}"


def _booking_token_prefix(cancel_token: str | None) -> str | None:
    if not cancel_token:
        return None
    return hashlib.sha256(cancel_token.encode()).hexdigest()[:CANCEL_TOKEN_PREFIX_LEN]


def format_booking_time(booking: Booking, tz: ZoneInfo | None = None) -> str:
    target_tz = tz or bot_settings.clinic_tz
    start_local = booking.start_time.astimezone(target_tz)
    end_local = booking.end_time.astimezone(target_tz)
    return f"{start_local:%b %d, %H:%M}-{end_local:%H:%M}"


def _truncate_field(value: str, max_len: int) -> str:
    if len(value) <= max_len:
        return value
    return value[: max_len - 3].rstrip() + "..."


def format_bookings_list(
    bookings: list[Booking],
    *,
    page: int = 0,
    tz: ZoneInfo | None = None,
) -> str:
    start_idx = max(0, page) * MY_BOOKINGS_PER_PAGE + 1
    header = "Your upcoming bookings:"
    parts = [header]
    current_len = len(header)

    for idx, booking in enumerate(bookings, start=start_idx):
        time_label = format_booking_time(booking, tz)
        doctor_name = _truncate_field(booking.doctor.name, 80)
        doctor_specialty = _truncate_field(booking.doctor.specialty, 60)
        service_name = _truncate_field(booking.service.name, 80)
        room_number = _truncate_field(booking.room_number, 20)
        entry = (
            f"\n{idx}. {doctor_name} ({doctor_specialty})\n"
            f"   Service: {service_name}\n"
            f"   Time: {time_label}\n"
            f"   Room: {room_number} | Status: {booking.status}"
        )
        added_len = 1 + len(entry)  # "\n" + entry
        if current_len + added_len > TELEGRAM_MESSAGE_LIMIT:
            remaining = TELEGRAM_MESSAGE_LIMIT - current_len - 4  # "\n" + "..."
            if remaining > 0:
                parts.append(entry[:remaining].rstrip() + "...")
            break
        parts.append(entry)
        current_len += added_len

    return "\n".join(parts)[:TELEGRAM_MESSAGE_LIMIT]


def build_my_bookings_keyboard(
    bookings: list[Booking],
    *,
    page: int = 0,
    has_next: bool = False,
    tz: ZoneInfo | None = None,
) -> InlineKeyboardMarkup:
    current_page = max(0, page)
    start_idx = current_page * MY_BOOKINGS_PER_PAGE + 1
    buttons: list[list[InlineKeyboardButton]] = []
    for idx, booking in enumerate(bookings[:MY_BOOKINGS_PER_PAGE], start=start_idx):
        token_prefix = _booking_token_prefix(booking.cancel_token)
        if token_prefix is not None:
            cb_data = (
                f"{MY_BOOKING_CANCEL_PREFIX}"
                f"{booking.slot_id}:{current_page}:{token_prefix}"
            )
        else:
            cb_data = f"{MY_BOOKING_CANCEL_PREFIX}{booking.slot_id}:{current_page}"
        buttons.append(
            [
                InlineKeyboardButton(
                    text=f"Cancel #{idx} — {format_booking_time(booking, tz)}",
                    callback_data=cb_data,
                )
            ]
        )

    nav_row: list[InlineKeyboardButton] = []
    if current_page > 0:
        nav_row.append(
            InlineKeyboardButton(
                text="Previous",
                callback_data=f"{MY_BOOKINGS_PAGE_PREFIX}{current_page - 1}",
            )
        )
    if has_next:
        nav_row.append(
            InlineKeyboardButton(
                text="Next",
                callback_data=f"{MY_BOOKINGS_PAGE_PREFIX}{current_page + 1}",
            )
        )
    if nav_row:
        buttons.append(nav_row)

    return InlineKeyboardMarkup(inline_keyboard=buttons)


def build_cancel_confirm_keyboard(
    slot_id: int,
    *,
    page: int = 0,
    token_prefix: str | None = None,
) -> InlineKeyboardMarkup:
    confirm_data = (
        f"{MY_BOOKING_CANCEL_CONFIRM_PREFIX}{slot_id}:{token_prefix}"
        if token_prefix is not None
        else f"{MY_BOOKING_CANCEL_CONFIRM_PREFIX}{slot_id}"
    )
    back_data = f"{MY_BOOKING_BACK}:{page}" if page > 0 else MY_BOOKING_BACK
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Confirm cancellation",
                    callback_data=confirm_data,
                )
            ],
            [
                InlineKeyboardButton(
                    text="Back",
                    callback_data=back_data,
                )
            ],
        ]
    )


def _extract_message_id(sent: object) -> int | None:
    msg_id = getattr(sent, "message_id", None)
    return msg_id if isinstance(msg_id, int) else None


def _get_message_user_key(message: Message) -> int:
    if message.from_user is not None:
        return message.from_user.id
    return message.chat.id


def _get_callback_user_key(callback: CallbackQuery, message: Message) -> int:
    if callback.from_user is not None:
        return callback.from_user.id
    return message.chat.id


def _find_button_text(message: Message, callback_data: str) -> str | None:
    markup = message.reply_markup
    if markup is None:
        return None
    for row in markup.inline_keyboard:
        for button in row:
            if button.callback_data == callback_data:
                return button.text
    return None


async def _safe_edit_text(
    message: Message,
    text: str,
    *,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    try:
        await message.edit_text(text, reply_markup=reply_markup)
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            raise


def build_doctors_keyboard(
    doctors: list[Doctor],
    *,
    page: int = 0,
    has_next: bool = False,
) -> InlineKeyboardMarkup:
    current_page = max(0, page)
    buttons = [
        [
            InlineKeyboardButton(
                text=f"{doctor.name} — {doctor.specialty}",
                callback_data=f"{DOCTOR_PREFIX}{doctor.doctor_id}",
            )
        ]
        for doctor in doctors[:DOCTORS_PER_PAGE]
    ]

    nav_row: list[InlineKeyboardButton] = []
    if current_page > 0:
        nav_row.append(
            InlineKeyboardButton(
                text="Previous",
                callback_data=f"{DOCTORS_PAGE_PREFIX}{current_page - 1}",
            )
        )
    if has_next:
        nav_row.append(
            InlineKeyboardButton(
                text="Next",
                callback_data=f"{DOCTORS_PAGE_PREFIX}{current_page + 1}",
            )
        )
    if nav_row:
        buttons.append(nav_row)

    return InlineKeyboardMarkup(inline_keyboard=buttons)


def build_services_keyboard(services: list[Service]) -> InlineKeyboardMarkup:
    buttons = [
        [
            InlineKeyboardButton(
                text=f"{service.name} — {service.duration_minutes} min, {service.price}",
                callback_data=f"{SERVICE_PREFIX}{service.service_id}",
            )
        ]
        for service in services
    ]
    buttons.append(
        [
            InlineKeyboardButton(text="Back", callback_data=ACTION_BACK),
            InlineKeyboardButton(text="Cancel", callback_data=ACTION_CANCEL),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def build_slots_keyboard(
    slots: list[Slot],
    *,
    page: int = 0,
    has_next: bool = False,
) -> InlineKeyboardMarkup:
    current_page = max(0, page)
    buttons = [
        [
            InlineKeyboardButton(
                text=format_slot_label(slot),
                callback_data=f"{SLOT_PREFIX}{slot.slot_id}",
            )
        ]
        for slot in slots[:SLOTS_PER_PAGE]
    ]

    nav_row: list[InlineKeyboardButton] = []
    if current_page > 0:
        nav_row.append(
            InlineKeyboardButton(
                text="Previous",
                callback_data=f"{SLOTS_PAGE_PREFIX}{current_page - 1}",
            )
        )
    if has_next:
        nav_row.append(
            InlineKeyboardButton(
                text="Next",
                callback_data=f"{SLOTS_PAGE_PREFIX}{current_page + 1}",
            )
        )
    if nav_row:
        buttons.append(nav_row)

    buttons.append(
        [
            InlineKeyboardButton(text="Back", callback_data=ACTION_BACK),
            InlineKeyboardButton(text="Cancel", callback_data=ACTION_CANCEL),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def build_back_cancel_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="Back", callback_data=ACTION_BACK),
                InlineKeyboardButton(text="Cancel", callback_data=ACTION_CANCEL),
            ]
        ]
    )


def build_retry_back_cancel_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Retry",
                    callback_data=f"{SLOTS_PAGE_PREFIX}0",
                )
            ],
            [
                InlineKeyboardButton(text="Back", callback_data=ACTION_BACK),
                InlineKeyboardButton(text="Cancel", callback_data=ACTION_CANCEL),
            ],
        ]
    )


def build_confirm_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Confirm booking",
                    callback_data=ACTION_CONFIRM,
                )
            ],
            [
                InlineKeyboardButton(text="Back", callback_data=ACTION_BACK),
                InlineKeyboardButton(text="Cancel", callback_data=ACTION_CANCEL),
            ],
        ]
    )


def build_share_contact_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [
                KeyboardButton(
                    text=SHARE_CONTACT_BUTTON_TEXT,
                    request_contact=True,
                )
            ]
        ],
        resize_keyboard=True,
        one_time_keyboard=True,
    )


async def _render_slots_page(
    message: Message,
    api_client: BookingApiClient,
    state: FSMContext,
    *,
    doctor_id: int,
    doctor_label: str,
    service_label: str,
    page: int = 0,
    header_notice: str | None = None,
    replace_on_error: bool = False,
    nav_tracker: PageNavigationTracker | None = None,
    message_key: tuple[int, int] | None = None,
    request_token: int | None = None,
) -> None:
    def _is_still_latest() -> bool:
        if nav_tracker is None or message_key is None or request_token is None:
            return True
        return nav_tracker.is_latest(message_key, request_token)

    prefix = f"{header_notice}\n\n" if header_notice else ""
    context_lines = f"Doctor: {doctor_label}\nService: {service_label}"

    try:
        items = await api_client.get_doctor_slots_page(
            doctor_id,
            limit=SLOTS_PER_PAGE + 1,
            offset=page * SLOTS_PER_PAGE,
        )
        if not items and page > 0:
            page = 0
            items = await api_client.get_doctor_slots_page(
                doctor_id,
                limit=SLOTS_PER_PAGE + 1,
                offset=0,
            )
    except ApiClientError:
        if not _is_still_latest():
            return
        if replace_on_error:
            await state.update_data(
                flow_message_id=message.message_id,
                visible_slot_ids=[],
                confirm_message_id=None,
            )
            await _safe_edit_text(
                message,
                f"{prefix}{context_lines}\n\n"
                "Could not load available time slots right now. "
                "Press Retry to try again.",
                reply_markup=build_retry_back_cancel_keyboard(),
            )
        else:
            await message.answer(UNAVAILABLE_TEXT)
        return

    if not _is_still_latest():
        return

    await state.set_state(BookingStates.choosing_slot)

    if not items:
        await state.update_data(
            flow_message_id=message.message_id,
            visible_slot_ids=[],
            confirm_message_id=None,
        )
        await _safe_edit_text(
            message,
            f"{prefix}{context_lines}\n\n"
            "There are no available slots for this doctor right now.",
            reply_markup=build_back_cancel_keyboard(),
        )
        return

    visible_slots = items[:SLOTS_PER_PAGE]
    await state.update_data(
        flow_message_id=message.message_id,
        visible_slot_ids=[slot.slot_id for slot in visible_slots],
        confirm_message_id=None,
    )
    has_next = len(items) > SLOTS_PER_PAGE
    await _safe_edit_text(
        message,
        f"{prefix}{context_lines}\n\nPlease choose an available time slot:",
        reply_markup=build_slots_keyboard(
            visible_slots,
            page=page,
            has_next=has_next,
        ),
    )


async def cmd_start(
    message: Message,
    api_client: BookingApiClient,
    state: FSMContext,
    *,
    nav_tracker: PageNavigationTracker | None = None,
    in_flight_bookings: set[int] | None = None,
    user_locks: UserLockManager | None = None,
) -> None:
    user_key = _get_message_user_key(message)

    async def _run_start() -> None:
        if in_flight_bookings is not None and user_key in in_flight_bookings:
            await message.answer(BOOKING_IN_PROGRESS_TEXT)
            return

        if nav_tracker is not None:
            nav_tracker.invalidate_chat(message.chat.id)
        await state.clear()
        try:
            await message.answer(
                "Starting a new booking.",
                reply_markup=ReplyKeyboardRemove(),
            )
        except TelegramAPIError:
            pass
        try:
            items = await api_client.get_doctors_page(
                limit=DOCTORS_PER_PAGE + 1,
                offset=0,
            )
        except ApiClientError:
            await message.answer(UNAVAILABLE_TEXT)
            return

        if not items:
            await message.answer(
                "Welcome! There are currently no doctors available for booking."
            )
            return

        has_next = len(items) > DOCTORS_PER_PAGE
        sent = await message.answer(
            "Welcome to the clinic booking bot! Please choose a doctor:",
            reply_markup=build_doctors_keyboard(
                items[:DOCTORS_PER_PAGE],
                page=0,
                has_next=has_next,
            ),
        )
        await state.update_data(flow_message_id=_extract_message_id(sent))
        await state.set_state(BookingStates.choosing_doctor)

    if user_locks is not None:
        async with user_locks.lock(user_key):
            await _run_start()
    else:
        await _run_start()


async def cmd_cancel(
    message: Message,
    state: FSMContext,
    *,
    nav_tracker: PageNavigationTracker | None = None,
    in_flight_bookings: set[int] | None = None,
    user_locks: UserLockManager | None = None,
) -> None:
    user_key = _get_message_user_key(message)

    async def _run_cancel() -> None:
        if in_flight_bookings is not None and user_key in in_flight_bookings:
            await message.answer(BOOKING_IN_PROGRESS_TEXT)
            return
        if nav_tracker is not None:
            nav_tracker.invalidate_chat(message.chat.id)
        await state.clear()
        await message.answer(
            "Booking cancelled. Send /start to begin again.",
            reply_markup=ReplyKeyboardRemove(),
        )

    if user_locks is not None:
        async with user_locks.lock(user_key):
            await _run_cancel()
    else:
        await _run_cancel()


async def on_doctors_page(
    callback: CallbackQuery,
    api_client: BookingApiClient,
    state: FSMContext,
    *,
    nav_tracker: PageNavigationTracker,
    in_flight_bookings: set[int] | None = None,
) -> None:
    raw_page = (callback.data or "").removeprefix(DOCTORS_PAGE_PREFIX)
    try:
        page = max(0, int(raw_page))
    except ValueError:
        await callback.answer()
        return

    if not isinstance(callback.message, Message):
        await callback.answer()
        return

    user_key = _get_callback_user_key(callback, callback.message)
    if in_flight_bookings is not None and user_key in in_flight_bookings:
        await callback.answer(BOOKING_IN_PROGRESS_TEXT)
        return

    current_state = await state.get_state()
    data = await state.get_data()
    flow_message_id = data.get("flow_message_id")
    if (
        current_state != BookingStates.choosing_doctor.state
        or not isinstance(flow_message_id, int)
        or callback.message.message_id != flow_message_id
    ):
        await callback.answer(OUTDATED_MENU_TEXT)
        return

    message_key = (callback.message.chat.id, callback.message.message_id)
    request_token = nav_tracker.next_token(message_key)
    try:
        await callback.answer()
        if not nav_tracker.is_latest(message_key, request_token):
            return

        try:
            items = await api_client.get_doctors_page(
                limit=DOCTORS_PER_PAGE + 1,
                offset=page * DOCTORS_PER_PAGE,
            )
            if not items and page > 0:
                page = 0
                items = await api_client.get_doctors_page(
                    limit=DOCTORS_PER_PAGE + 1,
                    offset=0,
                )
        except ApiClientError:
            if not nav_tracker.is_latest(message_key, request_token):
                return
            await callback.message.answer(UNAVAILABLE_TEXT)
            return

        if not nav_tracker.is_latest(message_key, request_token):
            return

        if not items:
            await _safe_edit_text(
                callback.message,
                "There are currently no doctors available for booking.",
            )
            return

        has_next = len(items) > DOCTORS_PER_PAGE
        try:
            await callback.message.edit_reply_markup(
                reply_markup=build_doctors_keyboard(
                    items[:DOCTORS_PER_PAGE],
                    page=page,
                    has_next=has_next,
                )
            )
        except TelegramBadRequest as exc:
            if "message is not modified" not in str(exc).lower():
                raise
    finally:
        nav_tracker.release(message_key, request_token)


async def on_doctor_selected(
    callback: CallbackQuery,
    api_client: BookingApiClient,
    state: FSMContext,
    *,
    nav_tracker: PageNavigationTracker,
    in_flight_bookings: set[int] | None = None,
) -> None:
    raw_id = (callback.data or "").removeprefix(DOCTOR_PREFIX)
    try:
        doctor_id = int(raw_id)
    except ValueError:
        await callback.answer()
        return

    if doctor_id < 1 or not isinstance(callback.message, Message):
        await callback.answer()
        return

    user_key = _get_callback_user_key(callback, callback.message)
    if in_flight_bookings is not None and user_key in in_flight_bookings:
        await callback.answer(BOOKING_IN_PROGRESS_TEXT)
        return

    current_state = await state.get_state()
    data = await state.get_data()
    flow_message_id = data.get("flow_message_id")
    if (
        current_state != BookingStates.choosing_doctor.state
        or not isinstance(flow_message_id, int)
        or callback.message.message_id != flow_message_id
    ):
        await callback.answer(OUTDATED_MENU_TEXT)
        return

    message_key = (callback.message.chat.id, callback.message.message_id)
    request_token = nav_tracker.next_token(message_key)
    try:
        await callback.answer()
        if not nav_tracker.is_latest(message_key, request_token):
            return

        doctor_label = (
            _find_button_text(callback.message, callback.data or "")
            or f"Doctor #{doctor_id}"
        )

        try:
            services = await api_client.get_doctor_services(doctor_id)
        except ApiClientError:
            if not nav_tracker.is_latest(message_key, request_token):
                return
            await callback.message.answer(UNAVAILABLE_TEXT)
            return

        if not nav_tracker.is_latest(message_key, request_token):
            return

        await state.update_data(
            flow_message_id=callback.message.message_id,
            doctor_id=doctor_id,
            doctor_label=doctor_label,
            service_id=None,
            service_label=None,
            service_auto_selected=False,
            slot_id=None,
            slot_label=None,
            visible_slot_ids=[],
            confirm_message_id=None,
        )

        if not services:
            await state.set_state(BookingStates.choosing_service)
            await _safe_edit_text(
                callback.message,
                f"Doctor: {doctor_label}\n\n"
                "There are currently no services available for this doctor.",
                reply_markup=build_back_cancel_keyboard(),
            )
            return

        if len(services) == 1:
            service = services[0]
            service_label = (
                f"{service.name} — {service.duration_minutes} min, {service.price}"
            )
            await state.update_data(
                service_id=service.service_id,
                service_label=service_label,
                service_auto_selected=True,
            )
            await _render_slots_page(
                callback.message,
                api_client,
                state,
                doctor_id=doctor_id,
                doctor_label=doctor_label,
                service_label=service_label,
                page=0,
                nav_tracker=nav_tracker,
                message_key=message_key,
                request_token=request_token,
            )
            return

        await state.set_state(BookingStates.choosing_service)
        await _safe_edit_text(
            callback.message,
            f"Doctor: {doctor_label}\n\nPlease choose a service:",
            reply_markup=build_services_keyboard(services),
        )
    finally:
        nav_tracker.release(message_key, request_token)


async def on_service_selected(
    callback: CallbackQuery,
    api_client: BookingApiClient,
    state: FSMContext,
    *,
    nav_tracker: PageNavigationTracker,
    in_flight_bookings: set[int] | None = None,
) -> None:
    raw_id = (callback.data or "").removeprefix(SERVICE_PREFIX)
    try:
        service_id = int(raw_id)
    except ValueError:
        await callback.answer()
        return

    if service_id < 1 or not isinstance(callback.message, Message):
        await callback.answer()
        return

    user_key = _get_callback_user_key(callback, callback.message)
    if in_flight_bookings is not None and user_key in in_flight_bookings:
        await callback.answer(BOOKING_IN_PROGRESS_TEXT)
        return

    if await state.get_state() != BookingStates.choosing_service.state:
        await callback.answer(OUTDATED_MENU_TEXT)
        return

    data = await state.get_data()
    flow_message_id = data.get("flow_message_id")
    if (
        isinstance(flow_message_id, int)
        and callback.message.message_id != flow_message_id
    ):
        await callback.answer(OUTDATED_MENU_TEXT)
        return

    message_key = (callback.message.chat.id, callback.message.message_id)
    request_token = nav_tracker.next_token(message_key)
    try:
        await callback.answer()
        if not nav_tracker.is_latest(message_key, request_token):
            return

        doctor_id = data.get("doctor_id")
        doctor_label = data.get("doctor_label") or f"Doctor #{doctor_id}"
        if not isinstance(doctor_id, int):
            await _safe_edit_text(callback.message, SESSION_EXPIRED_TEXT)
            await state.clear()
            return

        service_label = (
            _find_button_text(callback.message, callback.data or "")
            or f"Service #{service_id}"
        )
        await state.update_data(
            flow_message_id=callback.message.message_id,
            service_id=service_id,
            service_label=service_label,
            service_auto_selected=False,
            slot_id=None,
            slot_label=None,
            visible_slot_ids=[],
            confirm_message_id=None,
        )
        await _render_slots_page(
            callback.message,
            api_client,
            state,
            doctor_id=doctor_id,
            doctor_label=doctor_label,
            service_label=service_label,
            page=0,
            nav_tracker=nav_tracker,
            message_key=message_key,
            request_token=request_token,
        )
    finally:
        nav_tracker.release(message_key, request_token)


async def on_slots_page(
    callback: CallbackQuery,
    api_client: BookingApiClient,
    state: FSMContext,
    *,
    nav_tracker: PageNavigationTracker,
    in_flight_bookings: set[int] | None = None,
) -> None:
    raw_page = (callback.data or "").removeprefix(SLOTS_PAGE_PREFIX)
    try:
        page = max(0, int(raw_page))
    except ValueError:
        await callback.answer()
        return

    if not isinstance(callback.message, Message):
        await callback.answer()
        return

    user_key = _get_callback_user_key(callback, callback.message)
    if in_flight_bookings is not None and user_key in in_flight_bookings:
        await callback.answer(BOOKING_IN_PROGRESS_TEXT)
        return

    if await state.get_state() != BookingStates.choosing_slot.state:
        await callback.answer(OUTDATED_MENU_TEXT)
        return

    data = await state.get_data()
    flow_message_id = data.get("flow_message_id")
    if (
        isinstance(flow_message_id, int)
        and callback.message.message_id != flow_message_id
    ):
        await callback.answer(OUTDATED_MENU_TEXT)
        return

    message_key = (callback.message.chat.id, callback.message.message_id)
    request_token = nav_tracker.next_token(message_key)
    try:
        await callback.answer()
        if not nav_tracker.is_latest(message_key, request_token):
            return

        doctor_id = data.get("doctor_id")
        doctor_label = data.get("doctor_label") or f"Doctor #{doctor_id}"
        service_label = data.get("service_label") or "Selected service"
        if not isinstance(doctor_id, int):
            await _safe_edit_text(callback.message, SESSION_EXPIRED_TEXT)
            await state.clear()
            return

        await _render_slots_page(
            callback.message,
            api_client,
            state,
            doctor_id=doctor_id,
            doctor_label=doctor_label,
            service_label=service_label,
            page=page,
            nav_tracker=nav_tracker,
            message_key=message_key,
            request_token=request_token,
        )
    finally:
        nav_tracker.release(message_key, request_token)


async def on_slot_selected(
    callback: CallbackQuery,
    state: FSMContext,
    *,
    nav_tracker: PageNavigationTracker | None = None,
    in_flight_bookings: set[int] | None = None,
) -> None:
    raw_id = (callback.data or "").removeprefix(SLOT_PREFIX)
    try:
        slot_id = int(raw_id)
    except ValueError:
        await callback.answer()
        return

    if slot_id < 1 or not isinstance(callback.message, Message):
        await callback.answer()
        return

    user_key = _get_callback_user_key(callback, callback.message)
    if in_flight_bookings is not None and user_key in in_flight_bookings:
        await callback.answer(BOOKING_IN_PROGRESS_TEXT)
        return

    current_state = await state.get_state()
    if current_state != BookingStates.choosing_slot.state:
        await callback.answer(OUTDATED_MENU_TEXT)
        return

    data = await state.get_data()
    flow_message_id = data.get("flow_message_id")
    if (
        isinstance(flow_message_id, int)
        and callback.message.message_id != flow_message_id
    ):
        await callback.answer(OUTDATED_MENU_TEXT)
        return

    visible_slot_ids = data.get("visible_slot_ids")
    if not isinstance(visible_slot_ids, list) or slot_id not in visible_slot_ids:
        await callback.answer(OUTDATED_MENU_TEXT)
        return

    if nav_tracker is not None:
        nav_tracker.invalidate_chat(callback.message.chat.id)

    await callback.answer()

    if not isinstance(data.get("doctor_id"), int) or not isinstance(
        data.get("service_id"), int
    ):
        await _safe_edit_text(callback.message, SESSION_EXPIRED_TEXT)
        await state.clear()
        return

    slot_label = (
        _find_button_text(callback.message, callback.data or "") or f"Slot #{slot_id}"
    )
    await state.update_data(
        slot_id=slot_id,
        slot_label=slot_label,
        flow_message_id=callback.message.message_id,
        visible_slot_ids=[],
        confirm_message_id=None,
    )
    await state.set_state(BookingStates.entering_name)
    await _safe_edit_text(
        callback.message,
        f"Selected time: {slot_label}\n\nPlease enter your full name:",
        reply_markup=build_back_cancel_keyboard(),
    )


async def on_name_entered(
    message: Message,
    state: FSMContext,
    *,
    user_locks: UserLockManager | None = None,
) -> None:
    user_key = _get_message_user_key(message)

    async def _run() -> None:
        if await state.get_state() != BookingStates.entering_name.state:
            return
        cleaned_name = validate_patient_name(message.text or "")
        if cleaned_name is None:
            sent = await message.answer(
                "Please enter a valid name (2-100 characters, letters, spaces, "
                "and hyphens only).",
                reply_markup=build_back_cancel_keyboard(),
            )
            await state.update_data(flow_message_id=_extract_message_id(sent))
            return

        sent = await message.answer(
            "Please enter your phone number in international format "
            "(e.g., +905551234567):",
            reply_markup=build_back_cancel_keyboard(),
        )
        await state.update_data(
            patient_name=cleaned_name,
            flow_message_id=_extract_message_id(sent),
            confirm_message_id=None,
        )
        await state.set_state(BookingStates.entering_phone)
        try:
            await message.answer(
                SHARE_CONTACT_PROMPT_TEXT,
                reply_markup=build_share_contact_keyboard(),
            )
        except TelegramAPIError:
            pass

    if user_locks is not None:
        async with user_locks.lock(user_key):
            await _run()
    else:
        await _run()


async def _proceed_with_phone(
    message: Message,
    state: FSMContext,
    normalized_phone: str,
) -> None:
    data = await state.get_data()
    snapshot = {
        "doctor_id": data.get("doctor_id"),
        "doctor_label": data.get("doctor_label", "N/A"),
        "service_id": data.get("service_id"),
        "service_label": data.get("service_label", "N/A"),
        "slot_id": data.get("slot_id"),
        "slot_label": data.get("slot_label", "N/A"),
        "patient_name": data.get("patient_name"),
        "telephone": normalized_phone,
    }
    summary = (
        "Please review your appointment details:\n\n"
        f"Doctor: {snapshot['doctor_label']}\n"
        f"Service: {snapshot['service_label']}\n"
        f"Time: {snapshot['slot_label']}\n"
        f"Patient: {snapshot['patient_name'] or 'N/A'}\n"
        f"Phone: {normalized_phone}"
    )
    sent = await message.answer(summary, reply_markup=build_confirm_keyboard())
    sent_id = _extract_message_id(sent)
    await state.update_data(
        telephone=normalized_phone,
        flow_message_id=sent_id,
        confirm_message_id=sent_id,
        confirm_snapshot=snapshot,
    )
    await state.set_state(BookingStates.confirming)
    try:
        await message.answer(
            f"{PHONE_RECEIVED_TEXT} ({normalized_phone})",
            reply_markup=ReplyKeyboardRemove(),
        )
    except TelegramAPIError:
        pass


async def on_contact_entered(
    message: Message,
    state: FSMContext,
    *,
    user_locks: UserLockManager | None = None,
) -> None:
    user_key = _get_message_user_key(message)

    async def _run() -> None:
        if await state.get_state() != BookingStates.entering_phone.state:
            return

        contact = message.contact
        if (
            contact is None
            or contact.user_id is None
            or message.from_user is None
            or contact.user_id != message.from_user.id
        ):
            await message.answer(
                "You can only share your own phone number. "
                "Please tap the button below to share your own contact or enter "
                "your phone number manually in international E.164 format "
                "(e.g., +905551234567).",
                reply_markup=build_share_contact_keyboard(),
            )
            return

        raw_phone = contact.phone_number.strip()
        if raw_phone and raw_phone[0].isdigit():
            raw_phone = f"+{raw_phone}"

        normalized_phone = normalize_telephone(raw_phone)
        if normalized_phone is None:
            await message.answer(
                "The shared phone number could not be validated. "
                "Please enter a valid phone number in international E.164 format "
                "(e.g., +905551234567).",
                reply_markup=build_share_contact_keyboard(),
            )
            return

        await _proceed_with_phone(message, state, normalized_phone)

    if user_locks is not None:
        async with user_locks.lock(user_key):
            await _run()
    else:
        await _run()


async def on_phone_entered(
    message: Message,
    state: FSMContext,
    *,
    user_locks: UserLockManager | None = None,
) -> None:
    user_key = _get_message_user_key(message)

    async def _run() -> None:
        if await state.get_state() != BookingStates.entering_phone.state:
            return
        normalized_phone = normalize_telephone(message.text or "")
        if normalized_phone is None:
            sent = await message.answer(
                "Please enter a valid phone number in international E.164 format "
                "(e.g., +905551234567).",
                reply_markup=build_back_cancel_keyboard(),
            )
            await state.update_data(flow_message_id=_extract_message_id(sent))
            return

        await _proceed_with_phone(message, state, normalized_phone)

    if user_locks is not None:
        async with user_locks.lock(user_key):
            await _run()
    else:
        await _run()


async def on_booking_confirm(
    callback: CallbackQuery,
    api_client: BookingApiClient,
    state: FSMContext,
    *,
    in_flight_bookings: set[int],
    user_locks: UserLockManager | None = None,
) -> None:
    if not isinstance(callback.message, Message):
        await callback.answer()
        return

    user_key = _get_callback_user_key(callback, callback.message)
    if user_key in in_flight_bookings:
        await callback.answer(BOOKING_IN_PROGRESS_TEXT)
        return

    async def _claim_submission() -> tuple[str | None, dict[str, object]]:
        if user_key in in_flight_bookings:
            return ("in_flight", {})
        current_state = await state.get_state()
        current_data = await state.get_data()
        confirm_message_id = current_data.get("confirm_message_id")
        if (
            current_state != BookingStates.confirming.state
            or not isinstance(confirm_message_id, int)
            or callback.message.message_id != confirm_message_id
        ):
            return ("outdated", {})
        in_flight_bookings.add(user_key)
        return (None, current_data)

    if user_locks is not None:
        async with user_locks.lock(user_key):
            reject_reason, data = await _claim_submission()
    else:
        reject_reason, data = await _claim_submission()

    if reject_reason == "in_flight":
        await callback.answer(BOOKING_IN_PROGRESS_TEXT)
        return
    if reject_reason == "outdated":
        await callback.answer(OUTDATED_MENU_TEXT)
        return

    try:
        await callback.answer()

        snapshot = data.get("confirm_snapshot")
        source = snapshot if isinstance(snapshot, dict) else data

        doctor_id = source.get("doctor_id")
        service_id = source.get("service_id")
        slot_id = source.get("slot_id")
        patient_name = source.get("patient_name")
        telephone = source.get("telephone")

        if (
            not isinstance(doctor_id, int)
            or not isinstance(service_id, int)
            or not isinstance(slot_id, int)
            or not isinstance(patient_name, str)
            or not isinstance(telephone, str)
        ):
            await _safe_edit_text(callback.message, SESSION_EXPIRED_TEXT)
            await state.clear()
            return

        telegram_id = (
            str(callback.from_user.id) if callback.from_user is not None else None
        )
        payload = BookingRequest(
            slot_id=slot_id,
            service_id=service_id,
            patient_name=patient_name,
            telephone=telephone,
            telegram_id=telegram_id,
        )

        try:
            booking = await api_client.create_booking(payload)
        except BookingConflictError as exc:
            if exc.error_code == "patient_telegram_conflict":

                async def _recover_telegram_conflict() -> None:
                    await state.update_data(
                        confirm_message_id=None,
                        flow_message_id=callback.message.message_id,
                    )
                    await state.set_state(BookingStates.entering_phone)
                    try:
                        await _safe_edit_text(
                            callback.message,
                            "This Telegram account is already linked to another phone "
                            "number. Please enter your registered phone number "
                            "or cancel:",
                            reply_markup=build_back_cancel_keyboard(),
                        )
                    finally:
                        try:
                            await callback.message.answer(
                                SHARE_CONTACT_PROMPT_TEXT,
                                reply_markup=build_share_contact_keyboard(),
                            )
                        except TelegramAPIError:
                            pass

                if user_locks is not None:
                    async with user_locks.lock(user_key):
                        await _recover_telegram_conflict()
                else:
                    await _recover_telegram_conflict()
                return

            await state.update_data(
                slot_id=None,
                slot_label=None,
                confirm_message_id=None,
                visible_slot_ids=[],
                flow_message_id=callback.message.message_id,
            )
            await state.set_state(BookingStates.choosing_slot)
            await _render_slots_page(
                callback.message,
                api_client,
                state,
                doctor_id=doctor_id,
                doctor_label=str(data.get("doctor_label") or f"Doctor #{doctor_id}"),
                service_label=str(
                    data.get("service_label") or f"Service #{service_id}"
                ),
                page=0,
                header_notice="Sorry, that time slot was just taken. "
                "Please choose another one.",
                replace_on_error=True,
            )
            return
        except BookingValidationError as exc:
            await state.update_data(
                slot_id=None,
                slot_label=None,
                confirm_message_id=None,
                visible_slot_ids=[],
                flow_message_id=callback.message.message_id,
            )
            await state.set_state(BookingStates.choosing_slot)
            notice_map = {
                "slot_in_past": (
                    "That time slot has already passed. Please choose another one."
                ),
                "service_too_long": (
                    "The selected service does not fit into that time slot. "
                    "Please choose another one."
                ),
                "slot_not_found": (
                    "That time slot is no longer available. Please choose another one."
                ),
            }
            notice = notice_map.get(
                exc.error_code or "",
                "That time slot cannot be booked. Please choose another one.",
            )
            await _render_slots_page(
                callback.message,
                api_client,
                state,
                doctor_id=doctor_id,
                doctor_label=str(data.get("doctor_label") or f"Doctor #{doctor_id}"),
                service_label=str(
                    data.get("service_label") or f"Service #{service_id}"
                ),
                page=0,
                header_notice=notice,
                replace_on_error=True,
            )
            return
        except ApiClientError:
            await callback.message.answer(UNAVAILABLE_TEXT)
            return

        time_label = format_slot_label(
            Slot(
                slot_id=booking.slot_id,
                doctor_id=booking.doctor_id,
                room_number=booking.room_number,
                start_time=booking.start_time,
                end_time=booking.end_time,
                status=booking.status,
            )
        )
        confirmation_text = (
            "Your appointment is confirmed!\n\n"
            f"Doctor: {booking.doctor.name} ({booking.doctor.specialty})\n"
            f"Service: {booking.service.name} ({booking.service.price})\n"
            f"Time: {time_label}\n"
            f"Room: {booking.room_number}\n"
            f"Patient: {booking.patient.name}\n"
            f"Phone: {booking.patient.telephone}"
        )
        await state.clear()
        try:
            await _safe_edit_text(
                callback.message, confirmation_text, reply_markup=None
            )
        except TelegramBadRequest:
            await callback.message.answer(
                confirmation_text,
                reply_markup=ReplyKeyboardRemove(),
            )
        else:
            try:
                await callback.message.answer(
                    "Your appointment is confirmed!",
                    reply_markup=ReplyKeyboardRemove(),
                )
            except TelegramAPIError:
                pass
    finally:
        in_flight_bookings.discard(user_key)


async def on_booking_cancel(
    callback: CallbackQuery,
    state: FSMContext,
    *,
    nav_tracker: PageNavigationTracker | None = None,
    in_flight_bookings: set[int] | None = None,
    user_locks: UserLockManager | None = None,
) -> None:
    if not isinstance(callback.message, Message):
        await callback.answer()
        return

    user_key = _get_callback_user_key(callback, callback.message)
    if in_flight_bookings is not None and user_key in in_flight_bookings:
        await callback.answer(BOOKING_IN_PROGRESS_TEXT)
        return

    await callback.answer()

    async def _run_cancel() -> None:
        if in_flight_bookings is not None and user_key in in_flight_bookings:
            return
        current_state = await state.get_state()
        if current_state is None:
            return
        data = await state.get_data()
        expected_msg_id = data.get("flow_message_id")
        if current_state == BookingStates.confirming.state:
            confirm_msg_id = data.get("confirm_message_id")
            if isinstance(confirm_msg_id, int):
                expected_msg_id = confirm_msg_id
        if (
            isinstance(expected_msg_id, int)
            and callback.message.message_id != expected_msg_id
        ):
            return
        if nav_tracker is not None:
            nav_tracker.invalidate_chat(callback.message.chat.id)
        await state.clear()
        try:
            await _safe_edit_text(
                callback.message,
                "Booking cancelled. Send /start to begin again.",
                reply_markup=None,
            )
        finally:
            try:
                await callback.message.answer(
                    "Booking cancelled.",
                    reply_markup=ReplyKeyboardRemove(),
                )
            except TelegramAPIError:
                pass

    if user_locks is not None:
        async with user_locks.lock(user_key):
            await _run_cancel()
    else:
        await _run_cancel()


async def on_booking_back(
    callback: CallbackQuery,
    api_client: BookingApiClient,
    state: FSMContext,
    *,
    nav_tracker: PageNavigationTracker,
    in_flight_bookings: set[int] | None = None,
    user_locks: UserLockManager | None = None,
) -> None:
    if not isinstance(callback.message, Message):
        await callback.answer()
        return

    user_key = _get_callback_user_key(callback, callback.message)
    if in_flight_bookings is not None and user_key in in_flight_bookings:
        await callback.answer(BOOKING_IN_PROGRESS_TEXT)
        return

    data = await state.get_data()
    flow_message_id = data.get("flow_message_id")
    if (
        isinstance(flow_message_id, int)
        and callback.message.message_id != flow_message_id
    ):
        await callback.answer(OUTDATED_MENU_TEXT)
        return

    initial_state = await state.get_state()
    if initial_state is None:
        await callback.answer(OUTDATED_MENU_TEXT)
        return

    message_key = (callback.message.chat.id, callback.message.message_id)
    request_token = nav_tracker.next_token(message_key)
    try:
        await callback.answer()
        if not nav_tracker.is_latest(message_key, request_token):
            return
        if in_flight_bookings is not None and user_key in in_flight_bookings:
            return

        current_state = await state.get_state()
        if current_state is None or current_state != initial_state:
            return

        if current_state == BookingStates.confirming.state:

            async def _back_to_phone() -> None:
                if not nav_tracker.is_latest(message_key, request_token):
                    return
                if in_flight_bookings is not None and user_key in in_flight_bookings:
                    return
                if await state.get_state() != BookingStates.confirming.state:
                    return
                await state.update_data(
                    confirm_message_id=None,
                    flow_message_id=callback.message.message_id,
                )
                await state.set_state(BookingStates.entering_phone)
                try:
                    await _safe_edit_text(
                        callback.message,
                        "Please enter your phone number in international format "
                        "(e.g., +905551234567):",
                        reply_markup=build_back_cancel_keyboard(),
                    )
                finally:
                    try:
                        await callback.message.answer(
                            SHARE_CONTACT_PROMPT_TEXT,
                            reply_markup=build_share_contact_keyboard(),
                        )
                    except TelegramAPIError:
                        pass

            if user_locks is not None:
                async with user_locks.lock(user_key):
                    await _back_to_phone()
            else:
                await _back_to_phone()
            return

        if current_state == BookingStates.entering_phone.state:

            async def _back_to_name() -> None:
                if not nav_tracker.is_latest(message_key, request_token):
                    return
                if in_flight_bookings is not None and user_key in in_flight_bookings:
                    return
                if await state.get_state() != BookingStates.entering_phone.state:
                    return
                await state.update_data(
                    confirm_message_id=None,
                    flow_message_id=callback.message.message_id,
                )
                await state.set_state(BookingStates.entering_name)
                try:
                    await _safe_edit_text(
                        callback.message,
                        "Please enter your full name:",
                        reply_markup=build_back_cancel_keyboard(),
                    )
                finally:
                    try:
                        await callback.message.answer(
                            "Returning to name entry.",
                            reply_markup=ReplyKeyboardRemove(),
                        )
                    except TelegramAPIError:
                        pass

            if user_locks is not None:
                async with user_locks.lock(user_key):
                    await _back_to_name()
            else:
                await _back_to_name()
            return

        if current_state == BookingStates.entering_name.state:
            doctor_id = data.get("doctor_id")
            if isinstance(doctor_id, int):
                await state.update_data(
                    slot_id=None,
                    slot_label=None,
                    confirm_message_id=None,
                    visible_slot_ids=[],
                    flow_message_id=callback.message.message_id,
                )
                await state.set_state(BookingStates.choosing_slot)
                await _render_slots_page(
                    callback.message,
                    api_client,
                    state,
                    doctor_id=doctor_id,
                    doctor_label=data.get("doctor_label") or f"Doctor #{doctor_id}",
                    service_label=data.get("service_label") or "Selected service",
                    page=0,
                    replace_on_error=True,
                    nav_tracker=nav_tracker,
                    message_key=message_key,
                    request_token=request_token,
                )
                return

        if current_state == BookingStates.choosing_slot.state and not data.get(
            "service_auto_selected"
        ):
            doctor_id = data.get("doctor_id")
            doctor_label = data.get("doctor_label") or f"Doctor #{doctor_id}"
            if isinstance(doctor_id, int):
                try:
                    services = await api_client.get_doctor_services(doctor_id)
                except ApiClientError:
                    if not nav_tracker.is_latest(message_key, request_token):
                        return
                    await callback.message.answer(UNAVAILABLE_TEXT)
                    return

                if not nav_tracker.is_latest(message_key, request_token):
                    return

                if len(services) > 1:
                    await state.update_data(
                        flow_message_id=callback.message.message_id,
                        service_id=None,
                        service_label=None,
                        slot_id=None,
                        slot_label=None,
                        visible_slot_ids=[],
                        confirm_message_id=None,
                    )
                    await state.set_state(BookingStates.choosing_service)
                    await _safe_edit_text(
                        callback.message,
                        f"Doctor: {doctor_label}\n\nPlease choose a service:",
                        reply_markup=build_services_keyboard(services),
                    )
                    return

        # Default: return to doctor selection.
        try:
            items = await api_client.get_doctors_page(
                limit=DOCTORS_PER_PAGE + 1,
                offset=0,
            )
        except ApiClientError:
            if not nav_tracker.is_latest(message_key, request_token):
                return
            await callback.message.answer(UNAVAILABLE_TEXT)
            return

        if not nav_tracker.is_latest(message_key, request_token):
            return

        await state.clear()
        if not items:
            await _safe_edit_text(
                callback.message,
                "There are currently no doctors available for booking.",
                reply_markup=None,
            )
            return

        await state.set_state(BookingStates.choosing_doctor)
        await state.update_data(flow_message_id=callback.message.message_id)
        has_next = len(items) > DOCTORS_PER_PAGE
        await _safe_edit_text(
            callback.message,
            "Please choose a doctor:",
            reply_markup=build_doctors_keyboard(
                items[:DOCTORS_PER_PAGE],
                page=0,
                has_next=has_next,
            ),
        )
    finally:
        nav_tracker.release(message_key, request_token)


async def _fetch_my_bookings_page(
    api_client: BookingApiClient,
    telegram_id: str,
    *,
    page: int = 0,
) -> tuple[list[Booking], int, bool]:
    current_page = max(0, page)
    items = await api_client.get_bookings_by_telegram(
        telegram_id,
        limit=MY_BOOKINGS_PER_PAGE + 1,
        offset=current_page * MY_BOOKINGS_PER_PAGE,
    )
    if not items and current_page > 0:
        current_page = 0
        items = await api_client.get_bookings_by_telegram(
            telegram_id,
            limit=MY_BOOKINGS_PER_PAGE + 1,
            offset=0,
        )
    has_next = len(items) > MY_BOOKINGS_PER_PAGE
    return items[:MY_BOOKINGS_PER_PAGE], current_page, has_next


def _parse_cancel_prompt_data(
    raw_data: str,
) -> tuple[int, int, str | None] | None:
    payload = raw_data.removeprefix(MY_BOOKING_CANCEL_PREFIX)
    parts = payload.split(":")
    if len(parts) not in (1, 2, 3):
        return None
    try:
        slot_id = int(parts[0])
        page = max(0, int(parts[1])) if len(parts) >= 2 else 0
    except ValueError:
        return None
    if slot_id < 1:
        return None
    token_prefix = parts[2] if len(parts) == 3 and parts[2] else None
    return slot_id, page, token_prefix


def _parse_cancel_confirm_data(raw_data: str) -> tuple[int, str | None] | None:
    payload = raw_data.removeprefix(MY_BOOKING_CANCEL_CONFIRM_PREFIX)
    parts = payload.split(":")
    if len(parts) not in (1, 2):
        return None
    try:
        slot_id = int(parts[0])
    except ValueError:
        return None
    if slot_id < 1:
        return None
    token_prefix = parts[1] if len(parts) == 2 and parts[1] else None
    return slot_id, token_prefix


def _parse_my_bookings_back_page(raw_data: str) -> int:
    if raw_data == MY_BOOKING_BACK:
        return 0
    raw_page = raw_data.removeprefix(f"{MY_BOOKING_BACK}:")
    try:
        return max(0, int(raw_page))
    except ValueError:
        return 0


async def cmd_my_bookings(
    message: Message,
    api_client: BookingApiClient,
    *,
    in_flight_bookings: set[int] | None = None,
    user_locks: UserLockManager | None = None,
) -> None:
    user_key = _get_message_user_key(message)

    async def _run_my_bookings() -> None:
        if in_flight_bookings is not None and user_key in in_flight_bookings:
            await message.answer(BOOKING_IN_PROGRESS_TEXT)
            return

        try:
            bookings, page, has_next = await _fetch_my_bookings_page(
                api_client, str(user_key), page=0
            )
        except ApiClientError:
            await message.answer(UNAVAILABLE_TEXT)
            return

        if not bookings:
            await message.answer(NO_BOOKINGS_TEXT)
            return

        await message.answer(
            format_bookings_list(bookings, page=page),
            reply_markup=build_my_bookings_keyboard(
                bookings, page=page, has_next=has_next
            ),
        )

    if user_locks is not None:
        async with user_locks.lock(user_key):
            await _run_my_bookings()
    else:
        await _run_my_bookings()


async def on_my_bookings_page(
    callback: CallbackQuery,
    api_client: BookingApiClient,
    *,
    in_flight_bookings: set[int] | None = None,
    user_locks: UserLockManager | None = None,
) -> None:
    raw_page = (callback.data or "").removeprefix(MY_BOOKINGS_PAGE_PREFIX)
    try:
        requested_page = max(0, int(raw_page))
    except ValueError:
        await callback.answer()
        return

    if not isinstance(callback.message, Message):
        await callback.answer()
        return

    user_key = _get_callback_user_key(callback, callback.message)

    async def _run_page() -> None:
        if in_flight_bookings is not None and user_key in in_flight_bookings:
            await callback.answer(BOOKING_IN_PROGRESS_TEXT)
            return

        await callback.answer()
        try:
            bookings, page, has_next = await _fetch_my_bookings_page(
                api_client, str(user_key), page=requested_page
            )
        except ApiClientError:
            try:
                await _safe_edit_text(callback.message, UNAVAILABLE_TEXT)
            except TelegramAPIError:
                pass
            return

        try:
            if not bookings:
                await _safe_edit_text(callback.message, NO_BOOKINGS_TEXT)
            else:
                await _safe_edit_text(
                    callback.message,
                    format_bookings_list(bookings, page=page),
                    reply_markup=build_my_bookings_keyboard(
                        bookings, page=page, has_next=has_next
                    ),
                )
        except TelegramAPIError:
            pass

    if user_locks is not None:
        async with user_locks.lock(user_key):
            await _run_page()
    else:
        await _run_page()


async def on_my_booking_cancel_prompt(
    callback: CallbackQuery,
    *,
    in_flight_bookings: set[int] | None = None,
    user_locks: UserLockManager | None = None,
) -> None:
    parsed = _parse_cancel_prompt_data(callback.data or "")
    if parsed is None or not isinstance(callback.message, Message):
        await callback.answer()
        return

    slot_id, page, token_prefix = parsed
    user_key = _get_callback_user_key(callback, callback.message)

    async def _run_prompt() -> None:
        if in_flight_bookings is not None and user_key in in_flight_bookings:
            await callback.answer(BOOKING_IN_PROGRESS_TEXT)
            return

        await callback.answer()
        try:
            await _safe_edit_text(
                callback.message,
                f"Are you sure you want to cancel this booking (slot #{slot_id})?",
                reply_markup=build_cancel_confirm_keyboard(
                    slot_id,
                    page=page,
                    token_prefix=token_prefix,
                ),
            )
        except TelegramAPIError:
            pass

    if user_locks is not None:
        async with user_locks.lock(user_key):
            await _run_prompt()
    else:
        await _run_prompt()


async def on_my_booking_back(
    callback: CallbackQuery,
    api_client: BookingApiClient,
    *,
    in_flight_bookings: set[int] | None = None,
    user_locks: UserLockManager | None = None,
) -> None:
    if not isinstance(callback.message, Message):
        await callback.answer()
        return

    requested_page = _parse_my_bookings_back_page(callback.data or "")
    user_key = _get_callback_user_key(callback, callback.message)

    async def _run_back() -> None:
        if in_flight_bookings is not None and user_key in in_flight_bookings:
            await callback.answer(BOOKING_IN_PROGRESS_TEXT)
            return

        await callback.answer()
        try:
            bookings, page, has_next = await _fetch_my_bookings_page(
                api_client, str(user_key), page=requested_page
            )
        except ApiClientError:
            try:
                await _safe_edit_text(callback.message, UNAVAILABLE_TEXT)
            except TelegramAPIError:
                pass
            return

        try:
            if not bookings:
                await _safe_edit_text(callback.message, NO_BOOKINGS_TEXT)
            else:
                await _safe_edit_text(
                    callback.message,
                    format_bookings_list(bookings, page=page),
                    reply_markup=build_my_bookings_keyboard(
                        bookings, page=page, has_next=has_next
                    ),
                )
        except TelegramAPIError:
            pass

    if user_locks is not None:
        async with user_locks.lock(user_key):
            await _run_back()
    else:
        await _run_back()


async def on_my_booking_cancel_confirm(
    callback: CallbackQuery,
    api_client: BookingApiClient,
    *,
    in_flight_bookings: set[int] | None = None,
    user_locks: UserLockManager | None = None,
) -> None:
    parsed = _parse_cancel_confirm_data(callback.data or "")
    if parsed is None or not isinstance(callback.message, Message):
        await callback.answer()
        return

    slot_id, token_prefix = parsed
    user_key = _get_callback_user_key(callback, callback.message)

    async def _run_confirm_cancel() -> None:
        if in_flight_bookings is not None and user_key in in_flight_bookings:
            await callback.answer(BOOKING_IN_PROGRESS_TEXT)
            return

        await callback.answer()
        try:
            if token_prefix is not None:
                await api_client.cancel_booking(
                    slot_id,
                    telegram_id=str(user_key),
                    cancel_token_prefix=token_prefix,
                )
            else:
                await api_client.cancel_booking(slot_id, telegram_id=str(user_key))
        except BookingForbiddenError:
            result_text = "You can only cancel your own bookings."
        except BookingConflictError:
            result_text = "This booking has already been cancelled."
        except BookingValidationError:
            result_text = "This booking can no longer be cancelled."
        except ApiClientError:
            result_text = CANCEL_OUTCOME_UNKNOWN_TEXT
        else:
            result_text = (
                "Your booking has been cancelled. "
                "Send /my_bookings to view remaining bookings or /start to book again."
            )

        try:
            await _safe_edit_text(callback.message, result_text, reply_markup=None)
        except TelegramAPIError:
            try:
                await callback.message.answer(result_text)
            except TelegramAPIError:
                pass

    if user_locks is not None:
        async with user_locks.lock(user_key):
            await _run_confirm_cancel()
    else:
        await _run_confirm_cancel()


def build_booking_router() -> Router:
    router = Router(name="booking")
    router.message.filter(F.chat.type == "private")
    router.callback_query.filter(F.message.chat.type == "private")

    nav_tracker = PageNavigationTracker()
    in_flight_bookings: set[int] = set()
    user_locks = UserLockManager()

    router.message.register(
        partial(
            cmd_start,
            nav_tracker=nav_tracker,
            in_flight_bookings=in_flight_bookings,
            user_locks=user_locks,
        ),
        CommandStart(),
    )
    router.message.register(
        partial(
            cmd_cancel,
            nav_tracker=nav_tracker,
            in_flight_bookings=in_flight_bookings,
            user_locks=user_locks,
        ),
        Command("cancel"),
    )
    router.message.register(
        partial(
            cmd_my_bookings,
            in_flight_bookings=in_flight_bookings,
            user_locks=user_locks,
        ),
        Command("my_bookings"),
    )
    router.message.register(
        partial(on_name_entered, user_locks=user_locks),
        BookingStates.entering_name,
    )
    router.message.register(
        partial(on_contact_entered, user_locks=user_locks),
        BookingStates.entering_phone,
        F.contact,
    )
    router.message.register(
        partial(on_phone_entered, user_locks=user_locks),
        BookingStates.entering_phone,
    )

    router.callback_query.register(
        partial(
            on_doctors_page,
            nav_tracker=nav_tracker,
            in_flight_bookings=in_flight_bookings,
        ),
        F.data.startswith(DOCTORS_PAGE_PREFIX),
    )
    router.callback_query.register(
        partial(
            on_doctor_selected,
            nav_tracker=nav_tracker,
            in_flight_bookings=in_flight_bookings,
        ),
        F.data.startswith(DOCTOR_PREFIX),
    )
    router.callback_query.register(
        partial(
            on_service_selected,
            nav_tracker=nav_tracker,
            in_flight_bookings=in_flight_bookings,
        ),
        F.data.startswith(SERVICE_PREFIX),
    )
    router.callback_query.register(
        partial(
            on_slots_page,
            nav_tracker=nav_tracker,
            in_flight_bookings=in_flight_bookings,
        ),
        F.data.startswith(SLOTS_PAGE_PREFIX),
    )
    router.callback_query.register(
        partial(
            on_slot_selected,
            nav_tracker=nav_tracker,
            in_flight_bookings=in_flight_bookings,
        ),
        F.data.startswith(SLOT_PREFIX),
    )
    router.callback_query.register(
        partial(
            on_booking_confirm,
            in_flight_bookings=in_flight_bookings,
            user_locks=user_locks,
        ),
        F.data == ACTION_CONFIRM,
    )
    router.callback_query.register(
        partial(
            on_booking_back,
            nav_tracker=nav_tracker,
            in_flight_bookings=in_flight_bookings,
            user_locks=user_locks,
        ),
        F.data == ACTION_BACK,
    )
    router.callback_query.register(
        partial(
            on_booking_cancel,
            nav_tracker=nav_tracker,
            in_flight_bookings=in_flight_bookings,
            user_locks=user_locks,
        ),
        F.data == ACTION_CANCEL,
    )
    router.callback_query.register(
        partial(
            on_my_bookings_page,
            in_flight_bookings=in_flight_bookings,
            user_locks=user_locks,
        ),
        F.data.startswith(MY_BOOKINGS_PAGE_PREFIX),
    )
    router.callback_query.register(
        partial(
            on_my_booking_cancel_prompt,
            in_flight_bookings=in_flight_bookings,
            user_locks=user_locks,
        ),
        F.data.startswith(MY_BOOKING_CANCEL_PREFIX),
    )
    router.callback_query.register(
        partial(
            on_my_booking_cancel_confirm,
            in_flight_bookings=in_flight_bookings,
            user_locks=user_locks,
        ),
        F.data.startswith(MY_BOOKING_CANCEL_CONFIRM_PREFIX),
    )
    router.callback_query.register(
        partial(
            on_my_booking_back,
            in_flight_bookings=in_flight_bookings,
            user_locks=user_locks,
        ),
        (F.data == MY_BOOKING_BACK) | F.data.startswith(f"{MY_BOOKING_BACK}:"),
    )
    return router
