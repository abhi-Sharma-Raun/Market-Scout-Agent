from typing import Literal
import requests
from langchain_core.messages import HumanMessage
from ..config import settings
from . import schemas

REQUEST_TIMEOUT = (5, 20)
ADZUNA_PAGE_SIZE = 50
ADZUNA_MARKETS = {
    "at": ("Austria", "EUR"),
    "au": ("Australia", "AUD"),
    "be": ("Belgium", "EUR"),
    "br": ("Brazil", "BRL"),
    "ca": ("Canada", "CAD"),
    "ch": ("Switzerland", "CHF"),
    "de": ("Germany", "EUR"),
    "es": ("Spain", "EUR"),
    "fr": ("France", "EUR"),
    "gb": ("United Kingdom", "GBP"),
    "in": ("India", "INR"),
    "it": ("Italy", "EUR"),
    "mx": ("Mexico", "MXN"),
    "nl": ("Netherlands", "EUR"),
    "nz": ("New Zealand", "NZD"),
    "pl": ("Poland", "PLN"),
    "sg": ("Singapore", "SGD"),
    "us": ("United States", "USD"),
    "za": ("South Africa", "ZAR"),
}
COUNTRY_NAMES = {
    name.casefold(): code for code, (name, _) in ADZUNA_MARKETS.items()
}
COUNTRY_NAMES.update({
    "uk": "gb", "united states of america": "us", "usa": "us",
})


def _country_code(value: str) -> str | None:
    value = value.strip().casefold()
    return COUNTRY_NAMES.get(value, value if value in ADZUNA_MARKETS else None)


def _adzuna_location(plan: schemas.SearchPlan) -> tuple[str, dict[str, str]]:
    location = plan.location.strip()
    if not location:
        raise ValueError("Search plan location cannot be blank.")

    if plan.location_scope == "country":
        country = _country_code(location)
        if country is None:
            raise ValueError(f"Adzuna does not support the country {location!r}.")
        return country, {}

    # Only interpret country names or unambiguous aliases after a comma.
    # A two-letter suffix can be a state or province abbreviation, such as IN.
    locality, separator, suffix = location.rpartition(",")
    country = COUNTRY_NAMES.get(suffix.strip().casefold()) if separator else None
    if country is None:
        country = _country_code(settings.adzuna_country_code or "")
    else:
        location = locality.strip()
    if country is None:
        raise ValueError("Specify the country in the location or set ADZUNA_COUNTRY_CODE.")
    if not location:
        raise ValueError("Search plan must include a city or region.")

    if plan.location_scope == "region":
        return country, {"location1": location}
    return country, {"where": location}


def _get_adzuna_page(country: str, page: int, params: dict) -> dict:
    try:
        response = requests.get(
            f"https://api.adzuna.com/v1/api/jobs/{country}/search/{page}",
            params=params,
            timeout=REQUEST_TIMEOUT,
        )
        response.raise_for_status()
    except requests.HTTPError as exc:
        status = exc.response.status_code if exc.response is not None else "unknown"
        # Requests includes the authenticated query string in HTTP error messages.
        raise RuntimeError(f"Adzuna search failed (HTTP {status}).") from None
    except requests.RequestException:
        raise RuntimeError("Could not reach the Adzuna search API.") from None

    try:
        payload = response.json()
    except ValueError:
        raise RuntimeError("Adzuna returned invalid JSON.") from None
    if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
        raise RuntimeError("Adzuna returned an invalid search payload.")
    return payload


def _adzuna_posting(job: dict, country: str, query: str) -> schemas.JobPosting:
    salary_is_observed = str(job.get("salary_is_predicted")).lower() in {"0", "false"}
    salary_min = job.get("salary_min") if salary_is_observed else None
    salary_max = job.get("salary_max") if salary_is_observed else None
    has_salary = salary_min is not None or salary_max is not None
    return schemas.JobPosting(
        job_id=str(job["id"]),
        title=job["title"],
        company=(job.get("company") or {}).get("display_name"),
        location=(job.get("location") or {}).get("display_name"),
        description=job.get("description"),
        employment_type=job.get("contract_time"),
        contract_type=job.get("contract_type"),
        salary_min=salary_min,
        salary_max=salary_max,
        currency=ADZUNA_MARKETS[country][1] if has_salary else None,
        posted_date=job.get("created"),
        job_url=job.get("redirect_url"),
        source="adzuna",
        matched_query=query,
    )


def adzuna_search(search_plan: schemas.SearchPlan) -> list[schemas.JobPosting]:
    ordered_queries = sorted(search_plan.queries, key=lambda query: query.priority != "primary")
    query_texts = (item.query.strip() or item.target_role.strip() for item in ordered_queries)
    active_queries = list(dict.fromkeys(filter(None, query_texts)))
    if not active_queries:
        return []
    if not settings.adzuna_app_id or not settings.adzuna_app_key:
        raise ValueError("Set ADZUNA_APP_ID and ADZUNA_APP_KEY to use Adzuna.")
    country, location_params = _adzuna_location(search_plan)
    page_size = min(ADZUNA_PAGE_SIZE, search_plan.target_postings)
    params = {
        "app_id": settings.adzuna_app_id,
        "app_key": settings.adzuna_app_key,
        "results_per_page": page_size,
        "max_days_old": search_plan.date_range_days,
        "what_exclude": " ".join(search_plan.excluded_keywords or []) or None,
        "sort_by": "relevance",
        **location_params,
    }
    postings: dict[str, schemas.JobPosting] = {}
    previous_pages: dict[str, tuple[str, ...]] = {}
    page = 1
    while active_queries:
        next_queries = []
        for query in active_queries:
            payload = _get_adzuna_page(country, page, {**params, "what": query})
            jobs = payload["results"]
            page_ids = tuple(str(job["id"]) for job in jobs)
            if page_ids == previous_pages.get(query):
                continue
            previous_pages[query] = page_ids
            for job_id, job in zip(page_ids, jobs):
                if job_id not in postings:
                    postings[job_id] = _adzuna_posting(job, country, query)
                    if len(postings) == search_plan.target_postings:
                        return list(postings.values())
            total = payload.get("count")
            if len(jobs) == page_size and (not isinstance(total, int) or page * page_size < total):
                next_queries.append(query)
        active_queries = next_queries
        page += 1
    return list(postings.values())


def jobspipe_search(search_plan: schemas.SearchPlan) -> list[schemas.JobPosting]:
    titles = list(dict.fromkeys(query.target_role for query in search_plan.queries))
    if not titles:
        return []
    if not settings.jobspipe_api_key:
        raise ValueError("Set JOBSPIPE_API_KEY to use JobsPipe.")
    filters = {
        "job_title_or": titles,
        "posted_at_max_age_days": search_plan.date_range_days,
        "limit": search_plan.target_postings,
        "include_total_results": True,
    }
    location = search_plan.location.strip()
    country = _country_code(location) if search_plan.location_scope == "country" else None
    if search_plan.location_scope == "country" and len(location) == 2 and location.isascii() and location.isalpha():
        country = country or location
    if country:
        filters["job_country_code_or"] = [country.upper()]
    elif location:
        filters["job_location_or"] = [location]

    work_arrangement = {"remote only": "remote", "hybrid": "hybrid", "on-site only": "onsite",}.get(search_plan.work_mode)
    if work_arrangement:
        filters["work_arrangement_or"] = [work_arrangement]

    response = requests.post(
        "https://api.jobspipe.dev/v1/jobs/search",
        headers={"Authorization": f"Bearer {settings.jobspipe_api_key}"},
        json=filters,
        timeout=REQUEST_TIMEOUT,
    )
    response.raise_for_status()
    return [_jobspipe_posting(job) for job in response.json()["data"]]


def _jobspipe_posting(job: dict) -> schemas.JobPosting:
    sources = job.get("sources") or []
    source = sources[0] if sources else {}
    work_mode = {
        "remote": "remote only", "onsite": "on-site only", "hybrid": "hybrid",
    }.get(job.get("work_arrangement"))
    if work_mode is None:
        if job.get("hybrid") is True:
            work_mode = "hybrid"
        elif job.get("remote") is True:
            work_mode = "remote only"

    has_observed_salary = job.get("salary_type") != "estimated" and (
        job.get("min_annual_salary") is not None or job.get("max_annual_salary") is not None
    )
    employment_type = ", ".join(job.get("employment_statuses") or []) or job.get("employment")
    return schemas.JobPosting(
        job_id=str(job["id"]),
        title=job["job_title"],
        company=job.get("company"),
        location=job.get("location"),
        description=job.get("description"),
        employment_type=employment_type,
        seniority=job.get("seniority"),
        work_mode=work_mode,
        salary_min=job.get("min_annual_salary") if has_observed_salary else None,
        salary_max=job.get("max_annual_salary") if has_observed_salary else None,
        currency=job.get("salary_currency") if has_observed_salary else None,
        salary_period="annual" if has_observed_salary else None,
        posted_date=job.get("date_posted"),
        job_url=job.get("source_url") or job.get("url") or source.get("url"),
        source=source.get("provider") or "jobspipe",
    )


def prepare_job_desc(msgs: list[HumanMessage], clarification_tries: int):
    final_msg = ' '.join([msg.content for msg in msgs if isinstance(msg, HumanMessage)])
    return f""""
        Job Description: {final_msg}
        Clarification_tries: {clarification_tries}"""


def prepare_initial_state(job_desc: str):
    return {
        "job_description": [HumanMessage(content=job_desc)],
        "clarification_tries": 0,
        "clarity": None,
        "search_instructions": None,
        "search_plan": None,
        "search_retries_remaining": None,
        "search_results": None
    }


class JobClient:
    def __init__(self, search_api: Literal["adzuna", "jobspipe"]):
        self.seach_api = search_api

    def search(self, plan: schemas.SearchPlan) -> list[schemas.JobPosting]:
        if self.seach_api == "adzuna":
            return adzuna_search(plan)
        if self.seach_api == "jobspipe":
            return jobspipe_search(plan)
        raise ValueError("Incorrect api name")
        