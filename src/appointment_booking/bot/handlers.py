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


def build_doctors_keyboard(
    doctors: list[Doctor],
    *,
    page: int = 0,
    page_size: int = DOCTORS_PER_PAGE,
) -> InlineKeyboardMarkup:
    if page_size < 1:
        raise ValueError("page_size must be at least 1")

    total_pages = max(1, (len(doctors) + page_size - 1) // page_size)
    current_page = max(0, min(page, total_pages - 1))
    start = current_page * page_size
    page_doctors = doctors[start : start + page_size]

    buttons = [
        [
            InlineKeyboardButton(
                text=f"{doctor.name} — {doctor.specialty}",
                callback_data=f"doctor:{doctor.doctor_id}",
            )
        ]
        for doctor in page_doctors
    ]

    if total_pages > 1:
        nav_row: list[InlineKeyboardButton] = []
        if current_page > 0:
            nav_row.append(
                InlineKeyboardButton(
                    text="Previous",
                    callback_data=f"{DOCTORS_PAGE_PREFIX}{current_page - 1}",
                )
            )
        if current_page < total_pages - 1:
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
        doctors = await api_client.get_doctors()
    except ApiClientError:
        await message.answer(
            "Sorry, the clinic service is temporarily unavailable. "
            "Please try again later."
        )
        return

    if not doctors:
        await message.answer(
            "Welcome! There are currently no doctors available for booking."
        )
        return

    await message.answer(
        "Welcome to the clinic booking bot! Please choose a doctor:",
        reply_markup=build_doctors_keyboard(doctors, page=0),
    )


async def on_doctors_page(
    callback: CallbackQuery,
    api_client: BookingApiClient,
) -> None:
    raw_page = (callback.data or "").removeprefix(DOCTORS_PAGE_PREFIX)
    try:
        page = int(raw_page)
    except ValueError:
        await callback.answer()
        return

    try:
        doctors = await api_client.get_doctors()
    except ApiClientError:
        await callback.answer(
            "Clinic service is temporarily unavailable. Please try again later.",
            show_alert=True,
        )
        return

    await callback.answer()
    if not isinstance(callback.message, Message):
        return

    if not doctors:
        await callback.message.edit_text(
            "There are currently no doctors available for booking."
        )
        return

    try:
        await callback.message.edit_reply_markup(
            reply_markup=build_doctors_keyboard(doctors, page=page)
        )
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            raise


async def on_doctor_selected(callback: CallbackQuery) -> None:
    await callback.answer()
    if isinstance(callback.message, Message):
        await callback.message.answer(
            "Doctor selected! Service selection will be available in the next step."
        )


def build_booking_router() -> Router:
    router = Router(name="booking")
    router.message.register(cmd_start, CommandStart())
    router.callback_query.register(
        on_doctors_page,
        F.data.startswith(DOCTORS_PAGE_PREFIX),
    )
    router.callback_query.register(on_doctor_selected, F.data.startswith("doctor:"))
    return router
