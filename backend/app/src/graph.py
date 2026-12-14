import asyncio
import json
from functools import lru_cache
from datetime import datetime, timezone
from typing import Literal, TypedDict

from langchain_core.exceptions import OutputParserException
from langchain_core.messages import HumanMessage, ToolMessage
from langchain_core.tools import tool
from langchain_google_genai import ChatGoogleGenerativeAI
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg_pool import AsyncConnectionPool
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from ..config import settings
from . import schemas, utils
from .job_search_results_analysis import (
    analyze_all_batches,
    attach_posting_evidence,
    build_market_analysis,
    generate_market_brief,
    insufficient_evidence_brief,
    format_market_brief_markdown,
)
from .prompts import clarity_checker, search_plan, search_refinement_prompt

MAX_SEARCH_ATTEMPTS = 3
DEFAULT_SEARCH_CONFIG = {"date_range_days": 30, "target_postings": 100, "max_queries": 5}
APPROVED_FILTERS = (
    "location", "location_scope", "seniority", "work_mode",
    "required_skills", "excluded_keywords", "target_postings",
)


class Clarification(TypedDict):
    questions: list[str]
    answer: str


class PlanReview(TypedDict):
    plan: schemas.SearchPlan
    action: Literal["approve", "revise"]
    feedback: str | None


class SearchAttempt(TypedDict):
    plan: schemas.SearchPlan
    retrieved: int
    new_postings: int
    error: str | None


class State(TypedDict, total=False):
    job_description: list[HumanMessage]
    clarity: schemas.ClarityAssesment
    clarifications: list[Clarification]
    search_plan: schemas.SearchPlan
    search_tool_call: dict
    search_plan_reviews: list[PlanReview]
    approved_search_plan: schemas.SearchPlan
    search_attempts: list[SearchAttempt]
    search_results: list[schemas.JobPosting]
    batch_results: list[schemas.BatchAnalysis]
    market_analysis: dict
    market_brief: dict
    market_brief_markdown: str
    market_brief_json: str


def make_search_tool(job_client):
    @tool(args_schema=schemas.SearchPlan, response_format="content_and_artifact")
    async def search_jobs(**arguments):
        """Find published job postings using the approved role, location, and query filters."""
        plan = schemas.SearchPlan.model_validate(arguments)
        postings = await asyncio.to_thread(job_client.search, plan)
        return f"Retrieved {len(postings)} postings.", [
            posting.model_dump(mode="json") for posting in postings
        ]

    return search_jobs


def make_assess_clarity_node(llm):
    structured = llm.with_structured_output(schemas.ClarityAssesment, method="json_schema")

    async def assess_clarity(state: State):
        clarified = state.get("clarifications", [])
        messages = [
            clarity_checker.assess_clarity_prompt,
            HumanMessage(content=utils.prepare_job_desc(state["job_description"], len(clarified))),
        ]
        for attempt in range(2):
            try:
                clarity = schemas.ClarityAssesment.model_validate(await structured.ainvoke(messages))
                if clarity.is_desc_clear:
                    info = clarity.hiring_info
                    if info is not None and info.role.strip() and info.location.strip():
                        return {"clarity": clarity}
                elif not clarified:
                    questions = [q.strip() for q in clarity.clarification_questions or [] if q.strip()]
                    if 1 <= len(questions) <= 3:
                        return {"clarity": clarity.model_copy(update={"clarification_questions": questions})}
            except (ValueError, OutputParserException):
                if attempt == 1:
                    break
        raise utils.ScoutError("The hiring request still needs a specific role and location. Start a new request with those details.")

    return assess_clarity


def clarify_request(state: State):
    questions = state["clarity"].clarification_questions or []
    answer = interrupt({"kind": "clarification", "questions": questions})
    if not isinstance(answer, str) or not answer.strip():
        raise utils.ScoutError("Provide a clarification answer before continuing.")
    return {
        "job_description": [*state["job_description"], HumanMessage(content=answer.strip())],
        "clarifications": [*state.get("clarifications", []), {"questions": questions, "answer": answer.strip()}],
    }


def review_search_plan(state: State):
    plan = state["search_plan"]
    history = state.get("search_plan_reviews", [])
    version = len(history) + 1
    decision = schemas.SearchPlanDecision.model_validate(interrupt({
        "kind": "search_plan_review",
        "review_version": version,
        "search_plan": plan.model_dump(mode="json"),
    }))
    if decision.review_version != version:
        raise utils.ScoutError("This search plan review no longer matches the current proposal.")
    update = {"search_plan_reviews": [*history, {
        "plan": plan, "action": decision.action, "feedback": decision.feedback,
    }]}
    if decision.action == "approve":
        update["approved_search_plan"] = plan
    return update


def effective_requirements(state: State) -> dict:
    info = state["clarity"].hiring_info.model_dump()
    approved = state["approved_search_plan"]
    info.update(
        location=approved.location,
        seniority=approved.seniority,
        work_mode=approved.work_mode,
        skills_required=", ".join(approved.required_skills),
    )
    return info


def make_planning_node(llm, search_jobs, provider, *, broaden=False):
    bound_model = llm.bind_tools([search_jobs], tool_choice=search_jobs.name)

    async def plan_search(state: State):
        info = state["clarity"].hiring_info
        reviews = state.get("search_plan_reviews", [])
        approved = state.get("approved_search_plan")
        context = {
            "hiring_requirements": info.model_dump(),
            "defaults": DEFAULT_SEARCH_CONFIG,
            "provider": provider,
            "previous_proposal": reviews[-1]["plan"].model_dump() if reviews else None,
            "review_feedback": reviews[-1]["feedback"] if reviews else None,
        }
        prompt = search_plan.search_plan_prompt
        if broaden:
            prompt = search_refinement_prompt.Search_refinement_prompt
            context.update(
                approved_plan=approved.model_dump(),
                latest_plan=state["search_plan"].model_dump(),
                max_date_range_days=max(90, approved.date_range_days),
                attempts=[{
                    "queries": utils.search_terms(entry["plan"], provider),
                    "retrieved": entry["retrieved"],
                    "new_postings": entry["new_postings"],
                    "error": entry["error"],
                } for entry in state["search_attempts"]],
                relevant_count=relevant_count(state),
                retrieved_title_sample=[posting.title for posting in state["search_results"][:12]],
            )

        messages = [prompt, HumanMessage(content=json.dumps(context, ensure_ascii=False))]
        for _ in range(2):
            try:
                message = await bound_model.ainvoke(messages)
                calls = message.tool_calls
                if len(calls) != 1 or calls[0]["name"] != search_jobs.name or not calls[0].get("id"):
                    raise ValueError("Call search_jobs exactly once.")
                plan = schemas.SearchPlan.model_validate(calls[0]["args"])
                if not plan.location.strip() or not 1 <= len(plan.queries) <= DEFAULT_SEARCH_CONFIG["max_queries"]:
                    raise ValueError("Supply a location and one to five queries.")
                if sum(query.priority == "primary" for query in plan.queries) != 1:
                    raise ValueError("Include exactly one primary query.")
                if any(not query.query.strip() or not query.target_role.strip() for query in plan.queries):
                    raise ValueError("Every query requires a title and search text.")
                if broaden:
                    if any(getattr(plan, key) != getattr(approved, key) for key in APPROVED_FILTERS):
                        raise ValueError("Preserve the approved filters and posting target.")
                    if not approved.date_range_days <= plan.date_range_days <= context["max_date_range_days"]:
                        raise ValueError("Keep the date range within the authorized window.")
                    terms = {term.casefold() for term in utils.search_terms(plan, provider)}
                    for entry in state["search_attempts"]:
                        previous = entry["plan"]
                        previous_terms = {term.casefold() for term in utils.search_terms(previous, provider)}
                        if plan.date_range_days == previous.date_range_days and terms == previous_terms:
                            raise ValueError("Change the effective provider search terms or date window instead of repeating a search.")
            except (ValueError, OutputParserException) as error:
                messages.append(HumanMessage(content=f"The proposal was invalid. {error} Submit a corrected tool call."))
                continue
            call = {**calls[0], "type": "tool_call", "args": plan.model_dump(mode="json")}
            return {"search_plan": plan, "search_tool_call": call}
        if broaden and any(entry["error"] is None for entry in state["search_attempts"]):
            return {"search_tool_call": {}}
        raise utils.ScoutError("The model could not produce a valid search plan. Try a more specific hiring request.")

    return plan_search


def make_execute_search_node(search_jobs):
    async def execute_search(state: State):
        plan = state["search_plan"]
        attempts = state.get("search_attempts", [])
        if len(attempts) >= MAX_SEARCH_ATTEMPTS or "approved_search_plan" not in state:
            raise RuntimeError("Search executed outside the approved workflow.")
        accumulated = {posting.job_id: posting for posting in state.get("search_results", [])}
        retrieved = 0
        before = len(accumulated)
        error = None
        try:
            response = await search_jobs.ainvoke(state["search_tool_call"])
            if not isinstance(response, ToolMessage):
                raise RuntimeError("The jobs tool did not return a tool result.")
            for item in response.artifact:
                posting = schemas.JobPosting.model_validate(item)
                retrieved += 1
                accumulated.setdefault(posting.job_id, posting)
        except utils.JobSearchError as exc:
            error = str(exc)
        return {
            "search_results": list(accumulated.values()),
            "search_attempts": [*attempts, {
                "plan": plan, "retrieved": retrieved, "new_postings": len(accumulated) - before, "error": error,
            }],
        }

    return execute_search


def make_assess_relevance_node(llm):
    classifier = llm.with_structured_output(schemas.BatchAnalysis, method="json_schema")

    async def assess_relevance(state: State):
        prior = state.get("batch_results", [])
        seen = {result.job_id for batch in prior for result in batch.jobs}
        new_postings = [posting for posting in state["search_results"] if posting.job_id not in seen]
        batches = await analyze_all_batches(
            new_postings, effective_requirements(state), classifier, start_batch_id=len(prior) + 1,
        )
        return {"batch_results": [*prior, *batches]}

    return assess_relevance


def relevant_count(state: State) -> int:
    return sum(result.is_relevant for batch in state.get("batch_results", []) for result in batch.jobs)


def search_results_router(state: State):
    attempts = state["search_attempts"]
    if (
        relevant_count(state) < state["approved_search_plan"].target_postings
        and len(attempts) < MAX_SEARCH_ATTEMPTS
        and attempts[-1]["error"] is None
    ):
        return "broaden_search"
    return "write_brief"


def make_write_brief_node(llm, provider):
    writer = llm.with_structured_output(schemas.MarketBrief, method="json_schema")

    async def write_brief(state: State):
        attempts = state["search_attempts"]
        if not any(entry["error"] is None for entry in attempts):
            raise utils.ScoutError(attempts[-1]["error"] or "The jobs provider could not complete a search.")
        requirements = effective_requirements(state)
        approved = state["approved_search_plan"]
        currency = requirements.get("currency") or utils.market_currency(approved, provider) or "INR"
        currency = currency.upper()
        reference_time = datetime.now(timezone.utc)
        analysis = build_market_analysis(
            state["search_results"], state["batch_results"],
            target_currency=currency, currency_rates={currency: 1.0}, now=reference_time,
        )
        notes = [
            f"Analyzed {analysis.total_analyzed_postings} unique postings across {len(attempts)} search attempts.",
            f"Search provider: {provider}. Posting counts reflect the retrieved sample.",
            f"Proposed plans reviewed: {len(state['search_plan_reviews'])}.",
        ]
        for i, entry in enumerate(attempts, 1):
            notes.append(
                f"Search attempt {i} ({entry['plan'].date_range_days}-day window): "
                f"{entry['retrieved']} retrieved, {entry['new_postings']} new."
            )
            if entry["error"]:
                notes.append(f"Search attempt {i}: {entry['error']}")
        notes.extend(
            f"Hiring clarification: {' / '.join(item['questions'])} Answer: {item['answer']}"
            for item in state.get("clarifications", [])
        )
        notes.extend(
            f"Search-plan feedback: {review['feedback']}"
            for review in state["search_plan_reviews"] if review["feedback"]
        )
        notes.extend(dict.fromkeys(
            f"Search assumptions: {entry['plan'].assumptions}"
            for entry in attempts if entry["plan"].assumptions.strip()
        ))
        if analysis.total_relevant_postings < approved.target_postings:
            notes.append(f"Found {analysis.total_relevant_postings} relevant postings against the target of {approved.target_postings}.")
        if analysis.compensation.excluded_postings:
            notes.append("Salary normalization uses known pay periods and the selected currency. No exchange rates were applied.")
        if not state["search_tool_call"]:
            notes.append("The model did not produce a valid further refinement. The brief uses the results already collected.")
        if analysis.total_relevant_postings == 0:
            brief = insufficient_evidence_brief(requirements)
        else:
            brief = await generate_market_brief(
                requirements, analysis, writer, questions_and_answers=state.get("clarifications", []),
            )
        attach_posting_evidence(
            brief, analysis, state["search_results"], state["batch_results"], now=reference_time
        )
        brief = brief.model_copy(update={"run_notes": list(dict.fromkeys([*notes, *brief.run_notes]))})
        return {
            "market_analysis": analysis.model_dump(mode="json"),
            "market_brief": brief.model_dump(mode="json"),
            "market_brief_markdown": format_market_brief_markdown(brief, analysis),
            "market_brief_json": brief.model_dump_json(indent=2),
        }

    return write_brief


def build_graph(llm1, llm2, llm3, job_client, checkpointer):
    search_jobs = make_search_tool(job_client)
    provider = job_client.search_api
    builder = StateGraph(State)
    builder.add_node("assess_clarity", make_assess_clarity_node(llm1))
    builder.add_node("clarify_request", clarify_request)
    builder.add_node("propose_plan", make_planning_node(llm2, search_jobs, provider))
    builder.add_node("review_plan", review_search_plan)
    builder.add_node("broaden_search", make_planning_node(llm2, search_jobs, provider, broaden=True))
    builder.add_node("execute_search", make_execute_search_node(search_jobs))
    builder.add_node("assess_relevance", make_assess_relevance_node(llm3))
    builder.add_node("write_brief", make_write_brief_node(llm3, provider))
    builder.add_edge(START, "assess_clarity")
    builder.add_conditional_edges(
        "assess_clarity", lambda state: "propose_plan" if state["clarity"].is_desc_clear else "clarify_request",
        ["propose_plan", "clarify_request"],
    )
    builder.add_edge("clarify_request", "assess_clarity")
    builder.add_edge("propose_plan", "review_plan")
    builder.add_conditional_edges(
        "review_plan", lambda state: "execute_search" if state["search_plan_reviews"][-1]["action"] == "approve" else "propose_plan",
        ["execute_search", "propose_plan"],
    )
    builder.add_edge("execute_search", "assess_relevance")
    builder.add_conditional_edges("assess_relevance", search_results_router, ["broaden_search", "write_brief"])
    builder.add_conditional_edges(
        "broaden_search", lambda state: "execute_search" if state["search_tool_call"] else "write_brief",
        ["execute_search", "write_brief"],
    )
    builder.add_edge("write_brief", END)
    return builder.compile(checkpointer=checkpointer)


def make_checkpointer(pool: AsyncConnectionPool) -> AsyncPostgresSaver:
    checkpoint_models = (
        HumanMessage, schemas.ClarityAssesment, schemas.SearchPlan,
        schemas.JobPosting, schemas.BatchAnalysis,
    )
    return AsyncPostgresSaver(pool, serde=JsonPlusSerializer(
        allowed_msgpack_modules=[(model.__module__, model.__name__) for model in checkpoint_models],
    ))


def create_scout_graph(
    job_client: utils.JobClient, *,
    checkpointer: AsyncPostgresSaver,
    gemini_api_key: str | None = None,
):
    models = [
        ChatGoogleGenerativeAI(
            model=settings.gemini_model, api_key=gemini_api_key or key, max_retries=2,
            temperature=0.01, thinking_level=level,
        )
        for key, level in (
            (settings.gemini_api_key1, "low"),
            (settings.gemini_api_key2, "medium"),
            (settings.gemini_api_key3, "medium"),
        )
    ]
    return build_graph(*models, job_client, checkpointer)



@lru_cache(maxsize=2)
def get_graph(checkpointer: AsyncPostgresSaver, provider: Literal["jobspipe", "adzuna"]):
    return create_scout_graph(utils.JobClient(provider), checkpointer=checkpointer)
