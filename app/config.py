from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file="env", env_file_encoding="utf-8", extra="ignore")

    max_bot_token: str = ""
    max_bot_link: str = ""
    max_api_base_url: str = "https://platform-api2.max.ru"
    max_bot_user_id: int = 599851426
    max_bot_username: str = "my_sportbalashiha_bot"
    max_webhook_secret: str = ""
    environment: str = "development"

    @property
    def is_production(self) -> bool:
        return self.environment.strip().lower() in {"production", "prod"}

    database_url: str = "sqlite+aiosqlite:///./balashiha.db"

    google_sheets_csv_url: str = ""
    google_sheets_credentials_file: str = ""
    google_sheets_spreadsheet_id: str = ""
    google_sheets_worksheet_name: str = ""
    google_sheets_worksheet_gid: int | None = None

    reminder_poll_seconds: int = 60
    reminder_lead_minutes: int = 1440

    # Admin web UI (/admin). When username/password are empty the admin is
    # closed (503). Secret key signs the session cookie; when empty a random
    # per-process key is generated (sessions die on restart — acceptable).
    admin_username: str = ""
    admin_password: str = ""
    admin_secret_key: str = ""


settings = Settings()
