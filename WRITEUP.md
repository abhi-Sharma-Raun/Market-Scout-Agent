# Talent Market Scout · Design Write-up

## Architecture

I used a typed LangGraph state to track the hiring request, clarification history, proposed and approved search plans, plan-review decisions, search attempts, unique postings, batch classifications, and final brief. Keeping planning, tool execution, relevance assessment, and reporting in separate nodes makes the branching and retry limit easy to explain and test. Gemini proposes a Pydantic-validated call to the LangChain `search_jobs` tool. The graph executes the tool against JobsPipe or Adzuna after approval.

The workflow counts relevant postings across attempts. It can run one initial search and at most two broadened searches within the approved filters. Each unique posting is classified once in batches of 50. Python calculates the counts and pay statistics. The model turns those metrics into a structured brief, and the application attaches example postings that match each insight’s evidence metric.

## Human-in-the-loop

When the request lacks key hiring details, the graph pauses and asks one to three questions. Once it has enough detail, it presents the proposed search plan for review before fetching postings. The user can approve the plan or request a revision. Each revision generates a new proposal and another review. Clarification answers and plan feedback are stored in separate state fields. FastAPI resumes with the original thread ID and checks the pending interrupt ID. It also checks the review version for plan decisions so a decision for an older proposal cannot advance the run. An async PostgreSQL checkpointer preserves graph state across backend restarts.

## Failure modes and evidence

Provider coverage, title filters, and incomplete posting metadata can reduce the number of relevant matches. The brief reports shortfalls against the approved target and records provider failures such as rate limits or temporary outages in its run notes. Salary disclosure is measured separately from usable pay observations. Listing volume is a limited signal for hiring difficulty because the run does not measure candidate supply or time to fill.

An earlier live Bangalore run reviewed 44 unique postings and found 19 relevant matches against a target of 100 after three attempts. It reported no usable salary observations. Controlled tests covered same-thread resume, search approval, the retry ceiling, and listing evidence in the exports. Local PostgreSQL tests verified restart recovery at both pauses. User-supplied keys stay in memory, so a paused run using one requires a new request after a restart.

## What I would build next

I would first build a small labeled test set for relevance and compare the same approved queries across providers. That would help distinguish provider coverage gaps from planner and classifier errors. I would also use LangGraph `Send` to analyze batches in parallel, with a concurrency cap sized for the model’s request quota.
