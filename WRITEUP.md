# Talent Market Scout · Design Write-up

## Architecture

I built the scout as a typed LangGraph `StateGraph`. State tracks the request, clarification history, proposed and approved plans, review decisions, search attempts, unique listings, classifications, and the final brief. Separate planning, execution, relevance, and reporting nodes make the routing and retry limit explicit. Gemini proposes a typed LangChain `search_jobs` call. Once approved, the tool uses the selected JobsPipe or Adzuna adapter. Run credentials stay in backend memory outside graph checkpoints.

The graph counts relevant listings across attempts and allows up to two broadened searches after the initial fetch. It preserves the approved filters, deduplicates by posting ID, and classifies new listings in batches of 50. Python computes the counts and pay statistics. Gemini writes a structured brief from those metrics, and the application attaches listing examples that match each insight’s evidence metric.

## Human-in-the-loop

An unclear request pauses for one to three questions. The graph then pauses before fetching postings so the user can approve or revise the plan. FastAPI resumes both interrupts on the same checkpointed thread with `Command(resume=...)`. Revision feedback and hiring clarifications are separate state fields. A review version prevents approval of a superseded proposal.

## Failure modes and evidence

Provider coverage, title filters, and incomplete metadata can reduce the number of relevant matches. The brief records shortfalls and can preserve earlier results if a later search fails. Salary disclosures are counted separately from usable pay. The JSON compensation audit exposes normalized bounds and posting IDs for checking the median and middle 50%. The New York run had 26 usable salary observations before the audit patch, which still awaits a live rerun.

Posting activity is a limited signal of hiring difficulty because the run does not measure candidate supply or time to fill. A successful search with zero relevant postings returns an insufficient-evidence brief and a null outlook category. This is a deliberate exception to the three-label format. Restarting the backend clears paused sessions because checkpoints are in memory.

## What I would build next

I would compare the same approved queries across providers using a labeled relevance set. That would help separate provider coverage gaps from planner and classifier errors. I would then add durable checkpoints and bounded parallel batch analysis for longer-running deployments.

[Graph and state reference](docs/graph.md)