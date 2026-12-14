import json
import math
import re
import statistics
from collections import Counter
from datetime import datetime, date, timezone
from pathlib import Path
from urllib.parse import quote, urlsplit
from typing import Any, Optional
from langchain_core.exceptions import OutputParserException
from langchain_core.prompts import ChatPromptTemplate
from .schemas import BatchAnalysis, MarketAnalysis, DemandMetrics, CompensationMetrics, EmployerMetric, SkillMetric, MarketBrief, MarketRecommendations, PostingEvidence, SalaryObservation, CompensationAudit
from .prompts.job_results_analysis_prompt import BATCH_ANALYSIS_SYSTEM_PROMPT, MARKET_BRIEF_SYSTEM_PROMPT


DEFAULT_BATCH_SIZE = 50
# ============================================================
# UTILITY FUNCTIONS
# ============================================================

def to_dict(obj: Any) -> dict:

    if hasattr(obj, "model_dump"):
        return obj.model_dump()
    if isinstance(obj, dict):
        return obj
    raise TypeError(f"Unsupported object type: {type(obj)}")


def get_value(obj: dict, *keys, default=None):
    for key in keys:
        value = obj.get(key)
        if value is not None:
            return value
    return default


def get_job_id(job: dict, index: int) -> str:

    job_id = get_value(job, "job_id", "id", "url", "redirect_url")
    if job_id:
        return str(job_id)

    # Fallback only when the provider supplies no stable ID.
    return f"posting_{index}"


def chunk_list(items: list, batch_size: int):

    for start in range(0, len(items), batch_size):
        yield items[start:start + batch_size]


def parse_date(value) -> Optional[datetime]:

    if not value:
        return None
    if isinstance(value, datetime):
        return value.replace(
            tzinfo=timezone.utc
        ) if value.tzinfo is None else value

    if isinstance(value, date):
        return datetime.combine(value, datetime.min.time(), tzinfo=timezone.utc)

    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))

        return parsed.replace(
            tzinfo=timezone.utc
        ) if parsed.tzinfo is None else parsed

    except (ValueError, TypeError):
        return None



# ============================================================
# BATCH ANALYZER
# ============================================================

async def analyze_batch(batch_id: int, jobs: list[dict], hiring_requirements: dict, structured_llm) -> BatchAnalysis:

    prompt = ChatPromptTemplate.from_messages([
        ("system", BATCH_ANALYSIS_SYSTEM_PROMPT),
        (
            "human",
            """
            ORIGINAL HIRING REQUIREMENTS:

            {hiring_requirements}

            JOB POSTINGS:

            {jobs}

            BATCH ID: {batch_id}
            """
        )
    ])

    chain = prompt | structured_llm

    result = await chain.ainvoke({
        "hiring_requirements": json.dumps(hiring_requirements, ensure_ascii=False, default=str),
        "jobs": json.dumps(jobs, ensure_ascii=False, default=str),
        "batch_id": batch_id
    })

    # Validate that the LLM returned exactly the
    # postings supplied to this batch.

    expected_ids = {job["job_id"] for job in jobs}
    returned_ids = [item.job_id for item in result.jobs]
    if len(returned_ids) != len(set(returned_ids)):
        raise ValueError(f"Batch {batch_id}: duplicate job IDs returned.")

    returned_id_set = set(returned_ids)
    missing = expected_ids - returned_id_set
    unexpected = returned_id_set - expected_ids

    if missing or unexpected:
        raise ValueError(f"Batch {batch_id} validation failed. Missing: {missing}, Unexpected: {unexpected}")
    if result.batch_id != batch_id:
        raise ValueError(f"Incorrect batch ID returned: {result.batch_id}")
    return result


# ============================================================
# RUN ALL BATCHES
# ============================================================

async def analyze_all_batches(postings: list, hiring_requirements: dict, llm, batch_size: int = DEFAULT_BATCH_SIZE, *, start_batch_id: int = 1) -> list[BatchAnalysis]:

    if batch_size < 1:
        raise ValueError("batch_size must be positive.")

    normalized_jobs = []
    for index, posting in enumerate(postings):
        job = to_dict(posting)
        normalized_jobs.append({
            "job_id": get_job_id(job, index),
            "title": get_value(job, "title", default=""),
            "company": get_value(job, "company", default=""),
            "location": get_value(job, "location", default=""),
            "description": (
                get_value(job, "description", default="") or ""
            )[:5000],
            "seniority": get_value(job, "seniority"),
            "experience_years_min": get_value(job, "experience_years_min"),
            "experience_years_max": get_value(job, "experience_years_max"),
            "experience_text": get_value(job, "experience_text"),
            "employment_type": get_value(
                job, "employment_type"
            ),
            "work_mode": get_value(job, "work_mode"),
        })

    if len({job["job_id"] for job in normalized_jobs}) != len(normalized_jobs):
        raise ValueError("Duplicate job IDs detected before batch analysis. Deduplicate postings before calling this function.")

    results = []
    batches = list(chunk_list(normalized_jobs, batch_size))
    for batch_id, batch in enumerate(batches, start=start_batch_id):
        for attempt in range(2):
            try:
                result = await analyze_batch(
                    batch_id=batch_id, jobs=batch,
                    hiring_requirements=hiring_requirements, structured_llm=llm,
                )
            except (ValueError, OutputParserException):
                if attempt == 1:
                    raise
            else:
                results.append(result)
                break

    return results


# ============================================================
# COMPENSATION NORMALIZATION
# ============================================================

# Conversion factors to annual salary.
PERIOD_TO_ANNUAL = {
    "hourly": 2080,
    "daily": 260,
    "weekly": 52,
    "monthly": 12,
    "annual": 1,
    "yearly": 1,
    "annually": 1,
}


def normalize_salary(amount: float, source_currency: str, source_period: str, target_currency: str, target_period: str, currency_rates: dict) -> Optional[float]:

    source_currency = source_currency.upper()
    target_currency = target_currency.upper()
    source_period = source_period.lower()
    target_period = target_period.lower()

    if source_period not in PERIOD_TO_ANNUAL:
        return None
    if target_period not in PERIOD_TO_ANNUAL:
        return None

    # Convert to annual salary first.
    annual_amount = amount * PERIOD_TO_ANNUAL[source_period]

    # Convert currency.
    if source_currency != target_currency:
        rate = currency_rates.get(source_currency)
        if rate is None:
            return None

        # Rate means units of target currency
        # per one unit of source currency.
        annual_amount *= rate

    # Convert annual salary into target period.
    result = annual_amount / PERIOD_TO_ANNUAL[target_period]
    return result



def has_salary_disclosure(job: dict) -> bool:
    return (
        job.get("salary_min") is not None
        or job.get("salary_max") is not None
        or bool((job.get("salary_text") or "").strip())
    )


def normalized_salary_bounds(job: dict, currency: str, period: str, rates: dict) -> tuple[float, float] | None:
    salary_min, salary_max = job.get("salary_min"), job.get("salary_max")
    source_currency = get_value(job, "salary_currency", "currency")
    source_period = get_value(job, "salary_period", "pay_period")
    if not source_currency or not source_period or (salary_min is None and salary_max is None):
        return None
    try:
        low = float(salary_min if salary_min is not None else salary_max)
        high = float(salary_max if salary_max is not None else salary_min)
        if not 0 <= low <= high:
            return None
        low = normalize_salary(low, source_currency, source_period, currency, period, rates)
        high = normalize_salary(high, source_currency, source_period, currency, period, rates)
        if low is not None and high is not None and math.isfinite(low) and math.isfinite(high):
            return low, high
    except (TypeError, ValueError):
        return None
    return None


def calculate_compensation(relevant_postings: list[dict], target_currency: str, target_period: str, currency_rates: dict) -> CompensationMetrics:

    salary_midpoints = []
    all_salary_bounds = []
    disclosed_count = 0
    excluded_count = 0

    for job in relevant_postings:
        if not has_salary_disclosure(job):
            continue
        disclosed_count += 1
        bounds = normalized_salary_bounds(job, target_currency, target_period, currency_rates)
        if bounds is None:
            excluded_count += 1
            continue
        low, high = bounds
        salary_midpoints.append((low + high) / 2)
        all_salary_bounds.extend(bounds)

    if salary_midpoints:

        ordered = sorted(salary_midpoints)
        median = float(statistics.median(ordered))
        q1 = float(statistics.median(ordered[:len(ordered) // 2]) if len(ordered) > 1 else ordered[0])
        # Use the median of the upper half.
        upper_half = ordered[len(ordered) // 2:] if len(ordered) > 1 else ordered
        q3 = float(statistics.median(upper_half))
        observed_min = min(all_salary_bounds)
        observed_max = max(all_salary_bounds)
    else:
        median = q1 = q3 = None
        observed_min = observed_max = None

    total = len(relevant_postings)
    disclosure_rate = disclosed_count / total * 100 if total else 0.0

    return CompensationMetrics(
        currency=target_currency,
        period=target_period,
        disclosed_postings=disclosed_count,
        disclosure_rate=round(disclosure_rate, 2),
        excluded_postings=excluded_count,
        observed_min=observed_min,
        observed_max=observed_max,
        median_midpoint=median,
        q1_midpoint=q1,
        q3_midpoint=q3,
        sample_count=len(salary_midpoints)
    )


# ============================================================
# SKILL AGGREGATION
# ============================================================


SKILL_ALIASES = {"postgres": "PostgreSQL", "postgresql": "PostgreSQL", "js": "JavaScript", "javascript": "JavaScript"}


def canonical_skill(value: str) -> str:
    label = " ".join(value.split())
    return SKILL_ALIASES.get(label.casefold(), label)


def aggregate_skills(relevant_job_ids: set[str], batch_results: list[BatchAnalysis]) -> list[SkillMetric]:

    skill_counts = Counter()
    names = {}
    for batch in batch_results:
        for job_result in batch.jobs:
            if job_result.job_id not in relevant_job_ids:
                continue
            # Count each skill only once per posting.
            unique_skills = set()
            for skill in job_result.skills:
                canonical = canonical_skill(skill)
                if not canonical:
                    continue
                key = canonical.casefold()
                names.setdefault(key, canonical)
                unique_skills.add(key)
            skill_counts.update(sorted(unique_skills))

    total = len(relevant_job_ids)
    metrics = []
    for skill, count in skill_counts.most_common():
        metrics.append(SkillMetric(skill=names[skill], posting_count=count, percentage=round(count / total * 100, 2) if total else 0.0))

    return metrics


# ============================================================
# DEMAND AGGREGATION
# ============================================================


def posting_age_days(job: dict, now: datetime) -> float | None:
    posted_at = parse_date(get_value(job, "posted_date", "posted_at", "created", "date_posted"))
    if posted_at is None:
        return None
    return (now - posted_at).total_seconds() / 86400


def calculate_demand(relevant_postings: list[dict],now: Optional[datetime] = None) -> DemandMetrics:

    now = now or datetime.now(timezone.utc)
    recent_7, recent_30, recent_90, undated = 0, 0, 0, 0
    employer_counts = Counter()
    for job in relevant_postings:
        company = (job.get("company") or "").strip()
        if company:
            employer_counts[company] += 1
        age_days = posting_age_days(job, now)

        if age_days is None:
            undated += 1
            continue

        if age_days < 0:
            continue
        if age_days <= 7:
            recent_7 += 1
        if age_days <= 30:
            recent_30 += 1
        if age_days <= 90:
            recent_90 += 1

    top_employers = [EmployerMetric(company=company,posting_count=count) for company, count in employer_counts.most_common(10)]

    return DemandMetrics(
        relevant_postings=len(relevant_postings),
        recent_7_days=recent_7,
        recent_30_days=recent_30,
        recent_90_days=recent_90,
        undated_postings=undated,
        top_employers=top_employers
    )


# ============================================================
# MERGE BATCH RESULTS AND CALCULATE MARKET METRICS
# ============================================================

def build_market_analysis(
    postings: list,
    batch_results: list[BatchAnalysis],
    target_currency: str = "INR",
    target_period: str = "annual",
    currency_rates: Optional[dict] = None,
    now: Optional[datetime] = None
) -> MarketAnalysis:

    currency_rates = currency_rates or {
        target_currency.upper(): 1.0
    }

    jobs_by_id = {}
    for index, posting in enumerate(postings):
        job = to_dict(posting)
        job_id = get_job_id(job, index)
        jobs_by_id[job_id] = job
    relevant_job_ids = set()

    for batch in batch_results:
        for item in batch.jobs:
            if item.is_relevant:
                relevant_job_ids.add(item.job_id)

    relevant_job_ids.intersection_update(jobs_by_id)
    relevant_postings = [job for job_id, job in jobs_by_id.items() if job_id in relevant_job_ids]
    demand = calculate_demand(relevant_postings, now=now)
    compensation = calculate_compensation(relevant_postings, target_currency=target_currency, target_period=target_period, currency_rates=currency_rates)

    skills = aggregate_skills(relevant_job_ids, batch_results)
    limitations = []
    if not relevant_postings:
        limitations.append("No relevant postings were identified.")
    if demand.undated_postings:
        limitations.append(f"{demand.undated_postings} postings have no usable posting date.")
    if relevant_postings and compensation.disclosed_postings == 0:
        limitations.append("No observed salary information was available in the retrieved relevant listings.")
    elif compensation.disclosed_postings and not compensation.sample_count:
        limitations.append("Reported salary information was available, but no salary observations could be normalized.")
    if any(not (job.get("company") or "").strip() for job in relevant_postings):
        limitations.append("Listings with unnamed employers were excluded from employer rankings.")
    if compensation.excluded_postings:
        limitations.append(f"{compensation.excluded_postings} postings contained salary data that could not be normalized.")

    return MarketAnalysis(
        total_analyzed_postings=len(postings),
        total_relevant_postings=len(relevant_postings),
        relevant_job_ids=sorted(relevant_job_ids),
        demand=demand,
        compensation=compensation,
        skills=skills,
        data_limitations=limitations
    )




# ============================================================
# GENERATE FINAL MARKET BRIEF
# ============================================================

async def generate_market_brief(hiring_requirements: dict, market_analysis: MarketAnalysis, structured_llm, questions_and_answers: Optional[list] = None) -> MarketBrief:


    prompt = ChatPromptTemplate.from_messages([
        ("system", MARKET_BRIEF_SYSTEM_PROMPT),
        (
            "human",
            """
            ORIGINAL HIRING REQUIREMENTS:

            {hiring_requirements}

            AGGREGATED MARKET ANALYSIS:

            {market_analysis}

            CLARIFICATION QUESTIONS AND ANSWERS:

            {questions_and_answers}
            """
        )
    ])

    chain = prompt | structured_llm

    payload = {
        "hiring_requirements": json.dumps(hiring_requirements, ensure_ascii=False, default=str),
        "market_analysis": market_analysis.model_dump_json(indent=2),
        "questions_and_answers": json.dumps(questions_and_answers or [], ensure_ascii=False, default=str),
    }
    for attempt in range(2):
        try:
            brief = MarketBrief.model_validate(await chain.ainvoke(payload))
            if not brief.insights or brief.hiring_outlook is None:
                raise ValueError("A populated brief requires insights and a hiring outlook.")
            validate_insight_evidence(brief, market_analysis)
            return brief
        except (ValueError, OutputParserException):
            if attempt == 1:
                raise
            payload["market_analysis"] += (
                "\nRecheck every evidence metric, label, and count against these figures."
            )


def validate_insight_evidence(brief: MarketBrief, analysis: MarketAnalysis) -> None:
    counts = {
        "relevant_postings": analysis.total_relevant_postings,
        "recent_7_days": analysis.demand.recent_7_days,
        "recent_30_days": analysis.demand.recent_30_days,
        "recent_90_days": analysis.demand.recent_90_days,
        "normalized_salaries": analysis.compensation.sample_count,
        "salary_disclosures": analysis.compensation.disclosed_postings,
    }
    ranked_counts = {
        "employer": {item.company: item.posting_count for item in analysis.demand.top_employers},
        "skill": {item.skill: item.posting_count for item in analysis.skills},
    }
    levels = {"Low": 0, "Medium": 1, "High": 2}
    for insight in brief.insights:
        metric = insight.evidence_metric
        if metric in ranked_counts:
            actual = ranked_counts[metric].get(insight.evidence_label)
        else:
            actual = counts[metric] if insight.evidence_label is None else None
        if actual != insight.evidence_count or not 1 <= insight.evidence_count <= analysis.total_relevant_postings:
            raise ValueError("Brief evidence does not match the supplied metrics.")
        maximum_confidence = 2 if actual >= 20 else 1 if actual >= 5 else 0
        if levels[insight.confidence] > maximum_confidence:
            raise ValueError("Brief confidence exceeds the evidence threshold.")
    if analysis.compensation.sample_count == 0:
        brief.recommendations.salary_band = "Insufficient normalized salary data to recommend a range."



def attach_posting_evidence(brief: MarketBrief, analysis: MarketAnalysis, postings: list, batches: list[BatchAnalysis],*, now: datetime, currency_rates: dict | None = None) -> None:
    relevant_ids = set(analysis.relevant_job_ids)
    relevant = {}
    for index, posting in enumerate(postings):
        job = to_dict(posting)
        job_id = get_job_id(job, index)
        if job_id in relevant_ids:
            relevant[job_id] = job
    skills_by_id = {
        result.job_id: {canonical_skill(skill).casefold() for skill in result.skills}
        for batch in batches for result in batch.jobs
        if result.job_id in relevant
    }
    compensation = analysis.compensation
    rates = currency_rates or {}
    observations = []
    for job_id, job in relevant.items():
        bounds = normalized_salary_bounds(job, compensation.currency, compensation.period, rates)
        if bounds is None:
            continue
        low, high = bounds
        observations.append(
            SalaryObservation(job_id=job_id, normalized_min=low, normalized_max=high, midpoint=(low + high) / 2)
        )
    brief._compensation_audit = CompensationAudit(metrics=compensation, observations=observations, data_limitations=analysis.data_limitations)
    
    for insight in brief.insights:
        metric = insight.evidence_metric
        label = insight.evidence_label or ""
        examples = []
        for job_id, job in relevant.items():
            if metric == "skill":
                matches = label.casefold() in skills_by_id.get(job_id, set())
            elif metric == "employer":
                matches = (job.get("company") or "").strip() == label
            elif metric == "salary_disclosures":
                matches = has_salary_disclosure(job)
            elif metric == "normalized_salaries":
                matches = normalized_salary_bounds(job, compensation.currency, compensation.period, rates) is not None
            elif metric.startswith("recent_"):
                age = posting_age_days(job, now)
                matches = age is not None and 0 <= age <= int(metric.split("_")[1])
            else:
                matches = True
            if not matches:
                continue
            url = job.get("job_url")
            if url:
                try:
                    parsed = urlsplit(url)
                    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
                        url = None
                except ValueError:
                    url = None
            examples.append(PostingEvidence(
                job_id=job_id,
                title=job.get("title") or "Untitled posting",
                company=job.get("company"),
                source=job.get("source") or "Unknown",
                job_url=url or None,
            ))
            if len(examples) == 3:
                break
        insight.posting_evidence = examples


def format_posting_reference(posting: PostingEvidence) -> str:
    label = " ".join(f"{posting.title} ({posting.source}, ID {posting.job_id})".split())
    escaped = re.sub(r"([\\`*_{}\[\]<>])", r"\\\1", label)
    if not posting.job_url:
        return escaped
    url = quote(posting.job_url, safe=":/?&=+#%@;,$!~*'[]-._")
    return f"[{escaped}]({url})"


def insufficient_evidence_brief(hiring_requirements: dict) -> MarketBrief:
    return MarketBrief(
        summary="The search found no postings that could support a market assessment. "
                "Demand, compensation, and hiring difficulty could not be estimated from this run.",
        insights=[],
        recommendations=MarketRecommendations(
            suggested_job_title=hiring_requirements.get("role", "Requested role"),
            salary_band="Insufficient normalized salary data to recommend a range.",
            top_skills=[],
        ),
        hiring_outlook=None,
        run_notes=[],
    )


# ============================================================
# MARKDOWN FORMATTER
# ============================================================

def format_market_brief_markdown(brief: MarketBrief, analysis: MarketAnalysis) -> str:

    lines = []
    lines.append("# Talent Market Brief\n")
    lines.append("## Summary\n")
    lines.append(brief.summary + "\n")
    lines.append("## Market Overview\n")
    lines.append(f"- Total analyzed postings: {analysis.total_analyzed_postings}")

    lines.append(f"- Relevant postings: {analysis.total_relevant_postings}")
    lines.append(f"- Posted in last 7 days: {analysis.demand.recent_7_days}")
    lines.append(f"- Posted in last 30 days: {analysis.demand.recent_30_days}")

    lines.append(f"- Posted in last 90 days: {analysis.demand.recent_90_days}\n")
    lines.append("## Top Hiring Employers\n")
    for employer in analysis.demand.top_employers:
        lines.append(f"- {employer.company}: {employer.posting_count} postings")

    lines.append("\n## Compensation\n")
    comp = analysis.compensation
    lines.append(f"- Salary disclosure rate: {comp.disclosure_rate}% ({comp.disclosed_postings}/{analysis.total_relevant_postings})")
    lines.append(f"- Currency and period: {comp.currency}, {comp.period}")
    lines.append(f"- Usable salary observations: {comp.sample_count}")

    if comp.sample_count:
        lines.append(f"- Observed salary range: {comp.observed_min:,.2f} - {comp.observed_max:,.2f}")
        lines.append(f"- Median salary midpoint: {comp.median_midpoint:,.2f}")
        lines.append(f"- Middle 50% salary midpoint range: {comp.q1_midpoint:,.2f} - {comp.q3_midpoint:,.2f}")
    else:
        lines.append("- Insufficient normalized salary data.")

    lines.append("\n## Skills Mentioned in Relevant Listings\n")
    for skill in analysis.skills[:15]:
        lines.append(f"- {skill.skill}: {skill.posting_count} postings ({skill.percentage}%)")

    lines.append("\n## Insights\n")
    for index, insight in enumerate(brief.insights,start=1):
        lines.append(f"### {index}. {insight.finding}")
        lines.append(f"- Confidence: {insight.confidence}")
        metric = insight.evidence_metric.replace("_", " ")
        label = f" ({insight.evidence_label})" if insight.evidence_label else ""
        lines.append(f"- Evidence: {insight.evidence_count} postings from {metric}{label}")
        lines.append(insight.explanation)
        if insight.posting_evidence:
            lines.append("- Example listings: " + "; ".join(
                format_posting_reference(posting) for posting in insight.posting_evidence
            ))
        lines.append("")

    lines.append("\n## Recommendations\n")
    lines.append(f"- Suggested job title: {brief.recommendations.suggested_job_title}")
    lines.append(f"- Suggested salary band: {brief.recommendations.salary_band}")
    lines.append("- Top skills: "+ ", ".join(brief.recommendations.top_skills))
    lines.append("\n## Hiring Outlook\n")

    if brief.hiring_outlook is None:
        lines.append("Insufficient evidence to assess hiring difficulty.")
    else:
        lines.append(f"**{brief.hiring_outlook.category}** (Low confidence)")
        lines.append(brief.hiring_outlook.reason)
        lines.append("This outlook reflects posting activity in the retrieved sample. Candidate supply and time-to-fill were not measured.")
    lines.append("\n## Run Notes\n")
    for note in brief.run_notes:
        lines.append(f"- {note}")

    if analysis.data_limitations:
        lines.append("\n## Data Limitations\n")
        for limitation in analysis.data_limitations:
            lines.append(f"- {limitation}")

    return "\n".join(lines)


# ============================================================
# MAIN ENTRY POINT
# ============================================================

async def analyze_market(postings: list,hiring_requirements: dict,llm_batch, llm_market,target_currency: str="INR",target_period: str = "annual",currency_rates: Optional[dict] = None,questions_and_answers: Optional[list] = None,batch_size: int = DEFAULT_BATCH_SIZE) -> dict:
    """
    Complete market analysis pipeline.
    Returns:
        - batch_results
        - market_analysis
        - market_brief
        - json
        - markdown
    """

    # Step 1: Analyze postings in batches.
    batch_results = await analyze_all_batches(postings=postings, hiring_requirements=hiring_requirements, llm=llm_batch, batch_size=batch_size)

    # Step 2: Aggregate deterministic metrics.
    reference_time = datetime.now(timezone.utc)
    market_analysis = build_market_analysis(
        postings=postings,
        batch_results=batch_results,
        target_currency=target_currency,
        target_period=target_period,
        currency_rates=currency_rates,
        now=reference_time,
    )

    # Step 3: Generate final brief.
    market_brief = await generate_market_brief(hiring_requirements=hiring_requirements, market_analysis=market_analysis, llm=llm_market, questions_and_answers=questions_and_answers)

    attach_posting_evidence(
        market_brief, market_analysis, postings, batch_results, now=reference_time, currency_rates=currency_rates
    )

    # Step 4: Generate both output formats.
    json_output = market_brief.model_dump_json(indent=2)
    markdown_output = format_market_brief_markdown(brief=market_brief, analysis=market_analysis)
    return {
        "batch_results": batch_results,
        "market_analysis": market_analysis,
        "market_brief": market_brief,
        "json": json_output,
        "markdown": markdown_output
    }


# ============================================================
# SAVE OUTPUTS
# ============================================================

def save_market_outputs(result: dict,output_directory: str = "market_reports"):

    output_path = Path(output_directory)
    output_path.mkdir(parents=True,exist_ok=True)
    json_path = output_path / "market_brief.json"
    markdown_path = output_path / "market_brief.md"
    analysis_path = output_path / "market_analysis.json"

    json_path.write_text(result["json"],encoding="utf-8")
    markdown_path.write_text(result["markdown"],encoding="utf-8")
    analysis_path.write_text(result["market_analysis"].model_dump_json(indent=2), encoding="utf-8")

    return {
        "json_path": str(json_path),
        "markdown_path": str(markdown_path),
        "analysis_path": str(analysis_path)
    }
