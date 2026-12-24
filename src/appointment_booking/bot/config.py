from pydantic_settings import BaseSettings, SettingsConfigDict


class BotSettings(BaseSettings):
    BOT_TOKEN: str | None = None
    API_BASE_URL: str = "http://127.0.0.1:8000"

    model_config = SettingsConfigDict(env_file=".env.bot", extra="ignore")


bot_settings = BotSettings()
