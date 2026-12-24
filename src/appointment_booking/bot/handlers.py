import itertools
from functools import partial

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import CommandStart
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from appointment_booking.bot.api_client import ApiClientError, BookingApiClient, Doctor

DOCTORS_PER_PAGE = 10
DOCTORS_PAGE_PREFIX = "doctors_page:"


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
                callback_data=f"doctor:{doctor.doctor_id}",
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


async def cmd_start(message: Message, api_client: BookingApiClient) -> None:
    try:
        items = await api_client.get_doctors_page(
            limit=DOCTORS_PER_PAGE + 1,
            offset=0,
        )
    except ApiClientError:
        await message.answer(
            "Sorry, the clinic service is temporarily unavailable. "
            "Please try again later."
        )
        return

    if not items:
        await message.answer(
            "Welcome! There are currently no doctors available for booking."
        )
        return

    has_next = len(items) > DOCTORS_PER_PAGE
    await message.answer(
        "Welcome to the clinic booking bot! Please choose a doctor:",
        reply_markup=build_doctors_keyboard(
            items[:DOCTORS_PER_PAGE],
            page=0,
            has_next=has_next,
        ),
    )


async def on_doctors_page(
    callback: CallbackQuery,
    api_client: BookingApiClient,
    *,
    nav_tracker: PageNavigationTracker,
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
            await callback.message.answer(
                "Sorry, the clinic service is temporarily unavailable. "
                "Please try again later."
            )
            return

        if not nav_tracker.is_latest(message_key, request_token):
            return

        if not items:
            await callback.message.edit_text(
                "There are currently no doctors available for booking."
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


async def on_doctor_selected(callback: CallbackQuery) -> None:
    await callback.answer()
    if isinstance(callback.message, Message):
        await callback.message.answer(
            "Doctor selected! Service selection will be available in the next step."
        )


def build_booking_router() -> Router:
    router = Router(name="booking")
    nav_tracker = PageNavigationTracker()
    router.message.register(cmd_start, CommandStart())
    router.callback_query.register(
        partial(on_doctors_page, nav_tracker=nav_tracker),
        F.data.startswith(DOCTORS_PAGE_PREFIX),
    )
    router.callback_query.register(on_doctor_selected, F.data.startswith("doctor:"))
    return router
