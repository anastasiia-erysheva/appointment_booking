import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.utils.token import TokenValidationError

from appointment_booking.bot.api_client import ApiClientError, BookingApiClient
from appointment_booking.bot.config import bot_settings
from appointment_booking.bot.handlers import build_booking_router
from appointment_booking.bot.storage import (
    create_fsm_event_isolation,
    create_fsm_storage,
)

logger = logging.getLogger(__name__)

META_CHECK_MAX_ATTEMPTS = 5
META_CHECK_BASE_DELAY_SECONDS = 1.0


async def _verify_clinic_timezone(
    api_client: BookingApiClient,
    *,
    max_attempts: int = META_CHECK_MAX_ATTEMPTS,
    base_delay_seconds: float = META_CHECK_BASE_DELAY_SECONDS,
) -> None:
    if max_attempts < 1:
        raise ValueError("max_attempts must be at least 1")

    for attempt in range(1, max_attempts + 1):
        try:
            backend_tz = await api_client.get_clinic_timezone()
            break
        except ApiClientError as exc:
            if attempt == max_attempts:
                raise
            delay = base_delay_seconds * (2 ** (attempt - 1))
            logger.warning(
                "Failed to fetch clinic timezone from backend (attempt %s/%s): %s. "
                "Retrying in %.1fs...",
                attempt,
                max_attempts,
                exc,
                delay,
            )
            await asyncio.sleep(delay)

    if backend_tz != bot_settings.CLINIC_TIMEZONE:
        raise RuntimeError(
            "CLINIC_TIMEZONE mismatch between bot and backend: "
            f"bot has {bot_settings.CLINIC_TIMEZONE!r}, "
            f"backend has {backend_tz!r}. "
            "Set identical CLINIC_TIMEZONE values in .env and .env.bot."
        )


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

    storage = create_fsm_storage()
    events_isolation = create_fsm_event_isolation(storage)
    dp = Dispatcher(storage=storage, events_isolation=events_isolation)
    dp.include_router(build_booking_router())

    try:
        async with BookingApiClient(
            base_url=bot_settings.API_BASE_URL,
            service_token=bot_settings.BOT_SERVICE_TOKEN,
        ) as api_client:
            await _verify_clinic_timezone(api_client)
            dp["api_client"] = api_client
            await dp.start_polling(bot)
    finally:
        try:
            if events_isolation is not None:
                await events_isolation.close()
        finally:
            try:
                await dp.storage.close()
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
