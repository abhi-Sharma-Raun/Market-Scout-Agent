from pydantic import BaseModel, Field
from typing import Optional, Any, Literal

from .src.schemas import SearchPlan, SearchPlanDecision


class StartScoutRequest(BaseModel):
    job_description: str = Field(..., min_length=1, description="Hiring request text")
    thread_id: Optional[str] = Field(default=None, description="Optional existing thread ID")


class ResumeClarificationRequest(BaseModel):
    thread_id: str = Field(..., min_length=1)
    answer: str = Field(..., min_length=1, description="User answer to clarifying questions")


class ReviewSearchPlanRequest(SearchPlanDecision):
    thread_id: str = Field(min_length=1)


class SessionResponse(BaseModel):
    thread_id: str
    status: Literal["running", "clarification_required", "plan_review_required", "completed", "error"]
    search_plan: Optional[SearchPlan] = None
    search_provider: Optional[Literal["jobspipe", "adzuna"]] = None
    review_version: Optional[int] = None
    questions: list[str] = Field(default_factory=list)
    market_brief: Optional[dict[str, Any]] = None
    market_brief_markdown: Optional[str] = None
    market_brief_json: Optional[str] = None
    market_analysis: Optional[dict[str, Any]] = None
    error: Optional[str] = None