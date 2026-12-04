"""CrewAI version of the team: you describe roles and a task, CrewAI runs the coordination.

    Crew Manager (created by CrewAI, Process.hierarchical)
     ├── IP planner   tools: cidr_overlap, free_range, usable_ips
     └── Writer       no tools

- You write role / goal / backstory for each agent and one Task. You don't write the routing:
  CrewAI builds the manager agent and gives it two built-in tools, "Delegate work to coworker"
  and "Ask question to coworker". The manager's LLM decides who does what, and what text to pass.
- So the facts reach Writer only if the manager copies them into the delegation text:
  the same handoff risk the ADK team hit on its first run.
- Hooks: CrewAI's event bus (LLMCallCompletedEvent, ToolUsageStartedEvent).
"""

from __future__ import annotations

import os

os.environ.setdefault("CREWAI_DISABLE_TELEMETRY", "true")   # CrewAI sends anonymous usage telemetry by default
# Otherwise the first run prompts (20 s timeout) to upload the run's traces to CrewAI's cloud.
os.environ.setdefault("CREWAI_TRACING_ENABLED", "false")

from crewai import LLM, Agent, Crew, Process, Task  # noqa: E402
from crewai.events import LLMCallCompletedEvent, ToolUsageStartedEvent, crewai_event_bus  # noqa: E402
from crewai.tools import tool  # noqa: E402

from common import LOCATION, MODEL, PROJECT, TOOLS, meter  # noqa: E402


def gemini() -> LLM:
    # CrewAI's native Gemini client (google-genai), on Vertex AI with ADC; no LiteLLM involved.
    return LLM(model=f"gemini/{MODEL}", use_vertexai=True, project=PROJECT, location=LOCATION)


@crewai_event_bus.on(LLMCallCompletedEvent)
def count_tokens(source, event):
    usage = event.usage or {}
    # completion_tokens already includes Gemini's thinking tokens (CrewAI's Gemini provider).
    meter.llm(event.agent_role or "?", usage.get("prompt_token_count", 0), usage.get("completion_tokens", 0))


@crewai_event_bus.on(ToolUsageStartedEvent)
def count_tool(source, event):
    args = event.tool_args if isinstance(event.tool_args, dict) else {"input": event.tool_args}
    meter.tool(event.agent_role or "?", event.tool_name, args)


ip_planner = Agent(
    role="IP planner",
    goal="Answer IP addressing questions with exact numbers from your tools.",
    backstory="You never compute IP math yourself: every number comes from a tool. "
              "You return only the facts, one per line.",
    tools=[tool(f) for f in TOOLS],
    llm=gemini(),
    allow_delegation=False,
)

writer = Agent(
    role="Writer",
    goal="Turn verified facts into a short answer for a network engineer.",
    backstory="You never add a number that is not in the facts you were given.",
    llm=gemini(),
    allow_delegation=False,
)


async def run(task: str) -> str:
    crew = Crew(
        agents=[ip_planner, writer],
        tasks=[Task(description=task, expected_output="At most 6 lines answering the 3 questions.")],
        process=Process.hierarchical,     # a manager delegates; Process.sequential = fixed order
        manager_llm=gemini(),
    )
    result = await crew.kickoff_async()
    return result.raw
