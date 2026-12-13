import asyncio

from langgraph.graph import StateGraph
from langgraph.types import interrupt
from langchain_core.messages import BaseMessage, HumanMessage
from langgraph.graph.message import add_messages
from langgraph.checkpoint.memory import InMemorySaver
from typing import TypedDict, Annotated, List, Optional
from pydantic import Field
from langchain_google_genai import ChatGoogleGenerativeAI
from . import schemas, utils
from ..config import settings
from .prompts import clarity_checker, search_plan, search_refinement_prompt
from .job_search_results_analysis import analyze_market


SEARCH_CONFIG = {
    "date_range_days": 30,
    "target_postings": 100,
    "results_per_page": 50,
    "max_queries": 5,
}

class State(TypedDict):
    job_description: Annotated[List[HumanMessage], add_messages]
    clarification_tries: int = Annotated[int, Field(description="No. of times have the clarification be tried till now")]
    clarity: Annotated[Optional[schemas.ClarityAssesment], Field(description="The clairty assesment response")]
    search_instructions: Annotated[List[BaseMessage], add_messages]
    search_plan: Annotated[Optional[schemas.SearchPlan], Field(description="The search plan for job description")]
    is_search_results_enough: Optional[bool]
    search_retries_remaining: int = 2
    search_results: Annotated[List[schemas.JobPosting], Field(description="")]
    market_analysis: Annotated[schemas.MarketAnalysis, Field(description="")]
    market_brief: Annotated[schemas.MarketBrief, Field(description="")]
    market_brief_markdown: Annotated[str, Field(description="")]
    market_brief_json: Annotated[str, Field(description="")]
    
    
    

#nodes
def intake_request(state: State):
    # just a passer
    return  {}


def make_assess_clarity_node(llm):
    structured_llm = llm.with_structured_output(schemas.ClarityAssesment, method = "json_schema")
    async def assess_clarity(state: State):
        final_prompt = [clarity_checker.assess_clarity_prompt] + [HumanMessage(content=utils.prepare_job_desc(state['job_description'], state['clarification_tries']))]
        clarity_response = await structured_llm.ainvoke(final_prompt)
        clarity_response = schemas.ClarityAssesment.model_validate(clarity_response)     
        return {"clarity": clarity_response}
    return assess_clarity


def clarify_request(state: State):
    if state['clarity'].is_desc_clear:
        return {}
    clarification_response=interrupt(state["clarity"].clarification_questions)
    return {"clarification_tries": state['clarification_tries']+1, "job_description": [HumanMessage(content=clarification_response)]}       
    

def desc_clarification_router(state: State):
    if state["clarity"].is_desc_clear:
        return "search_plan_node"
    else:
        return "assess_clarity_node"
        
    
def make_create_search_plan_node(llm):
    structured_llm = llm.with_structured_output(schemas.SearchPlan, method="json_schema")
    async def create_search_plan(state: State):

        final_prompt = [search_plan.search_plan_prompt] + [HumanMessage(content=str({"hiring_info": state['clarity']["hiring_info"].model_dump(), "search_configuration": SEARCH_CONFIG}))]
        plan = await llm.ainvoke(final_prompt)
        return {"search_plan": plan}
    return create_search_plan

def make_broaden_search_node(llm):
    structured_llm = llm.with_structured_output(schemas.SearchPlan, method="json_schema")
    async def broaden_search(state: State):
        final_prompt = [search_refinement_prompt.Search_refinement_prompt] + [HumanMessage(content=str({"hiring_info": state["clarity"]["hiring_info"].model_dump(), "search_configuration": SEARCH_CONFIG, "current_search_plan": state['search_plan'], "search_results": state['search_results']}))]
        new_search_plan = await structured_llm.ainvoke(final_prompt) 
        return {"search_plan": new_search_plan} 
    
    return broaden_search

def make_execute_search_node(job_client):
    async def execute_search(state: State):
        plan = state["search_plan"]
        results = await asyncio.to_thread(job_client.search, plan)
        return {"search_results": results}
    return execute_search


async def filter_search_results(state: State):
    # nothing to filter from the jobs extracted out of 1 api
    filtered_results = state['search_results']
    if len(filtered_results)>=100:
        is_enough = True 
    else:
        is_enough = False        
    return {"search_results": filtered_results, "is_search_results_enough": is_enough, "search_retires_remaining": state['search_retries_remaining']-1}


def search_results_router(state):
    if not state['is_search_results_enough'] and state['search_retires_remaining']>=0:
        return "broaden_search_node"
    else:
        return "analyze_market_node" 
    
    
def make_analyze_market_node(llm):
    llm_batch_analyzer = llm.with_structured_output(schemas.BatchAnalysis)
    llm_market_brief_generator = llm.with_structured_output(schemas.MarketBrief)
    async def analyze_market_node(state):

        result = await analyze_market(
            postings=state["search_results"],
            hiring_requirements=state['clarity'].hiring_info,
            llm_batch=llm_batch_analyzer,
            llm_market = llm_market_brief_generator,
            target_currency="INR",
            target_period="annual",
            currency_rates={"INR": 1.0},
            questions_and_answers=state.get("job_description", []),
            batch_size=50
        )

        return {
            "market_analysis": result["market_analysis"].model_dump(),
            "market_brief": result["market_brief"].model_dump(),
            "market_brief_markdown": result["markdown"],
            "market_brief_json": result["json"]
        }
    return analyze_market_node


def build_graph(llm1, llm2, llm3, job_client, checkpointer):
    #intake_request_node
    assess_clarity_node = make_assess_clarity_node(llm1)
    clarify_request_node = clarify_request
    #clarification_router
    search_plan_node = make_create_search_plan_node(llm2)
    broaden_search_node = make_broaden_search_node(llm2)
    execute_search_node = make_execute_search_node(job_client)
    filter_search_results_node = filter_search_results
    #search_results_router 
    analyze_market_node = make_analyze_market_node(llm3)

    builder = StateGraph(State)
    #node
    builder.add_node("intake_request_node", intake_request)
    builder.add_node("assess_clarity_node", assess_clarity_node)
    builder.add_node("clarify_request_node", clarify_request_node)
    builder.add_node("search_plan_node", search_plan_node)
    builder.add_node("broaden_search_node", broaden_search_node)
    builder.add_node("execute_search_node", execute_search_node)
    builder.add_node("filter_search_results_node", filter_search_results_node)
    builder.add_node("analyze_market_node", analyze_market_node)
    
    #edges
    builder.add_edge("intake_request_node", "assess_clarity_node")
    builder.add_edge("assess_clarity_node", "clarify_request_node")
    builder.add_conditional_edges("clarify_request_node", desc_clarification_router, {"search_plan_node": "search_plan_node", "asess_clarity_node": "assess_clarity_node"})
    builder.add_edge("search_plan_node", "execute_search_node")
    builder.add_edge("broaden_search_node", "execute_search_node")
    builder.add_edge("execute_search_node", "filter_search_results_node")
    builder.add_conditional_edges("filter_search_results_node", search_results_router, {"broaden_search_node": "broaden_search_node", "analyze_market_node": "analyze_market_node"})
    
    builder.set_entry_point("intake_request_node")
    graph = builder.compile(checkpointer=checkpointer)
    return graph


checkpointer = InMemorySaver()
job_client = utils.JobClient(settings.job_search_provider)
llm1 = ChatGoogleGenerativeAI(model="gemini-3.6-flash", api_key=settings.gemini_api_key1, max_retries=3, temperature=0.01, reasoning_effort="low")
llm2 = ChatGoogleGenerativeAI(model="gemini-3.6-flash", api_key=settings.gemini_api_key2, max_retries=3, temperature=0.01, reasoning_effort="medium")
llm3 = ChatGoogleGenerativeAI(model="gemini-3.6-flash", api_key=settings.gemini_api_key3, max_retries=3, temperature=0.01, reasoning_effort="medium")
graph = build_graph(llm1, llm2, llm3, job_client, checkpointer)
