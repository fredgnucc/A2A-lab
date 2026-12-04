"""ADK version of the team: a supervisor that calls two specialists as tools.

    lead (no tools)
     ├── ip_planner   tools: cidr_overlap, free_range, usable_ips
     └── writer       no tools, turns facts into the final answer

ip_planner's answer reaches writer through session state (output_key -> {facts}), not through lead.

AgentTool(specialist) = the specialist runs in its own short conversation and returns
its text to `lead`, which stays in control. (The other ADK option, sub_agents=[...],
hands the whole conversation over to the specialist instead.)
Hooks feeding the meter: after_model_callback (tokens) and before_tool_callback (tool calls).
"""

from __future__ import annotations

from google.adk.agents import Agent, RunConfig
from google.adk.models import Gemini
from google.adk.runners import InMemoryRunner
from google.adk.tools.agent_tool import AgentTool
from google.genai import types

from common import LOCATION, MODEL, TOOLS, meter


def gemini() -> Gemini:
    # Same settings as agents/gcp/architect: Vertex AI ("enterprise") with ADC, on location global.
    return Gemini(model=MODEL, client_kwargs={"enterprise": True, "location": LOCATION})


def count_tokens(callback_context, llm_response):
    u = llm_response.usage_metadata
    if u:
        # Thinking tokens are billed as output.
        meter.llm(callback_context.agent_name, u.prompt_token_count or 0,
                  (u.candidates_token_count or 0) + (u.thoughts_token_count or 0))
    return None   # None = keep the model's response unchanged


def count_tool(tool, args, tool_context):
    meter.tool(tool_context.agent_name, tool.name, args)
    return None   # None = run the tool normally


HOOKS = {"after_model_callback": count_tokens, "before_tool_callback": count_tool}

ip_planner = Agent(
    name="ip_planner",
    model=gemini(),
    description="Answers IP addressing questions with exact tools: overlap, free ranges, usable IPs.",
    instruction="You are an IP planner. Get every number from a tool, never compute it yourself. "
                "Return only the facts, one per line.",
    tools=TOOLS,
    output_key="facts",   # its final text is saved in session state["facts"]
    **HOOKS,
)

# First run: lead passed writer only the question, not the facts, and writer answered
# 4094 (textbook 2^12 - 2) instead of the tool's 4092. So the facts no longer travel
# through the LLM: ADK injects state["facts"] into {facts} below (a missing key fails loudly).
writer = Agent(
    name="writer",
    model=gemini(),
    description="Turns verified facts into a short answer for a network engineer.",
    instruction="Write the final answer using only these verified facts. Do not add new numbers. "
                "At most 6 lines.\nFacts:\n{facts}",
    **HOOKS,
)

lead = Agent(
    name="lead",
    model=gemini(),
    description="Supervisor: splits the question and delegates.",
    instruction="You coordinate two specialists. First call ip_planner with the questions. "
                "Then call writer with the user's question. "
                "Return writer's text as is.",
    tools=[AgentTool(ip_planner), AgentTool(writer)],
    **HOOKS,
)


async def run(task: str) -> str:
    runner = InMemoryRunner(agent=lead, app_name="compare")
    session = await runner.session_service.create_session(app_name="compare", user_id="fred")
    answer = ""
    async for event in runner.run_async(
            user_id="fred", session_id=session.id,
            new_message=types.Content(role="user", parts=[types.Part(text=task)]),
            run_config=RunConfig(max_llm_calls=20)):   # guard against a delegation loop
        if event.is_final_response() and event.content and event.content.parts:
            answer = "".join(p.text or "" for p in event.content.parts)
    return answer
