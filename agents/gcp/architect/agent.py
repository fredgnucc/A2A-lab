"""Agent `architect` (ADK), deployed by `python lab.py up agent` to Agent Runtime in Zurich.

Runs in a Google-owned tenant project. Two network paths, both visible in the lab:
  - PSC interface -> our VPC (RFC 1918 only): the VM MCP server at A2AMC_VM_MCP (whoami, dns_lookup).
  - Google's own egress: Gemini (location global) and the managed Google MCP servers
    https://<service>.googleapis.com/mcp, called with the service account's token.
Settings come from env vars set by lab.py from gcp.yaml (deploymentSpec.env), nothing is hard-coded:
  A2AMC_MODEL, A2AMC_MODEL_LOCATION, A2AMC_VM_MCP, A2AMC_GOOGLE_MCP (JSON {service: [tools]}), A2AMC_CONTEXT.
Entry point for Agent Runtime: agent.app (an AdkApp).
"""

from __future__ import annotations

import json
import os
import threading

import google.auth
import google.auth.transport.requests
from google.adk.agents import Agent
from google.adk.models import Gemini
from google.adk.tools.mcp_tool import McpToolset, StreamableHTTPConnectionParams
from vertexai.agent_engines import AdkApp

SCOPE = "https://www.googleapis.com/auth/cloud-platform"
_lock = threading.Lock()
_cred = None


def google_headers(_ctx=None) -> dict[str, str]:
    """Bearer token of the agent's service account (metadata server in Agent Runtime, ADC locally).
    x-goog-user-project bills quota to our project."""
    global _cred
    with _lock:
        if _cred is None:
            _cred, _ = google.auth.default(scopes=[SCOPE])
        if not _cred.valid:
            _cred.refresh(google.auth.transport.requests.Request())
        project = os.environ.get("GOOGLE_CLOUD_PROJECT", "")
        return {"Authorization": f"Bearer {_cred.token}", **({"x-goog-user-project": project} if project else {})}


def tools() -> list[McpToolset]:
    out = []
    if url := os.environ.get("A2AMC_VM_MCP"):
        # No auth: the firewall rule (agent subnet -> tcp:8080) is the boundary.
        out.append(McpToolset(connection_params=StreamableHTTPConnectionParams(url=url, timeout=10)))
    for service, allow in json.loads(os.environ.get("A2AMC_GOOGLE_MCP", "{}")).items():
        # tool_filter is the allowlist: the compute server also has create/delete tools.
        out.append(McpToolset(
            connection_params=StreamableHTTPConnectionParams(url=f"https://{service}.googleapis.com/mcp", timeout=30),
            tool_filter=allow, header_provider=google_headers))
    return out


INSTRUCTION = """You are `architect`, a read-only network and cloud architect for a small Google Cloud lab.
Answer briefly and precisely. Prefer facts from your tools over assumptions, and say which tool gave each fact.
- whoami / dns_lookup run on the lab VM; you reach it through your Private Service Connect interface,
  so whoami shows your own source IP inside the lab VPC. dns_lookup shows what the VM resolves, not you.
- The Google MCP tools (compute, logging, ...) read the project's real state. Never try to change anything.
- If a tool fails, retry it at most once with corrected arguments, then quote the error as is.
  Never invent a cause you did not observe.
Lab facts:
{context}"""

root_agent = Agent(
    name="architect",
    model=Gemini(model=os.environ.get("A2AMC_MODEL", "gemini-3.5-flash"),
                 # Agent Runtime sets GOOGLE_CLOUD_LOCATION to its own region; the model may live elsewhere.
                 client_kwargs={"enterprise": True, "location": os.environ.get("A2AMC_MODEL_LOCATION", "global")}),
    description="Read-only architect for the A2A-Multicloud Google Cloud lab.",
    instruction=INSTRUCTION.format(context=os.environ.get("A2AMC_CONTEXT", "(none)")),
    tools=tools(),
)

app = AdkApp(agent=root_agent)
