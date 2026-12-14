# Talent Market Scout

Talent Market Scout turns a hiring request into an evidence-backed brief on posting activity, employers, skills, and compensation. It asks for clarification when needed and lets the user approve or revise the search plan before fetching listings. Streamlit displays the result and offers Markdown and JSON downloads.

## Run locally

Use Python 3.12. A run needs Gemini credentials and access to either JobsPipe or Adzuna. You can configure server defaults in `backend/.env` or enter your own credentials when starting a scout.

From the project root in PowerShell:

```powershell
python -m venv venv
.\venv\Scripts\python.exe -m pip install -r requirements.txt
if (-not (Test-Path backend\.env)) { Copy-Item .env.example backend\.env }
```

| Service | Server defaults in `backend/.env` | User-supplied credentials |
|---|---|---|
| Gemini | Set `GEMINI_API_KEY1`, `GEMINI_API_KEY2`, and `GEMINI_API_KEY3`. The same key can fill all three slots. `GEMINI_MODEL` selects the model. | Enable **Use my own Gemini API key** and enter one key for the run. |
| JobsPipe | Set `JOB_SEARCH_PROVIDER=jobspipe` to make it the default. Fill in `JOBSPIPE_API_KEY`. | Choose **JobsPipe** and enter its API key. |
| Adzuna | Set `JOB_SEARCH_PROVIDER=adzuna` to make it the default. Fill in `ADZUNA_APP_ID` and `ADZUNA_APP_KEY`. `ADZUNA_COUNTRY_CODE` is a fallback for locations without a country. | Choose **Adzuna** and enter the application ID and key. |

The provider and credentials are locked after submission. Key fields disappear during clarification and plan review. Per-run credentials stay in backend memory and are excluded from graph checkpoints and report exports. Streamlit accepts user credentials over localhost HTTP or a configured HTTPS backend. Keep `backend/.env` out of Git.

**Terminal 1 · FastAPI**

Start FastAPI from `backend/` so it loads `backend/.env`.

```powershell
Set-Location backend
..\venv\Scripts\python.exe -m uvicorn app.main:app
```

**Terminal 2 · Streamlit**

From the project root:

```powershell
.\venv\Scripts\python.exe -m streamlit run frontend/app.py
```

Open [Streamlit](http://localhost:8501). FastAPI serves [interactive API docs](http://127.0.0.1:8000/docs) and a [health endpoint](http://127.0.0.1:8000/health). If FastAPI runs elsewhere, set `SCOUT_API_URL` in the Streamlit process environment.

## Try a hiring request

1. Enter a role and location. For example, use **Data Analyst in Bangalore, India, with 2–4 years of experience**. A vague request such as **Engineer in Texas** can trigger clarification.
2. Review the proposed job titles, location, date window, and posting target. Approve the plan or request changes and review the revised proposal.
3. Read the brief and download both formats. Check the relevant posting count, salary coverage, and example listings before interpreting the findings.

## How it works

> **Graph image placeholder.** Add the exported diagram at `docs/talent-market-scout-graph.png`.

<!-- Replace the placeholder above with ![Talent Market Scout workflow](docs/talent-market-scout-graph.png) -->

The typed LangGraph workflow routes on request clarity and the count of relevant postings. FastAPI resumes clarification and plan review on the same thread. Gemini proposes a typed `search_jobs` tool call, and LangGraph executes it after approval. The default target is 100 relevant postings. The workflow can run one initial search plus up to two broadened searches while preserving the approved filters.

Python aggregates classifications, demand, and pay. Gemini writes a Pydantic brief using those metrics, and the backend attaches example listings from the retrieved evidence. See the [graph and state reference](docs/graph.md) for the node map, state fields, and retry logic.

## Troubleshooting

| Symptom | What to check |
|---|---|
| Gemini credentials missing | Start FastAPI from `backend/`, check the server key configuration, or enter a personal Gemini key for a new run. |
| Gemini `429` | The request hit a rate or quota limit. Wait and retry, or start a new run using a Gemini project with available quota. |
| Gemini `503` | Gemini is temporarily unavailable. Retry later. A `503` alone does not identify a quota issue. |
| Gemini input token limit | Shorten the request or review a plan with a smaller posting target. |
| Jobs provider error | Confirm the selected provider and credentials. If a later search attempt fails, the brief can use the earlier results and record the failed attempt. |

## Known limitations

- Posting counts and skill mentions describe the retrieved sample. The hiring outlook is low confidence because the workflow does not measure candidate supply or time to fill. Zero relevant postings produce an explicit insufficient-evidence outlook with a null category.
- Salary disclosure and usable numeric pay are separate. Currency and pay-period gaps can reduce the usable sample. Provider estimates are excluded from disclosed pay, and the app does not apply exchange rates. The JSON compensation audit lists the normalized salary bounds and posting IDs used for the statistics.
- Relevance analysis runs sequentially in batches of 50. The app uses one backend worker with in-memory sessions and checkpoints. Restarting the backend clears them. Runs with scoped provider clients expire after 30 minutes waiting for input.
- Controlled tests covered the workflow and per-run credentials. Live JobsPipe briefs demonstrated both request paths, including a New York run with usable salaries. The locally applied compensation-audit patch awaits a live rerun.

## Demo

<!-- Add the public link to the 2–3 minute walkthrough here after recording. -->