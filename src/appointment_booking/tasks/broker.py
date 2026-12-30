import taskiq_fastapi
from taskiq import AsyncBroker, InMemoryBroker
from taskiq_redis import ListQueueBroker, RedisAsyncResultBackend

from appointment_booking.config import settings

DEFAULT_RESULT_EX_TIME_SECONDS = 3600


def create_broker(
    redis_url: str | None = None,
    *,
    use_in_memory: bool = False,
) -> AsyncBroker:
    if use_in_memory:
        return InMemoryBroker()

    url = redis_url or settings.REDIS_URL
    result_backend = RedisAsyncResultBackend(
        redis_url=url,
        result_ex_time=DEFAULT_RESULT_EX_TIME_SECONDS,
    )
    return ListQueueBroker(url=url).with_result_backend(result_backend)


broker = create_broker()
taskiq_fastapi.init(broker, "main:app")
