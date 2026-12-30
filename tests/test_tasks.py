import pytest
from pydantic import ValidationError
from taskiq import InMemoryBroker
from taskiq_redis import ListQueueBroker, RedisAsyncResultBackend

from appointment_booking.bot.config import BotSettings
from appointment_booking.config import Settings
from appointment_booking.tasks import broker, create_broker, ping_task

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
    ("raw_url", "expected_url"),
    [
        ("redis://localhost:6379/0", "redis://localhost:6379/0"),
        ("  redis://localhost:6379/1  ", "redis://localhost:6379/1"),
        ("rediss://redis.example.com:6380/2", "rediss://redis.example.com:6380/2"),
        ("unix:///var/run/redis/redis.sock", "unix:///var/run/redis/redis.sock"),
    ],
)
def test_settings_accepts_valid_redis_urls(raw_url: str, expected_url: str) -> None:
    cfg = Settings(_env_file=None, REDIS_URL=raw_url, **BASE_SETTINGS_KWARGS)
    assert cfg.REDIS_URL == expected_url


@pytest.mark.parametrize(
    "invalid_url",
    [
        "",
        "   ",
        "http://localhost:6379/0",
        "redis://",
        "rediss://",
        "redis://localhost:notaport/0",
        "unix://",
    ],
)
def test_settings_rejects_invalid_redis_urls(invalid_url: str) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, REDIS_URL=invalid_url, **BASE_SETTINGS_KWARGS)


def test_bot_settings_validates_redis_url() -> None:
    valid = BotSettings(_env_file=None, REDIS_URL="rediss://redis.example.com:6380/0")
    assert valid.REDIS_URL == "rediss://redis.example.com:6380/0"

    with pytest.raises(ValidationError):
        BotSettings(_env_file=None, REDIS_URL="http://localhost:6379/0")


def test_create_broker_builds_redis_broker_by_default() -> None:
    redis_broker = create_broker("redis://localhost:6379/5")

    assert isinstance(redis_broker, ListQueueBroker)
    assert isinstance(redis_broker.result_backend, RedisAsyncResultBackend)


def test_create_broker_supports_in_memory_mode() -> None:
    in_memory_broker = create_broker(use_in_memory=True)

    assert isinstance(in_memory_broker, InMemoryBroker)


def test_ping_task_is_registered_on_broker() -> None:
    registered_tasks = broker.get_all_tasks()

    assert ping_task.task_name in registered_tasks


async def test_ping_task_executes_directly_and_via_in_memory_broker() -> None:
    direct_result = await ping_task()
    assert direct_result == {"status": "ok", "message": "pong"}

    in_memory_broker = create_broker(use_in_memory=True)
    registered_task = in_memory_broker.register_task(
        ping_task.original_func,
        task_name=ping_task.task_name,
    )

    await in_memory_broker.startup()
    try:
        task_handle = await registered_task.kiq("health-check")
        task_result = await task_handle.wait_result()
    finally:
        await in_memory_broker.shutdown()

    assert not task_result.is_err
    assert task_result.return_value == {"status": "ok", "message": "health-check"}
