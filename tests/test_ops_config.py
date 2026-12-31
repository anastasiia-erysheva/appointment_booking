from types import SimpleNamespace
from typing import Self
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import httpx
import pytest
from aiogram.fsm.storage.base import DefaultKeyBuilder
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.fsm.storage.redis import RedisEventIsolation, RedisStorage
from httpx import AsyncClient
from pydantic import ValidationError

from appointment_booking.bot import main as bot_main
from appointment_booking.bot.api_client import ApiClientError, BookingApiClient
from appointment_booking.bot.config import BotSettings
from appointment_booking.bot.storage import (
    DEFAULT_FSM_DATA_TTL_SECONDS,
    DEFAULT_FSM_KEY_PREFIX,
    DEFAULT_FSM_STATE_TTL_SECONDS,
    create_fsm_event_isolation,
    create_fsm_storage,
)
from appointment_booking.config import Settings, settings

BASE_SETTINGS_KWARGS = {
    "DB_HOST": "localhost",
    "DB_PORT": 5432,
    "DB_USER": "postgres",
    "DB_PASS": "postgres",
    "DB_NAME": "appointment_booking",
    "ADMIN_USERNAME": "admin",
    "ADMIN_PASSWORD": "secret",
    "ADMIN_SECRET_KEY": "secret-key",
}


@pytest.mark.parametrize(
    ("raw_tz", "expected_tz"),
    [
        ("Europe/Moscow", "Europe/Moscow"),
        ("Europe/Istanbul", "Europe/Istanbul"),
        ("UTC", "UTC"),
        ("  Europe/Istanbul  ", "Europe/Istanbul"),
    ],
)
def test_settings_accepts_valid_clinic_timezone(raw_tz: str, expected_tz: str) -> None:
    cfg = Settings(_env_file=None, CLINIC_TIMEZONE=raw_tz, **BASE_SETTINGS_KWARGS)

    assert cfg.CLINIC_TIMEZONE == expected_tz
    assert cfg.clinic_tz == ZoneInfo(expected_tz)


@pytest.mark.parametrize(
    "invalid_tz",
    [
        "",
        "   ",
        "Invalid/Timezone",
        "MSK",
        "/UTC",
        "../etc/passwd",
    ],
)
def test_settings_rejects_invalid_clinic_timezone(invalid_tz: str) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, CLINIC_TIMEZONE=invalid_tz, **BASE_SETTINGS_KWARGS)


@pytest.mark.parametrize(
    ("raw_tz", "expected_tz"),
    [
        ("Europe/Moscow", "Europe/Moscow"),
        ("Europe/Istanbul", "Europe/Istanbul"),
        ("UTC", "UTC"),
        ("  UTC  ", "UTC"),
    ],
)
def test_bot_settings_accepts_valid_clinic_timezone(
    raw_tz: str, expected_tz: str
) -> None:
    cfg = BotSettings(_env_file=None, CLINIC_TIMEZONE=raw_tz)

    assert cfg.CLINIC_TIMEZONE == expected_tz
    assert cfg.clinic_tz == ZoneInfo(expected_tz)


@pytest.mark.parametrize(
    "invalid_tz",
    [
        "",
        "   ",
        "Invalid/Timezone",
        "MSK",
    ],
)
def test_bot_settings_rejects_invalid_clinic_timezone(invalid_tz: str) -> None:
    with pytest.raises(ValidationError):
        BotSettings(_env_file=None, CLINIC_TIMEZONE=invalid_tz)


def test_bot_settings_defaults_to_memory_fsm_storage_backend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FSM_STORAGE_BACKEND", raising=False)
    cfg = BotSettings(_env_file=None)

    assert cfg.FSM_STORAGE_BACKEND == "memory"


@pytest.mark.parametrize(
    ("raw_backend", "expected_backend"),
    [
        ("redis", "redis"),
        ("REDIS", "redis"),
        ("  memory  ", "memory"),
    ],
)
def test_bot_settings_normalizes_fsm_storage_backend(
    raw_backend: str, expected_backend: str
) -> None:
    cfg = BotSettings(_env_file=None, FSM_STORAGE_BACKEND=raw_backend)

    assert cfg.FSM_STORAGE_BACKEND == expected_backend


@pytest.mark.parametrize("invalid_backend", ["", "sqlite", "postgres"])
def test_bot_settings_rejects_invalid_fsm_storage_backend(
    invalid_backend: str,
) -> None:
    with pytest.raises(ValidationError):
        BotSettings(_env_file=None, FSM_STORAGE_BACKEND=invalid_backend)


async def test_create_fsm_storage_builds_redis_storage() -> None:
    storage = create_fsm_storage(
        "redis://localhost:6379/4",
        backend="redis",
    )

    try:
        assert isinstance(storage, RedisStorage)
        assert isinstance(storage.key_builder, DefaultKeyBuilder)
        assert storage.key_builder.prefix == DEFAULT_FSM_KEY_PREFIX
        assert storage.state_ttl == DEFAULT_FSM_STATE_TTL_SECONDS
        assert storage.data_ttl == DEFAULT_FSM_DATA_TTL_SECONDS
        assert storage.redis.connection_pool.connection_kwargs["db"] == 4
    finally:
        await storage.close()


async def test_create_fsm_event_isolation_for_redis_and_memory_storage() -> None:
    assert create_fsm_event_isolation(MemoryStorage()) is None

    storage = create_fsm_storage("redis://localhost:6379/4", backend="redis")
    isolation = create_fsm_event_isolation(storage)
    try:
        assert isinstance(storage, RedisStorage)
        assert isinstance(isolation, RedisEventIsolation)
        assert isolation.redis is storage.redis
        assert isolation.key_builder is storage.key_builder
    finally:
        if isolation is not None:
            await isolation.close()
        await storage.close()


def test_create_fsm_storage_supports_memory_backend() -> None:
    storage = create_fsm_storage(backend="memory")

    assert isinstance(storage, MemoryStorage)


def test_create_fsm_storage_rejects_unknown_backend() -> None:
    with pytest.raises(ValueError, match="Unsupported FSM storage backend"):
        create_fsm_storage(backend="sqlite")


def test_create_fsm_storage_rejects_empty_redis_url() -> None:
    with pytest.raises(ValueError, match="REDIS_URL must not be empty"):
        create_fsm_storage("   ", backend="redis")


async def test_meta_endpoint_returns_clinic_timezone(client: AsyncClient) -> None:
    response = await client.get("/meta")

    assert response.status_code == 200
    assert response.json() == {"clinic_timezone": settings.CLINIC_TIMEZONE}


async def test_api_client_get_clinic_timezone_returns_value() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/meta"
        return httpx.Response(200, json={"clinic_timezone": "Europe/Istanbul"})

    async with BookingApiClient(
        "http://test.local",
        transport=httpx.MockTransport(handler),
    ) as api_client:
        tz = await api_client.get_clinic_timezone()

    assert tz == "Europe/Istanbul"


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(500, json={"detail": "error"}),
        httpx.Response(200, json={"clinic_timezone": "   "}),
        httpx.Response(200, json={"unexpected": "value"}),
    ],
)
async def test_api_client_get_clinic_timezone_raises_on_invalid_response(
    response: httpx.Response,
) -> None:
    async with BookingApiClient(
        "http://test.local",
        transport=httpx.MockTransport(lambda _request: response),
    ) as api_client:
        with pytest.raises(ApiClientError):
            await api_client.get_clinic_timezone()


async def test_run_bot_rejects_clinic_timezone_mismatch_and_closes_resources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_storage = MemoryStorage()
    storage_close = AsyncMock()
    monkeypatch.setattr(fake_storage, "close", storage_close)

    isolation_close = AsyncMock()
    fake_isolation = SimpleNamespace(close=isolation_close)

    bot_session_close = AsyncMock()
    fake_bot = SimpleNamespace(session=SimpleNamespace(close=bot_session_close))

    class FakeApiClient:
        def __init__(self, *, base_url: str, service_token: str | None) -> None:
            self.base_url = base_url
            self.service_token = service_token

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            return None

        async def get_clinic_timezone(self) -> str:
            return "UTC"

    start_polling = AsyncMock()

    monkeypatch.setattr(
        bot_main,
        "bot_settings",
        BotSettings(
            _env_file=None,
            BOT_TOKEN="123456:valid-token",
            CLINIC_TIMEZONE="Europe/Moscow",
            FSM_STORAGE_BACKEND="memory",
        ),
    )
    monkeypatch.setattr(bot_main, "Bot", lambda token: fake_bot)
    monkeypatch.setattr(bot_main, "create_fsm_storage", lambda: fake_storage)
    monkeypatch.setattr(
        bot_main, "create_fsm_event_isolation", lambda _storage: fake_isolation
    )
    monkeypatch.setattr(bot_main, "BookingApiClient", FakeApiClient)
    monkeypatch.setattr(bot_main.Dispatcher, "start_polling", start_polling)

    with pytest.raises(RuntimeError, match="CLINIC_TIMEZONE mismatch"):
        await bot_main.run_bot()

    start_polling.assert_not_awaited()
    isolation_close.assert_awaited_once()
    storage_close.assert_awaited_once()
    bot_session_close.assert_awaited_once()


async def test_run_bot_closes_storage_and_bot_session_on_shutdown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_storage = MemoryStorage()
    storage_close = AsyncMock()
    monkeypatch.setattr(fake_storage, "close", storage_close)

    isolation_close = AsyncMock()
    fake_isolation = SimpleNamespace(close=isolation_close)

    bot_session_close = AsyncMock()
    fake_bot = SimpleNamespace(session=SimpleNamespace(close=bot_session_close))

    class FakeApiClient:
        def __init__(self, *, base_url: str, service_token: str | None) -> None:
            self.base_url = base_url
            self.service_token = service_token

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            return None

        async def get_clinic_timezone(self) -> str:
            return "Europe/Moscow"

    start_polling = AsyncMock(side_effect=RuntimeError("polling stopped"))

    monkeypatch.setattr(
        bot_main,
        "bot_settings",
        BotSettings(
            _env_file=None,
            BOT_TOKEN="123456:valid-token",
            CLINIC_TIMEZONE="Europe/Moscow",
            FSM_STORAGE_BACKEND="memory",
        ),
    )
    monkeypatch.setattr(bot_main, "Bot", lambda token: fake_bot)
    monkeypatch.setattr(bot_main, "create_fsm_storage", lambda: fake_storage)
    monkeypatch.setattr(
        bot_main, "create_fsm_event_isolation", lambda _storage: fake_isolation
    )
    monkeypatch.setattr(bot_main, "BookingApiClient", FakeApiClient)
    monkeypatch.setattr(bot_main.Dispatcher, "start_polling", start_polling)

    with pytest.raises(RuntimeError, match="polling stopped"):
        await bot_main.run_bot()

    isolation_close.assert_awaited_once()
    storage_close.assert_awaited_once()
    bot_session_close.assert_awaited_once()


async def test_run_bot_closes_bot_session_even_if_isolation_and_storage_close_fail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_storage = MemoryStorage()
    storage_close = AsyncMock(side_effect=RuntimeError("redis close error"))
    monkeypatch.setattr(fake_storage, "close", storage_close)

    isolation_close = AsyncMock(side_effect=RuntimeError("isolation close error"))
    fake_isolation = SimpleNamespace(close=isolation_close)

    bot_session_close = AsyncMock()
    fake_bot = SimpleNamespace(session=SimpleNamespace(close=bot_session_close))

    class FakeApiClient:
        def __init__(self, *, base_url: str, service_token: str | None) -> None:
            self.base_url = base_url
            self.service_token = service_token

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            return None

        async def get_clinic_timezone(self) -> str:
            return "Europe/Moscow"

    monkeypatch.setattr(
        bot_main,
        "bot_settings",
        BotSettings(
            _env_file=None,
            BOT_TOKEN="123456:valid-token",
            CLINIC_TIMEZONE="Europe/Moscow",
            FSM_STORAGE_BACKEND="memory",
        ),
    )
    monkeypatch.setattr(bot_main, "Bot", lambda token: fake_bot)
    monkeypatch.setattr(bot_main, "create_fsm_storage", lambda: fake_storage)
    monkeypatch.setattr(
        bot_main, "create_fsm_event_isolation", lambda _storage: fake_isolation
    )
    monkeypatch.setattr(bot_main, "BookingApiClient", FakeApiClient)
    monkeypatch.setattr(bot_main.Dispatcher, "start_polling", AsyncMock())

    with pytest.raises(RuntimeError, match="redis close error"):
        await bot_main.run_bot()

    isolation_close.assert_awaited_once()
    storage_close.assert_awaited_once()
    bot_session_close.assert_awaited_once()


async def test_verify_clinic_timezone_retries_transient_api_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleep_delays: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleep_delays.append(delay)

    get_clinic_timezone = AsyncMock(
        side_effect=[
            ApiClientError("backend starting"),
            ApiClientError("still starting"),
            "Europe/Moscow",
        ]
    )
    fake_api_client = SimpleNamespace(get_clinic_timezone=get_clinic_timezone)

    monkeypatch.setattr(bot_main.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(
        bot_main,
        "bot_settings",
        BotSettings(_env_file=None, CLINIC_TIMEZONE="Europe/Moscow"),
    )

    await bot_main._verify_clinic_timezone(
        fake_api_client,
        max_attempts=4,
        base_delay_seconds=0.5,
    )

    assert get_clinic_timezone.await_count == 3
    assert sleep_delays == [0.5, 1.0]


async def test_verify_clinic_timezone_raises_after_exhausting_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleep_delays: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleep_delays.append(delay)

    get_clinic_timezone = AsyncMock(side_effect=ApiClientError("backend unreachable"))
    fake_api_client = SimpleNamespace(get_clinic_timezone=get_clinic_timezone)

    monkeypatch.setattr(bot_main.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(
        bot_main,
        "bot_settings",
        BotSettings(_env_file=None, CLINIC_TIMEZONE="Europe/Moscow"),
    )

    with pytest.raises(ApiClientError, match="backend unreachable"):
        await bot_main._verify_clinic_timezone(
            fake_api_client,
            max_attempts=3,
            base_delay_seconds=0.25,
        )

    assert get_clinic_timezone.await_count == 3
    assert sleep_delays == [0.25, 0.5]
