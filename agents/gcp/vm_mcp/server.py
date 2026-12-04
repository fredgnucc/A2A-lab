"""Tiny MCP server for the jump VM: proves the hosted agent reaches the VPC through its PSC interface.

Standard library only: the VM has no internet access, so no pip install.
MCP streamable HTTP, stateless: every request is one POST /mcp with a JSON-RPC message, answered with
one JSON body (no SSE stream, no session id). Two read-only tools, nothing else is callable:
  whoami      the caller's source IP as this VM sees it (agent subnet = PSC interface path)
  dns_lookup  resolve a name from inside the VPC (private zones included)
Every call is logged to stdout (journald): journalctl -u a2amc-mcp
"""

from __future__ import annotations

import json
import re
import socket
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")
HOSTNAME = re.compile(r"^(?=.{1,253}\.?$)([a-zA-Z0-9_]([a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)*"
                      r"[a-zA-Z0-9]([a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.?$")

TOOLS = [
    {"name": "whoami",
     "description": "Return the caller's source IP and port as seen by the jump VM, and the VM's own name. "
                    "Use it to check which network path a request took.",
     "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
     "annotations": {"readOnlyHint": True}},
    {"name": "dns_lookup",
     "description": "Resolve a DNS name from inside the lab VPC (uses the VPC resolver, so private zones apply). "
                    "Returns the IPv4 addresses.",
     "inputSchema": {"type": "object", "properties": {"name": {"type": "string", "description": "host name"}},
                     "required": ["name"], "additionalProperties": False},
     "annotations": {"readOnlyHint": True}},
]


def whoami(caller: tuple[str, int], _args: dict) -> dict:
    return {"caller_ip": caller[0], "caller_port": caller[1], "server": socket.gethostname()}


def dns_lookup(_caller: tuple[str, int], args: dict) -> dict:
    name = str(args.get("name", ""))
    if not HOSTNAME.match(name):
        raise ValueError(f"not a host name: {name[:80]!r}")
    try:
        infos = socket.getaddrinfo(name, None, socket.AF_INET, socket.SOCK_STREAM)
    except socket.gaierror as e:
        return {"name": name, "addresses": [], "error": e.strerror}
    return {"name": name, "addresses": sorted({i[4][0] for i in infos})}


HANDLERS = {"whoami": whoami, "dns_lookup": dns_lookup}


def rpc(msg: dict, caller: tuple[str, int]) -> dict | None:
    """One JSON-RPC message -> its response, or None for a notification."""
    mid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
    if mid is None:
        return None
    if method == "initialize":
        asked = params.get("protocolVersion")
        result = {"protocolVersion": asked if asked in VERSIONS else VERSIONS[1],
                  "capabilities": {"tools": {"listChanged": False}},
                  "serverInfo": {"name": "a2amc-vm-mcp", "version": "1"}}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        tool = HANDLERS.get(params.get("name"))
        if not tool:
            return {"jsonrpc": "2.0", "id": mid,
                    "error": {"code": -32602, "message": f"unknown tool {params.get('name')!r}"}}
        try:
            out, err = tool(caller, params.get("arguments") or {}), False
        except ValueError as e:
            out, err = {"error": str(e)}, True
        result = {"content": [{"type": "text", "text": json.dumps(out)}], "structuredContent": out, "isError": err}
    else:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"method not found: {method}"}}
    return {"jsonrpc": "2.0", "id": mid, "result": result}


class Handler(BaseHTTPRequestHandler):
    server_version = "a2amc-vm-mcp"

    def _send(self, code: int, body: dict | None = None) -> None:
        data = json.dumps(body).encode() if body is not None else b""
        self.send_response(code)
        if body is not None:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self) -> None:
        if self.path.split("?")[0] != "/mcp":
            return self._send(404, {"error": "POST /mcp"})
        try:
            msg = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 65536)))
        except ValueError:
            return self._send(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
        if not isinstance(msg, dict):   # JSON-RPC batches were removed from MCP in 2025-06-18
            return self._send(400, {"jsonrpc": "2.0", "id": None,
                                    "error": {"code": -32600, "message": "one message per POST"}})
        tool = (msg.get("params") or {}).get("name") if msg.get("method") == "tools/call" else ""
        print(f"{self.client_address[0]}:{self.client_address[1]} {msg.get('method')} {tool or ''}".rstrip(), flush=True)
        reply = rpc(msg, self.client_address)
        if reply is None:
            self._send(202)
        else:
            self._send(200, reply)

    def do_GET(self) -> None:
        self._send(405, {"error": "no SSE stream: POST /mcp only"})   # the spec's answer when there is no stream

    def do_DELETE(self) -> None:
        self._send(405, {"error": "stateless server, no session to delete"})

    def log_message(self, *_args) -> None:   # do_POST prints one line per call instead
        pass


def main() -> None:
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8080
    print(f"a2amc-vm-mcp listening on 0.0.0.0:{port}/mcp", flush=True)
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()


if __name__ == "__main__":
    main()
