import asyncio
import logging
import os
import re
from contextlib import asynccontextmanager
from typing import Any
from uuid import uuid4

import socketio
from fastapi import FastAPI, HTTPException
from fastapi.encoders import jsonable_encoder
from fastapi.middleware.cors import CORSMiddleware
from google.genai.errors import APIError
from langchain_core.exceptions import ContextOverflowError, ModelRateLimitError
from langgraph.types import Command, StateSnapshot
from pydantic import BaseModel, ValidationError

from .config import settings
from .schemas import ReviewSearchPlanRequest, ResumeClarificationRequest, SessionResponse, StartScoutRequest
from .src.utils import ScoutError, prepare_initial_state

ScoutRequest = StartScoutRequest | ResumeClarificationRequest | ReviewSearchPlanRequest

logger = logging.getLogger(__name__)

CORS_ORIGINS = [
    origin.strip()
    for origin in os.getenv("SCOUT_ALLOWED_ORIGINS", "").split(",")
    if origin.strip()
]
THREAD_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,128}")
SESSION_EVENTS = {
    "running": "agent_status",
    "clarification_required": "clarification_required",
    "plan_review_required": "plan_review_required",
    "completed": "market_brief_ready",
    "error": "agent_error",
}

sio = socketio.AsyncServer(async_mode="asgi", cors_allowed_origins=CORS_ORIGINS or None)
sessions: dict[str, SessionResponse] = {}
run_tasks: set[asyncio.Task[None]] = set()


class SubscribeSessionRequest(BaseModel):
    thread_id: str


@asynccontextmanager
async def lifespan(_: FastAPI):
    try:
        yield
    finally:
        pending = tuple(run_tasks)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        await sio.shutdown()


fastapi_app = FastAPI(title="Talent Market Scout Backend", lifespan=lifespan)
if CORS_ORIGINS:
    fastapi_app.add_middleware(
        CORSMiddleware,
        allow_origins=CORS_ORIGINS,
        allow_methods=["GET", "POST"],
        allow_headers=["Content-Type"],
    )


def _room(thread_id: str) -> str:
    return f"scout:{thread_id}"


def _get_session(thread_id: str) -> SessionResponse:
    session = sessions.get(thread_id)
    if session is None:
        raise HTTPException(status_code=404, detail="Scout session not found.")
    return session


def _read_graph_result(thread_id: str, snapshot: StateSnapshot) -> SessionResponse:
    interrupts = [item for task in snapshot.tasks for item in task.interrupts]
    if interrupts:
        questions = []
        for item in interrupts:
            value = item.value
            if isinstance(value, dict):
                if value.get("kind") == "search_plan_review":
                    return SessionResponse(
                        thread_id=thread_id,
                        status="plan_review_required",
                        search_plan=value["search_plan"],
                        search_provider=settings.job_search_provider,
                        review_version=value["review_version"],
                    )
                value = value.get("questions")
            prompts = value if isinstance(value, list) else [value]
            questions.extend(
                prompt.strip() for prompt in prompts if isinstance(prompt, str) and prompt.strip()
            )
        if not questions:
            raise RuntimeError("The graph paused without returning clarification questions.")
        return SessionResponse(
            thread_id=thread_id, status="clarification_required", questions=questions
        )

    values = snapshot.values
    if snapshot.next or values.get("market_brief") is None:
        raise RuntimeError("The graph stopped before producing a market brief.")

    return SessionResponse(
        thread_id=thread_id,
        status="completed",
        market_brief=jsonable_encoder(values["market_brief"]),
        market_brief_markdown=values["market_brief_markdown"],
        market_brief_json=values["market_brief_json"],
        market_analysis=jsonable_encoder(values.get("market_analysis")),
    )


async def _publish(session: SessionResponse) -> None:
    payload = session.model_dump(mode="json")
    if session.status == "running":
        payload.update(stage="processing", message="Running Talent Market Scout...")
    try:
        await sio.emit(SESSION_EVENTS[session.status], payload, to=_room(session.thread_id))
    except Exception:
        logger.exception("Could not publish scout session %s", session.thread_id)


def _gemini_error_message(exc: Exception) -> str | None:
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, ContextOverflowError):
            return "Gemini input token limit exceeded. Start a new scout with a shorter request or a smaller search target."
        if isinstance(current, ModelRateLimitError):
            return "Gemini rate limit or quota exceeded (429). Wait and try again, or check your Gemini quota."
        if isinstance(current, APIError):
            if current.code == 429:
                return "Gemini free tier rate limit or quota exceeded (429). Wait and try again, or Clone the project and use your own gemini api key"
            if current.code == 503:
                return "Gemini is temporarily unavailable (503). Start a new scout in a few minutes."
            message = (current.message or "").lower()
            if current.code in {400, 413} and any(
                phrase in message for phrase in (
                    "token limit", "context window", "too many input tokens",
                    "exceeds the maximum number of tokens",
                )
            ):
                return "Gemini input token limit exceeded. Start a new scout with a shorter request or a smaller search target."
        current = current.__cause__ or current.__context__
    return None


async def _run_stage(
    thread_id: str,
    request: ScoutRequest,
    sid: str | None,
) -> None:
    if sid is not None:
        try:
            await sio.enter_room(sid, _room(thread_id))
        except Exception:
            logger.warning("Could not join scout session %s", thread_id, exc_info=True)

    await _publish(sessions[thread_id])
    try:
        # Load provider configuration on the first run so docs and health remain available.
        from .src.graph import get_graph

        graph = get_graph()

        config = {"configurable": {"thread_id": thread_id}}
        if isinstance(request, StartScoutRequest):
            graph_input = prepare_initial_state(request.job_description.strip())
        elif isinstance(request, ReviewSearchPlanRequest):
            graph_input = Command(resume=request.model_dump(mode="json", exclude={"thread_id"}))
        else:
            graph_input = Command(resume=request.answer.strip())

        await graph.ainvoke(graph_input, config=config)
        snapshot = await graph.aget_state(config)
        session = _read_graph_result(thread_id, snapshot)
    except ScoutError as exc:
        session = SessionResponse(thread_id=thread_id, status="error", error=str(exc))
    except Exception as exc:
        display_message = _gemini_error_message(exc)
        if display_message is None:
            logger.exception("Scout graph failed for thread %s", thread_id)
            display_message = "The scout run failed. Check the backend logs and start a new session."
        else:
            logger.warning("Scout thread %s stopped: %s", thread_id, display_message)
        session = SessionResponse(thread_id=thread_id, status="error", error=display_message)

    sessions[thread_id] = session
    await _publish(session)


def _submit(
    request: ScoutRequest, sid: str | None = None
) -> SessionResponse:
    if isinstance(request, StartScoutRequest):
        if not request.job_description.strip():
            raise HTTPException(status_code=422, detail="Job description cannot be blank.")
        thread_id = str(uuid4()) if request.thread_id is None else request.thread_id
        if not THREAD_ID_PATTERN.fullmatch(thread_id):
            raise HTTPException(status_code=422, detail="Invalid thread ID.")
        if thread_id in sessions:
            raise HTTPException(status_code=409, detail="Scout session already exists.")
    elif isinstance(request, ReviewSearchPlanRequest):
        thread_id = request.thread_id
        current = _get_session(thread_id)
        if current.status != "plan_review_required":
            raise HTTPException(status_code=409, detail="This session is not awaiting a search plan decision.")
        if current.review_version != request.review_version:
            raise HTTPException(status_code=409, detail="The search plan has changed. Review the latest proposal.")
    else:
        if not request.answer.strip():
            raise HTTPException(status_code=422, detail="Clarification answer cannot be blank.")
        thread_id = request.thread_id
        if _get_session(thread_id).status != "clarification_required":
            raise HTTPException(status_code=409, detail="This session is not awaiting clarification.")

    # Claim the session before yielding so duplicate requests cannot run the same thread.
    session = SessionResponse(thread_id=thread_id, status="running")
    sessions[thread_id] = session
    task = asyncio.create_task(_run_stage(thread_id, request, sid))
    run_tasks.add(task)
    task.add_done_callback(run_tasks.discard)
    return session


@fastapi_app.get("/health")
async def health_check() -> dict[str, str]:
    return {"status": "ok"}


@fastapi_app.post("/api/scout/start", status_code=202)
async def api_start_scout(request: StartScoutRequest) -> SessionResponse:
    return _submit(request)


@fastapi_app.post("/api/scout/resume", status_code=202)
async def api_resume_scout(request: ResumeClarificationRequest) -> SessionResponse:
    return _submit(request)


@fastapi_app.post("/api/scout/plan-review", status_code=202)
async def api_review_search_plan(request: ReviewSearchPlanRequest) -> SessionResponse:
    return _submit(request)


@fastapi_app.get("/api/scout/sessions/{thread_id}")
async def api_get_session(thread_id: str) -> SessionResponse:
    return _get_session(thread_id)


async def _socket_submit(
    sid: str,
    data: Any,
    request_model: type[ScoutRequest],
) -> dict[str, Any]:
    try:
        request = request_model.model_validate(data)
        return _submit(request, sid).model_dump(mode="json")
    except ValidationError:
        return {"status": "error", "status_code": 422, "error": "Invalid scout request."}
    except HTTPException as exc:
        return {"status": "error", "status_code": exc.status_code, "error": exc.detail}


@sio.event
async def connect(sid: str, environ: dict, auth: Any = None) -> None:
    await sio.emit("connected", {"sid": sid}, to=sid)


@sio.on("start_scout")
async def handle_start_scout(sid: str, data: Any = None) -> dict[str, Any]:
    return await _socket_submit(sid, data, StartScoutRequest)


@sio.on("resume_clarification")
async def handle_resume_clarification(sid: str, data: Any = None) -> dict[str, Any]:
    return await _socket_submit(sid, data, ResumeClarificationRequest)


@sio.on("review_search_plan")
async def handle_review_search_plan(sid: str, data: Any = None) -> dict[str, Any]:
    return await _socket_submit(sid, data, ReviewSearchPlanRequest)


@sio.on("subscribe_session")
async def handle_subscribe_session(sid: str, data: Any = None) -> dict[str, Any]:
    try:
        thread_id = SubscribeSessionRequest.model_validate(data).thread_id
        _get_session(thread_id)
        await sio.enter_room(sid, _room(thread_id))
        return _get_session(thread_id).model_dump(mode="json")
    except ValidationError:
        return {"status": "error", "status_code": 422, "error": "Provide a valid thread ID."}
    except HTTPException as exc:
        return {"status": "error", "status_code": exc.status_code, "error": exc.detail}


app = socketio.ASGIApp(sio, other_asgi_app=fastapi_app)
