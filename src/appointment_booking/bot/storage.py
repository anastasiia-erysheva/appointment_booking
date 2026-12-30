from aiogram.fsm.storage.base import BaseEventIsolation, BaseStorage, DefaultKeyBuilder
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.fsm.storage.redis import RedisStorage

from appointment_booking.bot.config import bot_settings

DEFAULT_FSM_KEY_PREFIX = "appointment_booking:fsm"
DEFAULT_FSM_STATE_TTL_SECONDS = 24 * 60 * 60
DEFAULT_FSM_DATA_TTL_SECONDS = 24 * 60 * 60


def create_fsm_storage(
    redis_url: str | None = None,
    *,
    backend: str | None = None,
    key_prefix: str = DEFAULT_FSM_KEY_PREFIX,
    state_ttl: int | None = DEFAULT_FSM_STATE_TTL_SECONDS,
    data_ttl: int | None = DEFAULT_FSM_DATA_TTL_SECONDS,
) -> BaseStorage:
    selected_backend = (
        (bot_settings.FSM_STORAGE_BACKEND if backend is None else backend)
        .strip()
        .lower()
    )

    if selected_backend == "memory":
        return MemoryStorage()

    if selected_backend == "redis":
        url = (bot_settings.REDIS_URL if redis_url is None else redis_url).strip()
        if not url:
            raise ValueError("REDIS_URL must not be empty when using redis FSM storage")
        return RedisStorage.from_url(
            url,
            key_builder=DefaultKeyBuilder(prefix=key_prefix),
            state_ttl=state_ttl,
            data_ttl=data_ttl,
        )

    raise ValueError(
        f"Unsupported FSM storage backend: {selected_backend!r}. "
        "Expected 'redis' or 'memory'."
    )


def create_fsm_event_isolation(storage: BaseStorage) -> BaseEventIsolation | None:
    if isinstance(storage, RedisStorage):
        return storage.create_isolation()
    return None
