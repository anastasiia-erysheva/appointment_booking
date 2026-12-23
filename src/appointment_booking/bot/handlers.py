from aiogram import F, Router
from aiogram.filters import CommandStart
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from appointment_booking.bot.api_client import ApiClientError, BookingApiClient
from appointment_booking.schemas import DoctorRead

router = Router(name="booking")


def build_doctors_keyboard(doctors: list[DoctorRead]) -> InlineKeyboardMarkup:
    buttons = [
        [
            InlineKeyboardButton(
                text=f"{doctor.name} — {doctor.specialty}",
                callback_data=f"doctor:{doctor.doctor_id}",
            )
        ]
        for doctor in doctors
    ]
    return InlineKeyboardMarkup(inline_keyboard=buttons)


@router.message(CommandStart())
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
        reply_markup=build_doctors_keyboard(doctors),
    )


@router.callback_query(F.data.startswith("doctor:"))
async def on_doctor_selected(callback: CallbackQuery) -> None:
    await callback.answer()
    if callback.message is not None:
        await callback.message.answer(
            "Doctor selected! Service selection will be available in the next step."
        )
