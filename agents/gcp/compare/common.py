"""What the three versions (ADK, LangGraph, CrewAI) share, so only the framework changes:
  - TASK: one question with a known right answer (yes / 10.42.0.0/20 / 4092).
  - three tools: plain Python functions; each framework wraps them its own way.
  - MODEL: the same Gemini model and location as `lab.py ask`.
  - meter: counts LLM calls, tokens, tool calls and time. Each framework feeds it from its own hooks.
"""

from __future__ import annotations

import ipaddress
import os
import time
from dataclasses import dataclass, field

PROJECT = os.environ.get("GOOGLE_CLOUD_PROJECT", "")   # set by run.py from the lab config
LOCATION = "global"                 # Gemini answers on global only in this project (gcp.yaml)
MODEL = "gemini-3.5-flash-lite"     # small and cheap, same as `lab.py ask`

TASK = """Our Azure hub VNet uses 10.40.0.0/16 and our GCP lab subnet uses 10.40.128.0/20.
We want a site-to-site VPN between them, without NAT.
1. Do the two ranges overlap?
2. If they do, propose a free /20 inside 10.40.0.0/13 for the GCP subnet,
   avoiding 10.40.0.0/16 (Azure hub) and 10.41.0.0/16 (Azure spokes).
3. How many usable VM IPs does that /20 give on GCP?
Answer for a network engineer, at most 6 lines."""


# ---- tools: exact answers, so the LLM never does IP math in its head ----
# A tool returns {"error": ...} instead of raising: the LLM reads the error and can retry,
# while an exception aborts the whole team (seen: the model asked usable_ips for cloud='aws').

RESERVED = {"gcp": 4, "azure": 5}   # addresses reserved per subnet


def cidr_overlap(a: str, b: str) -> dict:
    """Check whether two IPv4 CIDR ranges overlap, e.g. a='10.40.0.0/16', b='10.40.128.0/20'."""
    try:
        na, nb = ipaddress.ip_network(a, strict=False), ipaddress.ip_network(b, strict=False)
    except ValueError as e:
        return {"error": str(e)}
    return {"a": str(na), "b": str(nb), "overlap": na.overlaps(nb),
            "b_inside_a": nb.subnet_of(na), "a_inside_b": na.subnet_of(nb)}


def free_range(within: str, prefix: int, used: list[str]) -> dict:
    """Return the first /prefix block inside `within` that overlaps none of the `used` CIDR ranges."""
    try:
        taken = [ipaddress.ip_network(u, strict=False) for u in used]
        candidates = ipaddress.ip_network(within, strict=False).subnets(new_prefix=prefix)
        for candidate in candidates:
            if not any(candidate.overlaps(t) for t in taken):
                return {"free": str(candidate)}
    except ValueError as e:
        return {"error": str(e)}
    return {"free": None, "error": f"no free /{prefix} inside {within}"}


def usable_ips(cidr: str, cloud: str) -> dict:
    """Usable VM IPs in one subnet. cloud is 'gcp' (4 reserved addresses per subnet) or 'azure' (5 reserved)."""
    if cloud.lower() not in RESERVED:
        return {"error": f"unknown cloud {cloud!r}, use one of {sorted(RESERVED)}"}
    try:
        total = ipaddress.ip_network(cidr, strict=False).num_addresses
    except ValueError as e:
        return {"error": str(e)}
    reserved = RESERVED[cloud.lower()]
    return {"cidr": cidr, "cloud": cloud, "total": total, "reserved": reserved, "usable": total - reserved}


TOOLS = [cidr_overlap, free_range, usable_ips]


# ---- meter: one row per LLM call, one per tool call ----

# Illustrative prices in USD per 1M tokens, only to compare the versions with each other.
# Check the Vertex AI pricing page before quoting a real cost.
PRICE_IN, PRICE_OUT = 0.10, 0.40


@dataclass
class Meter:
    llm_calls: list[tuple[str, int, int]] = field(default_factory=list)   # (agent, tokens in, tokens out)
    tool_calls: list[tuple[str, str]] = field(default_factory=list)       # (agent, tool)
    start: float = field(default_factory=time.perf_counter)

    def llm(self, agent: str, tokens_in: int, tokens_out: int) -> None:
        self.llm_calls.append((agent, tokens_in, tokens_out))
        print(f"  llm   {agent:<11} in {tokens_in:>5}  out {tokens_out:>4}")

    def tool(self, agent: str, name: str, args: dict) -> None:
        self.tool_calls.append((agent, name))
        print(f"  tool  {agent:<11} {name}({', '.join(f'{k}={v!r}' for k, v in args.items())})")

    def report(self, framework: str) -> None:
        seconds = time.perf_counter() - self.start
        tin = sum(c[1] for c in self.llm_calls)
        tout = sum(c[2] for c in self.llm_calls)
        cost = (tin * PRICE_IN + tout * PRICE_OUT) / 1e6
        print(f"\n{framework}: {len(self.llm_calls)} LLM calls, {len(self.tool_calls)} tool calls, "
              f"tokens in {tin} / out {tout}, {seconds:.1f} s, ~{cost:.6f} USD (illustrative prices)")


meter = Meter()
