from time import sleep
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
        raise SearchConfigurationError("Search plan location cannot be blank.")

    if plan.location_scope == "country":
        country = _country_code(location)
        if country is None:
            raise SearchConfigurationError(f"Adzuna does not support the country {location!r}.")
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
        raise SearchConfigurationError("Specify the country in the location or set ADZUNA_COUNTRY_CODE.")
    if not location:
        raise SearchConfigurationError("Search plan must include a city or region.")

    if plan.location_scope == "region":
        return country, {"location1": location}
    return country, {"where": location}


class ScoutError(RuntimeError):
    """A failure that can be shown in the scout UI."""


class JobSearchError(ScoutError):
    """A provider error with credentials and provider payloads removed."""


class SearchConfigurationError(JobSearchError):
    """The search plan or required provider settings are incomplete."""


def market_currency(plan: schemas.SearchPlan, provider: str | None = None) -> str | None:
    if plan.location_scope == "country":
        country = _country_code(plan.location)
    else:
        country = COUNTRY_NAMES.get(plan.location.rsplit(",", 1)[-1].strip().casefold())
        if country is None and (provider or settings.job_search_provider) == "adzuna":
            country = _country_code(settings.adzuna_country_code or "")
    return ADZUNA_MARKETS[country][1] if country else None


def _request_provider(method: str, url: str, provider: str, **kwargs) -> dict:
    for attempt in range(2):
        delay = 1
        try:
            response = requests.request(method, url, timeout=REQUEST_TIMEOUT, **kwargs)
            response.raise_for_status()
        except (requests.Timeout, requests.ConnectionError):
            message = f"{provider} timed out or could not be reached."
        except requests.HTTPError as exc:
            response = exc.response
            status = response.status_code if response is not None else None
            if status is None or (status not in {408, 429} and not 500 <= status <= 599):
                raise JobSearchError(f"{provider} rejected the search (HTTP {status or 'unknown'}).") from None
            if status == 429:
                message = f"{provider} rate limit exceeded (429). Wait and try again."
            elif status == 503:
                message = f"{provider} is temporarily unavailable (503). Try again in a few minutes."
            else:
                message = f"{provider} temporarily rejected the search (HTTP {status})."
            retry_after = response.headers.get("Retry-After")
            if retry_after:
                if not retry_after.isdecimal() or int(retry_after) > 5:
                    raise JobSearchError(message) from None
                delay = int(retry_after)
        except requests.RequestException:
            raise JobSearchError(f"{provider} request could not be completed.") from None
        else:
            try:
                payload = response.json()
            except ValueError:
                raise JobSearchError(f"{provider} returned invalid JSON.") from None
            if not isinstance(payload, dict):
                raise JobSearchError(f"{provider} returned an invalid search payload.")
            return payload

        if attempt == 1:
            raise JobSearchError(message)
        sleep(delay)


def _get_adzuna_page(country: str, page: int, params: dict) -> dict:
    payload = _request_provider(
        "GET", f"https://api.adzuna.com/v1/api/jobs/{country}/search/{page}", "Adzuna", params=params
    )
    if not isinstance(payload.get("results"), list):
        raise JobSearchError("Adzuna returned an invalid search payload.")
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


def adzuna_search(search_plan: schemas.SearchPlan, *, app_id: str | None = None, api_key: str | None = None) -> list[schemas.JobPosting]:
    active_queries = search_terms(search_plan, "adzuna")
    if not active_queries:
        return []
    app_id = app_id if app_id is not None else settings.adzuna_app_id
    api_key = api_key if api_key is not None else settings.adzuna_app_key
    if not app_id or not api_key:
        raise SearchConfigurationError("Set ADZUNA_APP_ID and ADZUNA_APP_KEY to use Adzuna.")
    country, location_params = _adzuna_location(search_plan)
    page_size = min(ADZUNA_PAGE_SIZE, search_plan.target_postings)
    params = {
        "app_id": app_id,
        "app_key": api_key,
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


def search_terms(plan: schemas.SearchPlan, provider: str) -> tuple[str, ...]:
    if provider == "jobspipe":
        return tuple(dict.fromkeys(
            query.target_role.strip() for query in plan.queries if query.target_role.strip()
        ))
    return tuple(dict.fromkeys(
        query.query.strip() or query.target_role.strip()
        for query in sorted(plan.queries, key=lambda query: query.priority != "primary")
        if query.query.strip() or query.target_role.strip()
    ))


def jobspipe_search(search_plan: schemas.SearchPlan, *, api_key: str | None = None) -> list[schemas.JobPosting]:
    titles = search_terms(search_plan, "jobspipe")
    if not titles:
        return []
    api_key = api_key if api_key is not None else settings.jobspipe_api_key
    if not api_key:
        raise SearchConfigurationError("Set JOBSPIPE_API_KEY to use JobsPipe.")
    filters = {
        "job_title_or": list(titles),
        "posted_at_max_age_days": search_plan.date_range_days,
        "limit": min(100, search_plan.target_postings),
    }
    exclusions = list(dict.fromkeys(term.strip() for term in search_plan.excluded_keywords or [] if term.strip()))
    if exclusions:
        filters["job_title_not"] = exclusions
    location = search_plan.location.strip()
    country = _country_code(location) if search_plan.location_scope == "country" else None
    if search_plan.location_scope == "country" and len(location) == 2 and location.isascii() and location.isalpha():
        country = country or location
    if search_plan.location_scope != "country":
        locality, separator, suffix = location.rpartition(",")
        if separator:
            country = COUNTRY_NAMES.get(suffix.strip().casefold())
            if country and locality.strip():
                location = locality.strip()
    if country:
        filters["job_country_code_or"] = [country.upper()]
    if location and (not country or search_plan.location_scope != "country"):
        filters["job_location_or"] = [location]

    work_arrangement = {
        "remote only": "remote", "hybrid": "hybrid", "on-site only": "onsite",
    }.get(search_plan.work_mode)
    if work_arrangement:
        filters["work_arrangement_or"] = [work_arrangement]

    postings: dict[str, schemas.JobPosting] = {}
    cursors: set[str] = set()
    while True:
        payload = _request_provider(
            "POST", "https://api.jobspipe.dev/v1/jobs/search", "JobsPipe",
            headers={"Authorization": f"Bearer {api_key}"},
            json=filters,
        )
        jobs = payload.get("data")
        if not isinstance(jobs, list):
            raise JobSearchError("JobsPipe returned an invalid search payload.")
        for item in jobs:
            posting = _jobspipe_posting(item)
            postings.setdefault(posting.job_id, posting)
            if len(postings) == search_plan.target_postings:
                return list(postings.values())
        cursor = (payload.get("metadata") or {}).get("next_cursor")
        if not cursor or cursor in cursors:
            return list(postings.values())
        cursors.add(cursor)
        filters = {**filters, "cursor": cursor}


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

    observed = job.get("salary_type") != "estimated"
    salary_min = job.get("min_annual_salary") if observed else None
    salary_max = job.get("max_annual_salary") if observed else None
    salary_text = job.get("salary_string") if observed else None
    has_numeric_salary = salary_min is not None or salary_max is not None
    employment_type = ", ".join(job.get("employment_statuses") or []) or job.get("employment")
    return schemas.JobPosting(
        job_id=str(job["id"]),
        title=job["job_title"],
        company=job.get("company"),
        location=job.get("location"),
        description=job.get("description"),
        employment_type=employment_type,
        seniority=job.get("seniority"),
        experience_years_min=job.get("experience_years_min"),
        experience_years_max=job.get("experience_years_max"),
        experience_text=job.get("experience_text"),
        work_mode=work_mode,
        salary_min=salary_min,
        salary_max=salary_max,
        salary_text=salary_text,
        salary_source=job.get("salary_source") if has_numeric_salary or salary_text else None,
        currency=job.get("salary_currency") if has_numeric_salary else None,
        salary_period="annual" if has_numeric_salary else None,
        posted_date=job.get("date_posted"),
        job_url=job.get("source_url") or job.get("url") or source.get("url"),
        source=source.get("provider") or "jobspipe",
    )


def prepare_job_desc(msgs: list[HumanMessage], clarification_tries: int) -> str:
    text = "\n".join(str(msg.content) for msg in msgs)
    return f"Job Description: {text}\nClarification_tries: {clarification_tries}"


def prepare_initial_state(job_desc: str):
    return {"job_description": [HumanMessage(content=job_desc)]}


class JobClient:
    def __init__(self, search_api: Literal["adzuna", "jobspipe"], *, api_key: str | None = None, app_id: str | None = None):
        self.search_api = search_api
        self._api_key = api_key
        self._app_id = app_id

    def search(self, plan: schemas.SearchPlan) -> list[schemas.JobPosting]:
        try:
            if self.search_api == "adzuna":
                return adzuna_search(plan, app_id=self._app_id, api_key=self._api_key)
            if self.search_api == "jobspipe":
                return jobspipe_search(plan, api_key=self._api_key)
        except (ValueError, TypeError, KeyError, AttributeError):
            raise JobSearchError("The jobs provider returned malformed posting data.") from None
        raise SearchConfigurationError("Select Adzuna or JobsPipe as the search provider.")
