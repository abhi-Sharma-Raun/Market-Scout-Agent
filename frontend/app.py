import json
import os
import re
from urllib.parse import urlsplit
from uuid import uuid4

import requests
import streamlit as st

API_BASE = os.getenv("SCOUT_API_URL", "http://127.0.0.1:8000").rstrip("/")
API_TIMEOUT = (3, 8)
PROVIDER_LABELS = {"jobspipe": "JobsPipe", "adzuna": "Adzuna"}
CREDENTIAL_WIDGETS = ("scout_gemini_key", "scout_jobspipe_key", "scout_adzuna_id", "scout_adzuna_key")
SESSION_STATUSES = {"running", "clarification_required", "plan_review_required", "completed", "error"}


class ScoutAPIError(Exception):
    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


def request_payload(method: str, path: str, body: dict | None = None) -> dict:
    try:
        response = requests.request(
            method, f"{API_BASE}{path}", json=body, timeout=API_TIMEOUT, allow_redirects=False,
        )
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

    if not isinstance(payload, dict):
        raise ScoutAPIError("The backend returned an invalid response.")
    return payload


def api_request(method: str, path: str, body: dict | None = None) -> dict:
    payload = request_payload(method, path, body)
    if (
        not isinstance(payload.get("thread_id"), str)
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
        if body.get("interrupt_id") and session.get("interrupt_id") == body["interrupt_id"]:
            raise exc
        return session


def reset_scout() -> None:
    for key in (
        "scout_session", "scout_draft", "scout_request", "scout_description",
        "scout_provider", "scout_own_gemini", "scout_own_provider", "scout_reconnect_id", *CREDENTIAL_WIDGETS,
    ):
        st.session_state.pop(key, None)


def intake_form() -> None:
    if "scout_default_provider" not in st.session_state:
        try:
            default = request_payload("GET", "/api/scout/options").get("search_provider")
        except ScoutAPIError:
            default = None
        st.session_state.scout_default_provider = default if default in PROVIDER_LABELS else "jobspipe"

    credentials = {}
    with st.container(border=True):
        description = st.text_area(
            "Hiring request",
            placeholder="Data Analyst in Bangalore, 2–4 years of experience, hybrid, strong SQL.",
            height=135,
            key="scout_description",
        )
        st.caption("Include the role and location. Add experience, work mode, and skills if you know them.")
        providers = list(PROVIDER_LABELS)
        provider = st.selectbox(
            "Job postings provider", providers,
            index=providers.index(st.session_state.scout_default_provider),
            format_func=PROVIDER_LABELS.__getitem__, key="scout_provider",
        )
        if st.checkbox("Use my own Gemini API key", key="scout_own_gemini"):
            credentials["gemini_api_key"] = st.text_input(
                "Gemini API key", type="password", key="scout_gemini_key",
                help="One key is used for Gemini throughout this run.",
            ).strip()

        if st.checkbox("Use my own jobs-provider credentials", key="scout_own_provider"):
            if provider == "jobspipe":
                credentials["jobspipe_api_key"] = st.text_input(
                    "JobsPipe API key", type="password", key="scout_jobspipe_key",
                ).strip()
            else:
                credentials["adzuna_app_id"] = st.text_input(
                    "Adzuna application ID", type="password", key="scout_adzuna_id",
                ).strip()
                credentials["adzuna_app_key"] = st.text_input(
                    "Adzuna application key", type="password", key="scout_adzuna_key",
                ).strip()
        st.caption("Provider and credentials are locked after you start the scout.")
        submitted = st.button("Start market scout", type="primary")

    if not submitted:
        return
    description = description.strip()
    if not description:
        st.error("Enter a hiring request to continue.")
        return
    if any(not value for value in credentials.values()):
        st.error("Fill in every credential field you chose, or use the configured application credentials.")
        return
    if credentials:
        backend = urlsplit(API_BASE)
        if backend.scheme != "https" and not (
            backend.scheme == "http" and backend.hostname in {"localhost", "127.0.0.1", "::1"}
        ):
            st.error("Submit your credentials through an HTTPS backend or a local backend.")
            return

    # Retain the same thread ID across retries of an identical submission.
    signature = hash((description, provider, tuple(credentials.items())))
    draft = st.session_state.get("scout_draft")
    if draft is None or draft["signature"] != signature:
        draft = {"thread_id": str(uuid4()), "signature": signature}
        st.session_state.scout_draft = draft
    try:
        session = submit_session(
            "/api/scout/start",
            {
                "thread_id": draft["thread_id"], "job_description": description,
                "search_provider": provider, **credentials,
            },
        )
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

    with st.form(f"clarification_{session['interrupt_id']}", border=True):
        answers = [
            st.text_area(question, key=f"scout_answer_{session['interrupt_id']}_{index}", height=85).strip()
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
            "/api/scout/resume",
            {"thread_id": session["thread_id"], "interrupt_id": session["interrupt_id"], "answer": answer},
        )
    except ScoutAPIError as exc:
        st.error(str(exc))
        return
    st.session_state.scout_session = updated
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
    with st.form(f"plan_review_{session['interrupt_id']}", border=True):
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
                "interrupt_id": session["interrupt_id"],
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


def show_session(session: dict) -> None:
    for key in CREDENTIAL_WIDGETS:
        st.session_state.pop(key, None)
    with st.expander("Hiring request"):
        if description := st.session_state.get("scout_request"):
            st.text(description)
        st.caption("Session ID. Keep it private and save it if you need to reopen this run.")
        st.code(session["thread_id"], language=None)
        provider = session.get("search_provider")
        if provider in PROVIDER_LABELS:
            st.caption(f"Job postings provider: {PROVIDER_LABELS[provider]}")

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



def reopen_session() -> None:
    with st.expander("Reopen an existing hiring request"):
        with st.form("scout_reconnect", clear_on_submit=False):
            thread_id = st.text_input("Session ID", key="scout_reconnect_id").strip()
            submitted = st.form_submit_button("Reopen session")
        if not submitted:
            return
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", thread_id):
            st.error("Enter a valid session ID.")
            return
        try:
            st.session_state.scout_session = get_session(thread_id)
        except ScoutAPIError as exc:
            st.error(str(exc))
            return
        st.rerun()


def main() -> None:
    st.set_page_config(page_title="Talent Market Scout", layout="centered")
    # Increase rem-based text and controls while respecting browser text settings.
    st.html("<style>:root { font-size: 112.5% !important; }</style>")
    st.title("Talent Market Scout")

    session = st.session_state.get("scout_session")
    if session is None:
        reopen_session()
        intake_form()
    else:
        show_session(session)

    st.divider()
    st.markdown(
        "**API troubleshooting**\n\n"
        "- **429 · Rate limit or quota reached.** Check the provider's request and token quotas "
        "for your project or account, then retry when the limit clears.\n"
        "- **503 · Provider temporarily unavailable.** Wait a few minutes and retry. "
        "If the error names Gemini, test the same model in [Google AI Studio](https://aistudio.google.com/)."
    )


if __name__ == "__main__":
    main()
