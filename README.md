# Talent Market Scout

Talent Market Scout turns a hiring request into a market brief based on job postings. It asks for missing details, presents a search plan for approval, and reports relevant posting volume, hiring employers, skills mentioned, and salary coverage. The final brief is available in Markdown and JSON.

## Run locally

Use Python 3.12, a PostgreSQL connection, a Gemini API key, and credentials for either JobsPipe or Adzuna.

From the project root in PowerShell:

```powershell
python -m venv venv
.\venv\Scripts\python.exe -m pip install -r backend/requirements.txt -r frontend/requirements.txt
if (-not (Test-Path backend\.env)) { Copy-Item backend\.env.example backend\.env }
```

Edit `backend/.env`. Fill in all three Gemini key variables. You can reuse the same key. The configured Gemini model must be available to your account. Set `DATABASE_URL` to your PostgreSQL connection string. For Supabase, use the Session pooler URL from the dashboard's Connect panel. The backend initializes its checkpoint and session tables on startup.

| Provider | Settings |
|---|---|
| JobsPipe | Set `JOB_SEARCH_PROVIDER=jobspipe` and fill in `JOBSPIPE_API_KEY`. |
| Adzuna | Set `JOB_SEARCH_PROVIDER=adzuna` and fill in `ADZUNA_APP_ID` and `ADZUNA_APP_KEY`. Set `ADZUNA_COUNTRY_CODE` as a fallback for locations without a country, for example `in` for India. |

Keep `backend/.env` out of Git. The backend resolves `.env` from its working directory. Start it from `backend/` so it loads that file.

**Terminal 1 · FastAPI**

```powershell
Set-Location backend
..\venv\Scripts\python.exe -m uvicorn app.main:app --loop asyncio:SelectorEventLoop --workers 1
```

**Terminal 2 · Streamlit**

From the project root:

```powershell
.\venv\Scripts\python.exe -m streamlit run frontend/app.py
```

Open [Streamlit](http://localhost:8501). The backend exposes [interactive API docs](http://127.0.0.1:8000/docs) and a [health endpoint](http://127.0.0.1:8000/health). If the backend runs at a different address, set the `SCOUT_API_URL` process environment variable before starting Streamlit.

## Try a run

- **Clear request.** Enter “Hire a mid-level Data Analyst in Bangalore, India, with 2–4 years of experience. Any work arrangement.” Review the plan and approve it or request a revision.
- **Ambiguous request.** Enter “Hire an engineer in Texas.” Answer the clarification questions, then review the proposed plan. Both steps resume the same thread.
- **Review the brief.** Compare the number of relevant postings with the approved target, check the example listings for individual findings, and download the Markdown and JSON reports.

## How it works

1. Streamlit submits the request to FastAPI and polls its session endpoint during processing. The backend also exposes Socket.IO events for clients that subscribe to updates.
2. LangGraph checks request clarity and pauses for answers when needed. Gemini proposes a typed `search_jobs` call. The graph pauses again to let the user approve or revise the proposed search plan.
3. After approval, the LangChain tool fetches postings from the configured provider. The graph deduplicates them and assesses relevance in batches of 50, classifying each unique posting once. The default target is 100 relevant postings. The graph can broaden the search at most twice while preserving the approved filters.
4. The backend calculates counts and compensation statistics in Python, then generates a structured brief. Each insight can include up to three supporting listing examples from the retrieved sample.

## Troubleshooting

Check the provider named in the message. JobsPipe and Adzuna search errors appear in the final brief's **Run Notes** when a brief is produced. An error can affect one search attempt while the brief still includes listings from earlier successful attempts.

### JobsPipe and Adzuna

| Symptom | What to check |
|---|---|
| HTTP 429 · Rate limit or quota reached | Check the request limits for the selected jobs provider and the key used for this run. Wait for the limit to reset before retrying. Search variants and pagination can use several provider requests in one run. |
| HTTP 503, another 5xx, or a timeout | Wait a few minutes and retry. If it persists, check whether the provider is reachable from the backend. The client may retry a transient request once. |
| HTTP 401 or 403 · Search rejected | Verify the JobsPipe API key or the Adzuna app ID and app key. If using your own credentials, start a new request and enter them with the matching provider selected. |
| Adzuna cannot resolve the market | Specify the city and country in the hiring request and confirm that Adzuna supports the country. Use `ADZUNA_COUNTRY_CODE` as a fallback when the request omits the country. |
| Search returns few or zero relevant postings | Check **Run Notes** for a provider error. If searches succeeded, review the title variants, location, and date window against the hiring request. |
| Invalid or malformed provider response | Retry later. If the error persists, start a new request with the other provider for a supported market. |

### Gemini

- **429 or an input-token limit error.** For 429, check the Gemini request and token quotas for the key in use. For an input-token limit error, retry with a shorter request or a smaller search target.
- **503.** Retry after a few minutes. If it persists, test the configured model in [Google AI Studio](https://aistudio.google.com/).

## Known limitations

- **Market coverage.** Counts, skills, and hiring outlook reflect the listings retrieved from the selected provider. The brief uses posting activity to describe demand and reports when the sample falls short of the target.
- **Compensation coverage.** Salary benchmarks use disclosed pay with a known currency and pay period. The brief reports salary coverage and flags when there is insufficient data for a band.
- **Session recovery.** PostgreSQL preserves checkpoints and reports. Use one backend worker. A paused run using server-configured keys can resume after a restart. A paused run using a user-supplied key requires a new request after a restart because those keys are kept in memory.
