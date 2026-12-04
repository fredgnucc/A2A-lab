"""Offline: the VM MCP server's JSON-RPC handling (no socket, no VM)."""

import json

from agents.gcp.vm_mcp.server import rpc

CALLER = ("10.50.1.2", 40000)


def call(method, params=None, mid=1):
    return rpc({"jsonrpc": "2.0", "id": mid, "method": method, "params": params or {}}, CALLER)


def test_whoami_returns_the_callers_source_ip():
    out = call("tools/call", {"name": "whoami"})["result"]
    assert out["structuredContent"]["caller_ip"] == "10.50.1.2" and out["isError"] is False
    assert json.loads(out["content"][0]["text"]) == out["structuredContent"]


def test_only_allow_listed_tools_run():
    assert call("tools/call", {"name": "shell", "arguments": {"cmd": "id"}})["error"]["code"] == -32602
    bad = call("tools/call", {"name": "dns_lookup", "arguments": {"name": "x; id"}})["result"]
    assert bad["isError"] is True


def test_notifications_get_no_reply_and_versions_are_negotiated():
    assert rpc({"jsonrpc": "2.0", "method": "notifications/initialized"}, CALLER) is None
    assert call("initialize", {"protocolVersion": "2025-06-18"})["result"]["protocolVersion"] == "2025-06-18"
    assert call("initialize", {"protocolVersion": "1999-01-01"})["result"]["protocolVersion"] == "2025-06-18"
