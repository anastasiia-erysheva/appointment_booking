from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ALLOWED_REDIS_SCHEMES = frozenset({"redis", "rediss", "unix"})


class BotSettings(BaseSettings):
    BOT_TOKEN: str | None = None
    API_BASE_URL: str = "http://127.0.0.1:8000"
    BOT_SERVICE_TOKEN: str | None = None
    CLINIC_TIMEZONE: str = "Europe/Moscow"
    REDIS_URL: str = "redis://localhost:6379/0"

    @field_validator("REDIS_URL")
    @classmethod
    def validate_redis_url(cls, value: str) -> str:
        url = value.strip()
        if not url:
            raise ValueError("REDIS_URL must not be empty")

        parsed = urlsplit(url)
        if parsed.scheme not in ALLOWED_REDIS_SCHEMES:
            raise ValueError(
                "REDIS_URL must use one of the supported schemes: "
                "redis://, rediss://, unix://"
            )
        if parsed.scheme in {"redis", "rediss"}:
            if not parsed.hostname:
                raise ValueError("REDIS_URL must include a hostname")
            _ = parsed.port
        elif not parsed.path:
            raise ValueError("REDIS_URL with unix:// scheme must include a socket path")
        return url

    @property
    def clinic_tz(self) -> ZoneInfo:
        return ZoneInfo(self.CLINIC_TIMEZONE)

    model_config = SettingsConfigDict(env_file=".env.bot", extra="ignore")


bot_settings = BotSettings()
