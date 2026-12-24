import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.utils.token import TokenValidationError

from appointment_booking.bot.api_client import BookingApiClient
from appointment_booking.bot.config import bot_settings
from appointment_booking.bot.handlers import build_booking_router


async def run_bot() -> None:
    token = (bot_settings.BOT_TOKEN or "").strip()
    if not token:
        raise RuntimeError(
            "BOT_TOKEN is not configured. "
            "Set BOT_TOKEN in your .env.bot file or environment before starting the bot."
        )

    try:
        bot = Bot(token=token)
    except TokenValidationError as exc:
        raise RuntimeError(
            "BOT_TOKEN is not a valid Telegram bot token. "
            "Set BOT_TOKEN in your .env.bot file or environment before starting the bot."
        ) from exc

    dp = Dispatcher(events_isolation=SimpleEventIsolation())
    dp.include_router(build_booking_router())

    async with BookingApiClient(base_url=bot_settings.API_BASE_URL) as api_client:
        dp["api_client"] = api_client
        try:
            await dp.start_polling(bot)
        finally:
            await bot.session.close()


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    asyncio.run(run_bot())


if __name__ == "__main__":
    main()
