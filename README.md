# Talent Market Scout

Talent Market Scout turns a hiring request into a market brief based on job postings. It asks for missing details, presents a search plan for approval, and reports relevant posting volume, hiring employers, skills mentioned, and salary coverage. The final brief is available in Markdown and JSON.

## Run locally

Use Python 3.12 and a Gemini API key. You also need credentials for either JobsPipe or Adzuna.

From the project root in PowerShell:

```powershell
python -m venv venv
.\venv\Scripts\python.exe -m pip install -r requirements.txt
if (-not (Test-Path backend\.env)) { Copy-Item .env.example backend\.env }
```

Edit `backend/.env`. Fill in all three Gemini key variables. You can reuse the same key. The configured Gemini model must be available to your account.

| Provider | Settings |
|---|---|
| JobsPipe | Set `JOB_SEARCH_PROVIDER=jobspipe` and fill in `JOBSPIPE_API_KEY`. |
| Adzuna | Set `JOB_SEARCH_PROVIDER=adzuna` and fill in `ADZUNA_APP_ID` and `ADZUNA_APP_KEY`. Set `ADZUNA_COUNTRY_CODE` as a fallback for locations without a country, for example `in` for India. |

Keep `backend/.env` out of Git. The backend resolves `.env` from its working directory. Start it from `backend/` so it loads that file.

**Terminal 1 · FastAPI**

```powershell
Set-Location backend
..\venv\Scripts\python.exe -m uvicorn app.main:app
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

## Known limitations

- Results reflect the configured provider and approved filters. The sample may underrepresent certain employers, roles, or work arrangements. The hiring outlook is a low-confidence estimate based on posting activity.
- Salary disclosure and usable compensation are reported separately. A salary can be disclosed without containing a usable numeric range or pay period. Adzuna search results leave the pay period unspecified. The app does not apply exchange rates or count provider salary estimates as advertised compensation.
- The backend uses one worker with in-memory sessions and checkpoints. A server restart clears those sessions. Batch analysis runs sequentially.
- Controlled tests exercised clarification, plan revision and approval, retry limits, and evidence exports. One live Bangalore run was reviewed on an earlier version. Live provider coverage across the updated version remains unverified.
