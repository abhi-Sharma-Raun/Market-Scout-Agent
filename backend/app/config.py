from pydantic_settings import BaseSettings

class Settings(BaseSettings):
    jobspipe_api_key: str
    adzuna_app_id: str
    adzuna_app_key: str
    adzuna_country_code: str
    gemini_api_key1: str 
    gemini_api_key2: str 
    gemini_api_key3: str
    class Config:
        env_file = ".env"

settings = Settings()