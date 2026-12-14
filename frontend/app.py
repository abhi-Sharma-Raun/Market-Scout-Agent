import json
import os
from uuid import uuid4

import requests
import streamlit as st

API_BASE = os.getenv("SCOUT_API_URL", "http://127.0.0.1:8000").rstrip("/")
API_TIMEOUT = (3, 8)
SESSION_STATUSES = {"running", "clarification_required", "plan_review_required", "completed", "error"}


class ScoutAPIError(Exception):
    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


def api_request(method: str, path: str, body: dict | None = None) -> dict:
    try:
        response = requests.request(method, f"{API_BASE}{path}", json=body, timeout=API_TIMEOUT)
    except requests.Timeout:
        raise ScoutAPIError("The backend took too long to respond. Try again.") from None
    except requests.RequestException:
        raise ScoutAPIError("Could not connect to the backend. Check that it is running.") from None

    try:
        payload = response.json()
    except ValueError:
        payload = None

    if not response.ok:
        detail = payload.get("detail") if isinstance(payload, dict) else None
        message = detail if isinstance(detail, str) else f"The backend returned HTTP {response.status_code}."
        raise ScoutAPIError(message, response.status_code)

    if (
        not isinstance(payload, dict)
        or not isinstance(payload.get("thread_id"), str)
        or not isinstance(payload.get("status"), str)
        or payload.get("status") not in SESSION_STATUSES
    ):
        raise ScoutAPIError("The backend returned an invalid scout session.")
    return payload


def get_session(thread_id: str) -> dict:
    return api_request("GET", f"/api/scout/sessions/{thread_id}")


def submit_session(path: str, body: dict) -> dict:
    try:
        return api_request("POST", path, body)
    except ScoutAPIError as exc:
        if exc.status_code != 409 and exc.status_code is not None:
            raise
        # A repeated submission can encounter a session the first request already started.
        try:
            session = get_session(body["thread_id"])
        except ScoutAPIError:
            raise exc from None
        if path.endswith("/resume") and session["status"] == "clarification_required":
            raise exc
        if (
            path.endswith("/plan-review")
            and session["status"] == "plan_review_required"
            and session.get("review_version") == body["review_version"]
        ):
            raise exc
        return session


def reset_scout() -> None:
    for key in ("scout_session", "scout_draft", "scout_request", "scout_description", "scout_round"):
        st.session_state.pop(key, None)


def intake_form() -> None:
    with st.form("hiring_request", border=True):
        description = st.text_area(
            "Hiring request",
            placeholder="Data Analyst in Bangalore, 2–4 years of experience, hybrid, strong SQL.",
            height=135,
            key="scout_description",
        )
        st.caption("Include the role and location. Add experience, work mode, and skills if you know them.")
        submitted = st.form_submit_button("Start market scout", type="primary")

    if not submitted:
        return
    description = description.strip()
    if not description:
        st.error("Enter a hiring request to continue.")
        return

    draft = st.session_state.get("scout_draft")
    if draft is None or draft["job_description"] != description:
        draft = {"thread_id": str(uuid4()), "job_description": description}
        st.session_state.scout_draft = draft
    try:
        session = submit_session("/api/scout/start", draft)
    except ScoutAPIError as exc:
        st.error(str(exc))
        return
    st.session_state.scout_request = description
    st.session_state.scout_session = session
    st.rerun()


@st.fragment(run_every="2s")
def poll_session() -> None:
    current = st.session_state.scout_session
    try:
        session = get_session(current["thread_id"])
    except ScoutAPIError as exc:
        if exc.status_code == 404:
            st.session_state.scout_session = {
                **current,
                "status": "error",
                "error": "The backend no longer has this session. Start a new scout to try again.",
            }
            st.rerun()
        st.warning(f"{exc} The app will check again automatically.")
        return

    st.session_state.scout_session = session
    if session["status"] != "running":
        st.rerun()
    st.info("Researching the market. This page updates automatically as the scout runs.")


def clarification_form(session: dict) -> None:
    st.subheader("Clarify the hiring request")
    questions = session.get("questions") or []
    if not isinstance(questions, list) or not questions or not all(
        isinstance(question, str) and question.strip() for question in questions
    ):
        st.error("The agent paused without returning valid clarification questions.")
        return

    round_number = st.session_state.get("scout_round", 0)
    with st.form(f"clarification_{round_number}", border=True):
        answers = [
            st.text_area(question, key=f"scout_answer_{round_number}_{index}", height=85).strip()
            for index, question in enumerate(questions)
        ]
        submitted = st.form_submit_button("Continue research", type="primary")

    if not submitted:
        return
    if not all(answers):
        st.error("Answer each question. If a detail is flexible, say so.")
        return

    answer = answers[0] if len(answers) == 1 else "\n\n".join(
        f"{question}\n{reply}" for question, reply in zip(questions, answers)
    )
    try:
        updated = submit_session(
            "/api/scout/resume", {"thread_id": session["thread_id"], "answer": answer}
        )
    except ScoutAPIError as exc:
        st.error(str(exc))
        return
    st.session_state.scout_session = updated
    st.session_state.scout_round = round_number + 1
    st.rerun()


def review_plan_form(session: dict) -> None:
    plan = session["search_plan"]
    version = session["review_version"]
    st.subheader("Review search plan")
    provider = session.get("search_provider")
    st.write(f"{plan['location']} · {plan['work_mode']} · Last {plan['date_range_days']} days")
    st.write(f"Posting target: {plan['target_postings']}")
    if plan.get("seniority"):
        st.write(f"Seniority: {plan['seniority']}")
    if plan.get("required_skills"):
        st.write("Required skills: " + ", ".join(plan["required_skills"]))
    if plan.get("excluded_keywords"):
        label = "Excluded job title terms" if provider == "jobspipe" else "Excluded keywords"
        st.write(f"{label}: " + ", ".join(plan["excluded_keywords"]))
    for query in plan["queries"]:
        term = query["target_role"] if provider == "jobspipe" else query["query"]
        st.write(f"{query['priority'].capitalize()} query: {term}")
        st.caption(query["rationale"])
    if plan.get("assumptions"):
        st.caption(plan["assumptions"])

    if provider == "jobspipe":
        st.caption("JobsPipe searches these job titles. Experience and required skills are checked against the returned listings.")
    st.caption("Approval starts the search. If results are sparse, the scout may adjust the search terms or extend the date window while keeping the approved filters.")
    with st.form(f"plan_review_{version}", border=True):
        feedback = st.text_area(
            "What should change?",
            placeholder="For example, add Business Intelligence Analyst or search the last 60 days.",
            max_chars=4000,
        ).strip()
        approve = st.form_submit_button("Approve and search", type="primary")
        revise = st.form_submit_button("Request changes")

    if not (approve or revise):
        return
    if revise and not feedback:
        st.error("Describe the changes you want before requesting a revision.")
        return
    try:
        updated = submit_session(
            "/api/scout/plan-review",
            {
                "thread_id": session["thread_id"], "review_version": version,
                "action": "revise" if revise else "approve", "feedback": feedback if revise else None,
            },
        )
    except ScoutAPIError as exc:
        st.error(str(exc))
        return
    st.session_state.scout_session = updated
    st.rerun()


def show_brief(session: dict) -> None:
    markdown = session.get("market_brief_markdown")
    json_text = session.get("market_brief_json")
    brief = session.get("market_brief")
    if not json_text and brief is not None:
        json_text = json.dumps(brief, ensure_ascii=False, indent=2)

    if markdown:
        st.markdown(markdown)
    elif brief is not None:
        st.subheader("Market brief")
        st.json(brief)
    else:
        st.error("The scout completed without returning a market brief.")

    if markdown or json_text:
        st.divider()
        if markdown:
            st.download_button(
                "Download Markdown", markdown, "market-brief.md", "text/markdown",
                on_click="ignore",
            )
        if json_text:
            st.download_button(
                "Download JSON", json_text, "market-brief.json", "application/json",
                on_click="ignore",
            )


def main() -> None:
    st.set_page_config(page_title="Talent Market Scout", layout="centered")
    st.title("Talent Market Scout")
    session = st.session_state.get("scout_session")
    if session is None:
        intake_form()
        return

    with st.expander("Hiring request"):
        st.text(st.session_state.scout_request)

    status = session["status"]
    if status == "running":
        poll_session()
    elif status == "clarification_required":
        clarification_form(session)
    elif status == "plan_review_required":
        review_plan_form(session)
    elif status == "completed":
        show_brief(session)
    else:
        st.error(session.get("error") or "The scout could not finish this run.")

    st.button("New hiring request", on_click=reset_scout)


if __name__ == "__main__":
    main()
