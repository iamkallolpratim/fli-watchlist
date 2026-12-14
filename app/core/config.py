from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    mongodb_url: str = "mongodb://localhost:27017"
    mongodb_db: str = "fli_watchlist"
    resend_api_key: str = ""
    alert_from_email: str = "alerts@example.com"
    cron_schedule: str = "0 8 * * *"
    # In-process APScheduler. Turn off where an external scheduler calls
    # /internal/cron/scan instead (App Engine cron.yaml): instances there scale
    # to zero and multiply, so an in-process cron misses runs or runs twice.
    enable_scheduler: bool = True
    app_env: str = "development"
    log_level: str = "INFO"

    # Instant search cache
    search_fresh_seconds: int = 600       # served as-is, no refresh
    search_max_age_seconds: int = 21600   # stale-but-served until TTL deletes it
    search_workers: int = 4               # max parallel live scrapes

    # Auth
    jwt_secret: str = ""                  # required; >= 32 chars
    access_token_minutes: int = 30
    refresh_token_days: int = 60
    otp_ttl_seconds: int = 600
    otp_resend_seconds: int = 60
    otp_max_attempts: int = 5
    otp_max_sends_per_hour: int = 5

    def check_auth_config(self) -> None:
        """Refuse to start without a usable JWT secret (never echo the value)."""
        if len(self.jwt_secret) < 32:
            raise RuntimeError(
                "JWT_SECRET must be set to at least 32 characters. Generate one with: "
                ".venv/bin/python -c \"import secrets; print(secrets.token_urlsafe(48))\""
            )


settings = Settings()