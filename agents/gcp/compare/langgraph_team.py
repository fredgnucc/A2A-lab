"""LangGraph version of the team: you draw the control flow yourself, as a graph.

    START -> supervisor --next--> ip_planner <--> tools     (ReAct loop: until no tool call)
                 ^      \               |
                 |       --next--> writer
                 |                      |
                 +----------------------+        supervisor --FINISH--> END

- State: one typed dict (TeamState) that every node reads and updates. ip_planner writes
  `facts`, writer reads it: the handoff is explicit and doesn't go through any LLM.
- supervisor: an LLM that only picks the next node (structured output = one of 3 names).
  Here its rule is a plain if/else; in real LangGraph code you would often make it a
  normal function and save its LLM calls. It stays an LLM to match the ADK and CrewAI teams.
- Hooks: one LangChain callback handler sees every LLM call and tool call in the graph.
"""

from __future__ import annotations

from typing import Annotated, Literal, TypedDict
from uuid import UUID

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import AnyMessage, HumanMessage, SystemMessage
from langchain_core.tools import StructuredTool
from langchain_google_genai import ChatGoogleGenerativeAI
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.prebuilt import ToolNode, tools_condition
from pydantic import BaseModel

from common import LOCATION, MODEL, PROJECT, TOOLS, meter

llm = ChatGoogleGenerativeAI(model=MODEL, vertexai=True, project=PROJECT, location=LOCATION)
tools = [StructuredTool.from_function(f) for f in TOOLS]


class TeamState(TypedDict):
    task: str
    planner_messages: Annotated[list[AnyMessage], add_messages]   # ip_planner's own conversation
    facts: str
    answer: str
    next: str


class Route(BaseModel):
    next: Literal["ip_planner", "writer", "FINISH"]


def supervisor(state: TeamState) -> dict:
    progress = f"facts ready: {bool(state['facts'])}, answer ready: {bool(state['answer'])}"
    route = llm.with_structured_output(Route).invoke([
        SystemMessage("You route work in a team. ip_planner gets exact IP facts with tools; "
                      "writer writes the final answer from those facts. Pick ip_planner if there "
                      "are no facts yet, writer if there are facts but no answer, FINISH otherwise."),
        HumanMessage(f"Task:\n{state['task']}\n\nProgress: {progress}"),
    ])
    return {"next": route.next}


planner_llm = llm.bind_tools(tools)


def ip_planner(state: TeamState) -> dict:
    messages = state["planner_messages"] or [
        SystemMessage("You are an IP planner. Get every number from a tool, never compute it "
                      "yourself. Return only the facts, one per line."),
        HumanMessage(state["task"]),
    ]
    reply = planner_llm.invoke(messages)
    update = {"planner_messages": [*messages, reply]}
    if not reply.tool_calls:          # no more tools to call: this text is the result
        update["facts"] = reply.text
    return update


def writer(state: TeamState) -> dict:
    reply = llm.invoke([
        SystemMessage("Write the final answer using only these verified facts. Do not add new "
                      f"numbers. At most 6 lines.\nFacts:\n{state['facts']}"),
        HumanMessage(state["task"]),
    ])
    return {"answer": reply.text}


graph = StateGraph(TeamState)
graph.add_node("supervisor", supervisor)
graph.add_node("ip_planner", ip_planner)
graph.add_node("tools", ToolNode(tools, messages_key="planner_messages"))
graph.add_node("writer", writer)
graph.add_edge(START, "supervisor")
graph.add_conditional_edges("supervisor", lambda s: s["next"],
                            {"ip_planner": "ip_planner", "writer": "writer", "FINISH": END})
graph.add_conditional_edges("ip_planner", lambda s: tools_condition(s, messages_key="planner_messages"),
                            {"tools": "tools", END: "supervisor"})
graph.add_edge("tools", "ip_planner")
graph.add_edge("writer", "supervisor")
team = graph.compile()


class MeterHook(BaseCallbackHandler):
    """LLM end events don't carry the node name, so remember it from the start event."""

    def __init__(self) -> None:
        self.node: dict[UUID, str] = {}

    def on_chat_model_start(self, serialized, messages, *, run_id, metadata=None, **kw):
        self.node[run_id] = (metadata or {}).get("langgraph_node", "?")

    def on_llm_end(self, response, *, run_id, **kw):
        usage = getattr(response.generations[0][0].message, "usage_metadata", None) or {}
        # output_tokens already includes Gemini's thinking tokens (langchain-google-genai).
        meter.llm(self.node.pop(run_id, "?"), usage.get("input_tokens", 0), usage.get("output_tokens", 0))

    def on_tool_start(self, serialized, input_str, *, metadata=None, inputs=None, **kw):
        meter.tool((metadata or {}).get("langgraph_node", "?"), serialized.get("name", "?"), inputs or {})


async def run(task: str) -> str:
    final = await team.ainvoke(
        {"task": task, "planner_messages": [], "facts": "", "answer": "", "next": ""},
        config={"callbacks": [MeterHook()], "recursion_limit": 20})   # guard: max 20 node steps
    return final["answer"]
