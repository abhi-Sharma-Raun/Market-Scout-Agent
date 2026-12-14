from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str | None = None
    checkpointer_db_username: str | None = None
    checkpointer_db_password: str | None = None
    checkpointer_db_host: str | None = None
    checkpointer_db_port: int = 5432
    checkpointer_db_dbname: str = "postgres"
    checkpointer_db_sslmode: str = "require"

    job_search_provider: Literal["jobspipe", "adzuna"] = "jobspipe"
    jobspipe_api_key: str | None = None
    adzuna_app_id: str | None = None
    adzuna_app_key: str | None = None
    adzuna_country_code: str | None = None
    gemini_model: str = "gemini-3.6-flash"
    gemini_api_key1: str | None = None
    gemini_api_key2: str | None = None
    gemini_api_key3: str | None = None


settings = Settings()
