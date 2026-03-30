from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    database_url: str = "sqlite:///./watchlist.db"
    resend_api_key: str = ""
    alert_from_email: str = "alerts@example.com"
    cron_schedule: str = "0 8 * * *"
    app_env: str = "development"
    log_level: str = "INFO"
    base_url: str = "http://localhost:7575"   # used for shareable group-trip links


settings = Settings()