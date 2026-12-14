# Talent Market Scout · Graph and State Reference

The graph is defined in `backend/app/src/graph.py`. Structured models are in `backend/app/src/schemas.py`, provider adapters are in `backend/app/src/utils.py`, and aggregation and exports are in `backend/app/src/job_search_results_analysis.py`.

![Workflow Diagram](talent-market-scout-graph.png)

<!-- Replace the placeholder above with ![Talent Market Scout workflow](talent-market-scout-graph.png) -->

## Nodes and transitions

| Node | Responsibility | Next step |
|---|---|---|
| `assess_clarity` | Reads the hiring request and any answers. Gemini returns a typed `ClarityAssesment` with hiring details or one to three focused questions. | Clear requests go to `propose_plan`. Unclear requests go to `clarify_request`. |
| `clarify_request` | Pauses with `interrupt()` and stores the questions and resumed answer. The answer also becomes part of the hiring conversation. | Returns to `assess_clarity`. If the essential details remain unresolved after clarification, the workflow ends with a user-facing error. |
| `propose_plan` | Asks Gemini for a typed `search_jobs` call. The plan captures title variants, location and scope, work mode, date window, posting target, exclusions, and assumptions. A revision also receives the previous proposal and user feedback. | Goes to `review_plan`. |
| `review_plan` | Pauses with the proposed plan and a review version. Records approval or revision feedback. | Approval saves `approved_search_plan` and goes to `execute_search`. A revision goes back to `propose_plan` and pauses again for review. |
| `execute_search` | Executes the approved LangChain tool call through the selected JobsPipe or Adzuna adapter. Merges postings by ID and records counts or a provider error. | Goes to `assess_relevance`. |
| `assess_relevance` | Classifies only postings without a previous classification. Gemini receives batches of up to 50 and returns typed results with the original posting IDs. | Goes to `broaden_search` if the relevant count is below target, attempts remain, and the latest attempt succeeded. Otherwise it goes to `write_brief`. |
| `broaden_search` | Asks Gemini to revise the provider-effective terms or date window. Validates that the proposal preserves approved filters and produces a search different from prior attempts. | A valid refinement goes to `execute_search`. If the model cannot produce one, the graph writes the brief with the existing results. |
| `write_brief` | Computes market metrics, validates the structured findings, attaches evidence examples, and prepares JSON and Markdown. | Ends the run. |

## Typed state fields

`State` is a `TypedDict` with `total=False`. Nodes populate fields as the workflow progresses.

| Field | Type | Purpose |
|---|---|---|
| `job_description` | `list[HumanMessage]` | Original hiring request followed by any clarification answer. |
| `clarity` | `ClarityAssesment` | Whether the request is actionable, extracted hiring details, and any questions. |
| `clarifications` | `list[Clarification]` | Records containing the questions asked and the answer supplied. |
| `search_plan` | `SearchPlan` | Current proposed or refined search plan. |
| `search_tool_call` | `dict` | Validated model tool call with its name, arguments, and call ID. |
| `search_plan_reviews` | `list[PlanReview]` | Reviewed proposals, approve or revise decisions, and feedback. |
| `approved_search_plan` | `SearchPlan` | User-approved baseline that constrains later broadening. |
| `search_attempts` | `list[SearchAttempt]` | Plan, retrieved count, newly added count, and any error for each attempt. |
| `search_results` | `list[JobPosting]` | Accumulated unique postings returned by the jobs tool. |
| `batch_results` | `list[BatchAnalysis]` | Per-posting relevance decisions and skill extractions, grouped by batch. |
| `market_analysis` | `dict` | Serialized aggregate Pydantic analysis, including demand, employers, skills, and pay. |
| `market_brief` | `dict` | Serialized structured brief returned in the session response. |
| `market_brief_markdown` | `str` | Human-readable report used for display and download. |
| `market_brief_json` | `str` | JSON download generated from the same brief. |

## Interrupts, checkpoints, and credentials

FastAPI starts the graph with a thread ID and uses `InMemorySaver` to checkpoint the run. `POST /api/scout/resume` supplies a clarification answer. `POST /api/scout/plan-review` supplies an approval or revision with the current review version. Both use `Command(resume=...)` with the same thread ID. The backend rejects a response to the wrong pause or a review of an older proposal.

Streamlit polls `GET /api/scout/sessions/{thread_id}` while the graph is running. Each poll reads the existing session. The backend also exposes Socket.IO events for subscriptions.

The provider and any personal credentials are chosen on the start request. The configured Gemini clients are reused per backend process. A personal Gemini key creates model clients for one scout run, and the same clients are reused across its pauses. Gemini and jobs credentials are held by backend clients outside graph state. Scoped runs release their clients on completion, error, or expiry. The in-memory design requires one worker and loses paused sessions on restart.

## Tool calls, evidence, and stopping rules

- `search_jobs` is a LangChain `@tool` with `SearchPlan` as its argument schema. Gemini proposes the arguments, LangGraph validates them, and the provider adapter performs the fetch. JobsPipe uses title terms and title exclusions. Adzuna uses search query text.
- The default plan targets 100 relevant postings from an initial 30-day window. The approved plan can set different values. The router allows one initial attempt plus at most two broadened attempts. Provider pagination happens within a search attempt. Search stops when the relevant target is met, the budget is spent, a provider error occurs, or a new valid refinement is unavailable.
- Python computes recency, employer counts, skill mentions, salary disclosure, and usable compensation. Skill aliases are normalized and each skill is counted once per listing. The writer returns a Pydantic brief. Evidence counts are checked against computed metrics, and the application attaches up to three supporting listing examples per insight.
- The JSON compensation audit records posting IDs and normalized salary bounds and midpoints. Salary text can contribute to disclosure without providing a usable numeric observation. Provider estimates and salaries that cannot be normalized stay out of the calculated band.
- If a successful search yields zero relevant listings, the brief reports `outlook_status: "insufficient_evidence"` and `hiring_outlook: null`. If a provider fails before any search succeeds, the run returns an error. If a later attempt fails, the workflow can finish with earlier evidence and records the failure in the run notes.