from typing import List, Literal, Optional
from pydantic import BaseModel, ConfigDict, Field, model_validator, PrivateAttr, computed_field


class HiringInfo(BaseModel):
    role: str = Field(description="Requested job title or occupational role.")
    location: str = Field(description="Requested city, region, or country. Include the country when known.")
    seniority: Optional[str] = Field(default=None, description="Requested seniority level, if specified.")
    work_experience: Optional[str] = Field(default=None, description="Requested years or type of work experience.")
    work_mode: Literal["remote only", "on-site only", "hybrid", "any"] = Field(
        default="any", description="Acceptable work arrangement. Use any when there is no restriction."
    )
    skills_required: Optional[str] = Field(default="", description="Skills explicitly required by the hiring request.")
    industry: Optional[str] = Field(default="", description="Industry specified by the hiring request.")
    currency: Optional[str] = Field(default=None, pattern=r"^[A-Z]{3}$", description="Requested ISO 4217 salary currency code in uppercase, or null if unspecified.")
    additional_details: Optional[str] = Field(default="", description="Other relevant details supplied by the user.")


class ClarityAssesment(BaseModel):
    reasoning: str = Field(description="Briefly explain which details make the request actionable or require clarification.")
    missing_info: Optional[List[str]] = Field(
        default=None, description="Important hiring details that were omitted, or null if none are missing."
    )
    ambiguous_info: Optional[List[str]] = Field(
        description="Hiring details with more than one plausible interpretation, or null if none are ambiguous."
    )
    is_desc_clear: bool = Field(description="Whether the request is clear enough to proceed to search planning.")
    clarification_questions: Optional[List[str]] = Field(
        default=None, description="One to three targeted follow-up questions, or null if clarification is unnecessary."
    )
    hiring_info: Optional[HiringInfo] = Field(
        description="Structured hiring details when the request is clear. Use null when clarification is still needed."
    )


class SearchQuery(BaseModel):
    target_role: str = Field(description="Job title targeted by this query.")
    query: str = Field(description="Search text containing the title and any useful qualifying keywords.")
    priority: Literal["primary", "secondary"] = Field(
        description="Use primary for the closest match to the requested role and secondary for relevant variants."
    )
    rationale: str = Field(description="Explain how the query covers the requested role or a relevant title variant.")


class SearchPlan(BaseModel):
    location: str = Field(description="Geographic search location. Include the country when known.")
    location_scope: Literal["city", "region", "country"] = Field(description="Geographic scope of the location.")
    seniority: Optional[str] = Field(default=None, description="Seniority targeted by the search, if specified.")
    queries: List[SearchQuery] = Field(description="Primary query and relevant alternative title or keyword queries.")
    work_mode: Literal["remote only", "on-site only", "hybrid", "any"] = Field(
        description="Work arrangement requested for the search."
    )
    date_range_days: int = Field(gt=0, description="Maximum posting age in days.")
    target_postings: int = Field(gt=0, description="Target number of unique postings to collect.")
    required_skills: List[str] = Field(default_factory=list, description="Skills explicitly required for the role.")
    excluded_keywords: Optional[List[str]] = Field(
        default_factory=list, description="Keywords to exclude because they would retrieve irrelevant postings."
    )
    assumptions: str = Field(description="Assumptions made when translating the hiring request into a search plan.")


class SearchPlanDecision(BaseModel):
    review_version: int = Field(ge=1, description="Version of the proposal shown to the reviewer.")
    action: Literal["approve", "revise"] = Field(description="Approve the proposal or request a revision.")
    feedback: Optional[str] = Field(default=None, max_length=4000, description="Requested changes when revising.")

    @model_validator(mode="after")
    def validate_feedback(self):
        if self.feedback is not None:
            self.feedback = self.feedback.strip() or None
        if self.action == "revise" and self.feedback is None:
            raise ValueError("Explain what to change before requesting a revision.")
        return self


class JobPosting(BaseModel):
    job_id: Optional[str] = Field(default=None, description="Stable posting identifier supplied by the provider.")
    title: str = Field(description="Job title as advertised.")
    company: Optional[str] = Field(default=None, description="Hiring company name, if available.")
    location: Optional[str] = Field(default=None, description="Location text supplied by the provider.")
    description: Optional[str] = Field(default="", description="Job description or snippet supplied by the provider.")
    employment_type: Optional[str] = Field(default=None, description="Employment schedule or status, such as full-time.")
    contract_type: Optional[str] = Field(default=None, description="Contract basis, such as permanent or fixed-term.")
    seniority: Optional[str] = Field(default=None, description="Seniority supplied by the provider, if known.")
    experience_years_min: Optional[int] = Field(default=None, description="Minimum experience explicitly stated in the posting.")
    experience_years_max: Optional[int] = Field(default=None, description="Upper end of the stated experience range, if available.")
    experience_text: Optional[str] = Field(default=None, description="Posting excerpt supporting the experience requirement.")
    work_mode: Optional[Literal["hybrid", "on-site only", "remote only"]] = Field(
        default=None, description="Reported work arrangement. Use null when the arrangement is unknown."
    )
    salary_min: Optional[float] = Field(default=None, description="Lower bound of the reported pay range.")
    salary_max: Optional[float] = Field(default=None, description="Upper bound of the reported pay range.")
    currency: Optional[str] = Field(default=None, description="ISO 4217 code for the salary bounds, if known.")
    salary_text: Optional[str] = Field(default=None, description="Observed salary text from the listing, if available.")
    salary_source: Optional[str] = Field(default=None, description="Whether pay was provided as structured data or parsed from the listing.")
    salary_period: Optional[str] = Field(default=None, description="Pay period of the salary bounds, if known.")
    posted_date: Optional[str] = Field(default=None, description="Posting date or timestamp supplied by the provider.")
    job_url: Optional[str] = Field(default=None, description="Provider-supplied link to the listing.")
    source: str = Field(description="Job board or provider credited as the posting source.")
    matched_query: Optional[str] = Field(default=None, description="Query text that retrieved the posting, if tracked.")


class SearchResults(BaseModel):
    raw_count: int = Field(default=0, description="Number of postings returned before deduplication and filtering.")
    unique_count: int = Field(default=0, description="Number of distinct postings after deduplication.")
    relevant_count: int = Field(default=0, description="Number of postings assessed as relevant.")
    duplicate_count: int = Field(default=0, description="Number of duplicate postings removed.")
    irrelevant_count: int = Field(default=0, description="Number of postings excluded as irrelevant.")
    postings: list[JobPosting] = Field(default_factory=list, description="Postings retained in the search results.")


class JobAnalysisResult(BaseModel):
    """LLM analysis of one job posting."""

    model_config = ConfigDict(extra="forbid")

    job_id: str = Field(description="Exact supplied job ID. Copy it without changing it.")
    is_relevant: bool = Field(description="Whether the posting matches the requested role and mandatory constraints.")
    relevance_reason: str = Field(description="Posting evidence that explains the relevance decision.")
    skills: list[str] = Field(
        default_factory=list, description="Explicitly mentioned job-related skills, listed once per posting."
    )


class BatchAnalysis(BaseModel):
    """Structured result returned for one batch."""

    model_config = ConfigDict(extra="forbid")

    batch_id: int = Field(description="Exact batch identifier supplied with the input.")
    jobs: list[JobAnalysisResult] = Field(description="Exactly one analysis result for every job supplied in the batch.")


class EmployerMetric(BaseModel):
    company: str = Field(description="Employer name as recorded in the relevant postings.")
    posting_count: int = Field(description="Number of relevant postings attributed to this employer.")


class DemandMetrics(BaseModel):
    relevant_postings: int = Field(description="Total number of postings assessed as relevant.")
    recent_7_days: int = Field(description="Number of relevant postings dated within the last seven days.")
    recent_30_days: int = Field(description="Number of relevant postings dated within the last 30 days.")
    recent_90_days: int = Field(description="Number of relevant postings dated within the last 90 days.")
    undated_postings: int = Field(description="Number of relevant postings without a usable posting date.")
    top_employers: list[EmployerMetric] = Field(description="Employers with the highest counts of relevant postings.")


class CompensationMetrics(BaseModel):
    currency: str = Field(description="ISO 4217 currency code used for the normalized compensation figures.")
    period: str = Field(description="Pay period used for the normalized figures, such as annual.")
    disclosed_postings: int = Field(description="Number of relevant postings with observed salary text or a salary bound.")
    disclosure_rate: float = Field(description="Percentage of relevant postings with observed salary text or a salary bound.")
    excluded_postings: int = Field(description="Number of relevant postings whose reported salary could not be normalized.")
    observed_min: Optional[float] = Field(default=None, description="Lowest normalized salary bound in the sample.")
    observed_max: Optional[float] = Field(default=None, description="Highest normalized salary bound in the sample.")
    median_midpoint: Optional[float] = Field(default=None, description="Median of the normalized posting salary midpoints.")
    q1_midpoint: Optional[float] = Field(default=None, description="Lower quartile of the normalized salary midpoints.")
    q3_midpoint: Optional[float] = Field(default=None, description="Upper quartile of the normalized salary midpoints.")
    sample_count: int = Field(description="Number of posting salary midpoints used to compute these statistics.")


class SkillMetric(BaseModel):
    skill: str = Field(description="Normalized name of the skill mentioned in relevant postings.")
    posting_count: int = Field(description="Number of relevant postings mentioning the skill, counted once per posting.")
    percentage: float = Field(description="Percentage of all relevant postings that mention the skill.")


class MarketAnalysis(BaseModel):
    total_analyzed_postings: int = Field(description="Total number of postings analyzed for relevance.")
    total_relevant_postings: int = Field(description="Number of analyzed postings assessed as relevant.")
    relevant_job_ids: list[str] = Field(description="Identifiers of the postings assessed as relevant.")
    demand: DemandMetrics = Field(description="Posting volume, recency, and top employer metrics.")
    compensation: CompensationMetrics = Field(description="Salary coverage and normalized compensation statistics.")
    skills: list[SkillMetric] = Field(description="Skill frequencies across the relevant postings.")
    data_limitations: list[str] = Field(default_factory=list, description="Data limitations affecting the analysis.")


class PostingEvidence(BaseModel):
    job_id: str = Field(description="Identifier of a posting that contributes to the insight.")
    title: str = Field(description="Job title as listed.")
    company: Optional[str] = Field(default=None, description="Hiring company name, if available.")
    source: str = Field(description="Original job board or listing source.")
    job_url: Optional[str] = Field(default=None, description="Listing URL, when one is available.")


class MarketInsight(BaseModel):
    finding: str = Field(description="One evidence-backed observation about demand, compensation, employers, or skills.")
    confidence: Literal["High", "Medium", "Low"] = Field(
        description="Confidence based on the quality, consistency, and amount of supporting evidence."
    )
    evidence_count: int = Field(ge=1, description="Exact number of relevant postings supporting this finding.")
    evidence_metric: Literal["relevant_postings", "recent_7_days", "recent_30_days", "recent_90_days", "employer", "normalized_salaries", "salary_disclosures", "skill"] = Field(
        description="The supplied metric that provides the evidence count."
    )
    evidence_label: Optional[str] = Field(
        default=None, description="Exact employer or skill name for employer or skill evidence. Use null otherwise."
    )
    explanation: str = Field(description="Explain how the supplied evidence supports the finding and what limits it.")
    posting_evidence: list[PostingEvidence] = Field(default_factory=list, description="Leave empty. The application supplies verified posting examples.")


class MarketRecommendations(BaseModel):
    suggested_job_title: str = Field(description="Market-aligned title for advertising the requested role.")
    salary_band: str = Field(
        description="Evidence-backed pay range with currency and period, or a statement that data is insufficient."
    )
    top_skills: list[str] = Field(description="Evidence-backed skills to emphasize in the job advertisement.")


class HiringOutlook(BaseModel):
    category: Literal["Favourable", "Competitive", "Hard to fill"] = Field(description="Overall hiring outlook supported by the available market evidence.")
    reason: str = Field(description="One sentence explaining the provisional outlook using the supplied evidence.")
    confidence: Literal["Low"] = Field(default="Low", description="Posting-only hiring outlooks have low confidence.")

class SalaryObservation(BaseModel):
    job_id: str
    normalized_min: float
    normalized_max: float
    midpoint: float

class CompensationAudit(BaseModel):
    metrics: CompensationMetrics
    observations: list[SalaryObservation]
    data_limitations: list[str]

class MarketBrief(BaseModel):
    summary: str = Field(description="Two to three sentences summarizing the market for the requested role and location.")
    insights: list[MarketInsight] = Field(description="Findings backed by the supplied demand, pay, employer, or skill data.")
    recommendations: MarketRecommendations = Field(description="Practical job advertisement recommendations.")
    hiring_outlook: Optional[HiringOutlook] = Field(description="Evidence-based hiring outlook, or null when no relevant evidence exists.")
    run_notes: list[str] = Field(description="Relevant assumptions, clarification questions and answers, posting counts, and data limitations.")
    _compensation_audit: CompensationAudit | None = PrivateAttr(default=None)

    @computed_field
    @property
    def compensation_audit(self) -> CompensationAudit | None:
        return self._compensation_audit

    @computed_field
    @property
    def outlook_status(self) -> Literal["available", "insufficient_evidence"]:
        return "available" if self.hiring_outlook is not None else "insufficient_evidence"