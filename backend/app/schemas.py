from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator
from typing import Optional, Any, Literal

from .src.schemas import SearchPlan, SearchPlanDecision


SearchProvider = Literal["jobspipe", "adzuna"]


class StartScoutRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    job_description: str = Field(..., min_length=1, description="Hiring request text")
    thread_id: Optional[str] = Field(default=None, description="Optional client-generated ID for a new hiring request")
    search_provider: SearchProvider | None = None
    gemini_api_key: SecretStr | None = Field(default=None, exclude=True)
    jobspipe_api_key: SecretStr | None = Field(default=None, exclude=True)
    adzuna_app_id: SecretStr | None = Field(default=None, exclude=True)
    adzuna_app_key: SecretStr | None = Field(default=None, exclude=True)

    @field_validator("gemini_api_key", "jobspipe_api_key", "adzuna_app_id", "adzuna_app_key")
    @classmethod
    def clean_credential(cls, value: SecretStr | None) -> SecretStr | None:
        if value is None:
            return None
        cleaned = value.get_secret_value().strip()
        if not cleaned or len(cleaned) > 1024 or any(ord(char) < 32 or ord(char) == 127 for char in cleaned):
            raise ValueError("Invalid API credential.")
        return SecretStr(cleaned)

    @model_validator(mode="after")
    def check_provider_credentials(self):
        if self.jobspipe_api_key is not None and self.search_provider != "jobspipe":
            raise ValueError("Select JobsPipe to use a JobsPipe key.")
        if self.adzuna_app_id is not None or self.adzuna_app_key is not None:
            if self.search_provider != "adzuna" or self.adzuna_app_id is None or self.adzuna_app_key is None:
                raise ValueError("Select Adzuna and supply both the app ID and app key.")
        return self


class ResumeClarificationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    thread_id: str = Field(..., min_length=1)
    interrupt_id: str = Field(min_length=1, max_length=128)
    answer: str = Field(..., min_length=1, description="User answer to clarifying questions")


class ReviewSearchPlanRequest(SearchPlanDecision):
    model_config = ConfigDict(extra="forbid")

    thread_id: str = Field(min_length=1)
    interrupt_id: str = Field(min_length=1, max_length=128)


class SessionResponse(BaseModel):
    thread_id: str
    status: Literal["running", "clarification_required", "plan_review_required", "completed", "error"]
    search_plan: Optional[SearchPlan] = None
    search_provider: Optional[SearchProvider] = None
    review_version: Optional[int] = None
    interrupt_id: str | None = None
    questions: list[str] = Field(default_factory=list)
    market_brief: Optional[dict[str, Any]] = None
    market_brief_markdown: Optional[str] = None
    market_brief_json: Optional[str] = None
    market_analysis: Optional[dict[str, Any]] = None
    error: Optional[str] = None
