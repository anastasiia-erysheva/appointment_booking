import asyncio
import logging

from aiogram import Bot, Dispatcher

from appointment_booking.bot.api_client import BookingApiClient
from appointment_booking.bot.handlers import router as booking_router
from appointment_booking.config import settings


async def run_bot() -> None:
    if not settings.BOT_TOKEN or not settings.BOT_TOKEN.strip():
        raise RuntimeError(
            "BOT_TOKEN is not configured. "
            "Set BOT_TOKEN in your .env file before starting the bot."
        )

    bot = Bot(token=settings.BOT_TOKEN)
    dp = Dispatcher()
    dp.include_router(booking_router)

    async with BookingApiClient(base_url=settings.API_BASE_URL) as api_client:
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
