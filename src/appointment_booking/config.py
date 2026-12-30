from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ALLOWED_REDIS_SCHEMES = frozenset({"redis", "rediss", "unix"})


class Settings(BaseSettings):
    DB_HOST: str
    DB_PORT: int
    DB_USER: str
    DB_PASS: str
    DB_NAME: str

    ADMIN_USERNAME: str
    ADMIN_PASSWORD: str
    ADMIN_SECRET_KEY: str

    BOT_SERVICE_TOKEN: str = ""

    CLINIC_TIMEZONE: str = "Europe/Moscow"
    REDIS_URL: str = "redis://localhost:6379/0"

    @field_validator("CLINIC_TIMEZONE")
    @classmethod
    def validate_clinic_timezone(cls, value: str) -> str:
        tz_name = value.strip()
        if not tz_name:
            raise ValueError("CLINIC_TIMEZONE must not be empty")
        try:
            ZoneInfo(tz_name)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(
                f"CLINIC_TIMEZONE must be a valid IANA timezone name, got: {tz_name!r}"
            ) from exc
        return tz_name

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

    @property
    def database_url(self) -> str:
        return (
            f"postgresql+asyncpg://{self.DB_USER}:{self.DB_PASS}"
            f"@{self.DB_HOST}:{self.DB_PORT}/{self.DB_NAME}"
        )

    model_config = SettingsConfigDict(env_file=".env")


settings = Settings()
