"""Layer `mcp`: the tiny MCP server (agents/gcp/vm_mcp/server.py) on the VM named mcp.vm, port <mcp.port>.

Installed without SSH: the server travels in the VM's metadata as a startup script, the guest
agent runs it as root at every boot, and the script reports back through a guest attribute.
Azure equivalent: Custom Script Extension (script in) + the extension's instance view (status out).
  script   POST compute/v1/.../instances/{vm}/setMetadata {fingerprint, items}  -> compute Operation
  reboot   POST .../instances/{vm}/reset   (startup scripts only run at boot; hard reset, ~30 s)
  status   GET  .../instances/{vm}/getGuestAttributes?variableKey=a2amc/mcp  -> "ok <sha>" | "error ..."
Nothing is written to disk: the server lives in /run (RAM) as a transient systemd unit, so
removing the metadata and rebooting (`down mcp`) leaves nothing behind.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import time
from pathlib import Path

from labkit.gcp import rest
from labkit.gcp.config import Config, find_vm
from labkit.gcp import vm

SERVER = Path(__file__).resolve().parents[2] / "agents" / "gcp" / "vm_mcp" / "server.py"
UNIT = "a2amc-mcp"
ATTR = "a2amc/mcp"   # guest attribute namespace/key


def sha() -> str:
    return hashlib.sha256(SERVER.read_bytes()).hexdigest()[:12]


def script(cfg: Config) -> str:
    """Bash run by google-startup-scripts.service. gzip+base64 keeps it small; the self-test
    calls tools/list on localhost before reporting ok."""
    payload = base64.b64encode(gzip.compress(SERVER.read_bytes(), mtime=0)).decode()
    port = cfg.mcp.port
    return f"""#!/bin/bash
# Written by lab.py (layer mcp). Runs as root at every boot; journalctl -u google-startup-scripts
set -u
report() {{ curl -s -X PUT -H 'Metadata-Flavor: Google' --data "$1" \\
  http://metadata.google.internal/computeMetadata/v1/instance/guest-attributes/{ATTR}; }}
mkdir -p /run/a2amc-mcp
echo '{payload}' | base64 -d | gunzip > /run/a2amc-mcp/server.py
chmod 0644 /run/a2amc-mcp/server.py
systemctl stop {UNIT} 2>/dev/null; systemctl reset-failed {UNIT} 2>/dev/null
# DynamicUser: a throwaway unprivileged uid; the server can read files and resolve names, nothing more.
systemd-run --unit={UNIT} -p DynamicUser=yes -p ProtectSystem=strict -p ProtectHome=yes \\
  -p NoNewPrivileges=yes -p Restart=on-failure /usr/bin/python3 /run/a2amc-mcp/server.py {port}
out=""
for i in $(seq 1 20); do
  out=$(curl -s -m 2 -X POST -H 'Content-Type: application/json' \\
    --data '{{"jsonrpc":"2.0","id":1,"method":"tools/list"}}' http://127.0.0.1:{port}/mcp) && [ -n "$out" ] && break
  sleep 1
done
case "$out" in *whoami*) report "ok {sha()}" ;; *) report "error: ${{out:-no answer on port {port}}}" ;; esac
"""


def vm_url(cfg: Config) -> str:
    return vm.vm_url(cfg, find_vm(cfg, cfg.mcp.vm))


def metadata(i: dict) -> dict:
    return {m["key"]: m.get("value", "") for m in i.get("metadata", {}).get("items", [])}


def status(c: rest.Client, cfg: Config) -> str:
    r = rest.get(c, f"{vm_url(cfg)}/getGuestAttributes?variableKey={ATTR}", ok=(400, 404))
    return (r or {}).get("variableValue", "")


def set_metadata(c: rest.Client, cfg: Config, i: dict, items: dict) -> None:
    """setMetadata replaces the whole list: send every key back with the fingerprint we read
    (a concurrent change gets 412 instead of being overwritten)."""
    rest.wait_compute(c, rest.send(c, "POST", f"{vm_url(cfg)}/setMetadata", {
        "fingerprint": i["metadata"]["fingerprint"], "items": [{"key": k, "value": v} for k, v in items.items()]}))


def probe(c: rest.Client, cfg: Config) -> str | None:
    if not cfg.mcp:
        return "no mcp in gcp.yaml"
    i = rest.get(c, vm_url(cfg))
    if not i:
        return "no vm"
    if metadata(i).get("startup-script") != script(cfg):
        return "startup script missing or out of date"
    st = status(c, cfg)
    return None if st == f"ok {sha()}" else (st or "no status reported yet")


def up(c: rest.Client, cfg: Config) -> None:
    i = rest.get(c, vm_url(cfg), ok=())
    items, want = metadata(i), {"startup-script": script(cfg), "enable-guest-attributes": "TRUE"}
    changed = any(items.get(k) != v for k, v in want.items())
    if not changed and status(c, cfg) == f"ok {sha()}":
        print(f"  exists mcp server {sha()} on port {cfg.mcp.port}")
        return
    if changed:
        set_metadata(c, cfg, i, {**items, **want})
    else:
        print("  script up to date but the server did not report ok: rebooting to run it again")
    rest.wait_compute(c, rest.send(c, "POST", f"{vm_url(cfg)}/reset"))
    if c.dry_run:
        return
    start, st = time.time(), ""
    while time.time() - start < 240:
        time.sleep(5)
        st = status(c, cfg)
        if st == f"ok {sha()}":
            print(f"  mcp server {sha()} ok on port {cfg.mcp.port} after {time.time() - start:.0f}s")
            return
        if st.startswith("error"):
            break
    raise rest.GcpError(f"mcp server not ready: {st or 'no status after 240s'}. "
                        f"Look on the VM: python lab.py ssh --command \"sudo journalctl -u google-startup-scripts -u {UNIT} -n 30\"")


def show(c: rest.Client, cfg: Config) -> None:
    if not cfg.mcp or not (i := rest.get(c, vm_url(cfg))):
        return
    ip = i["networkInterfaces"][0]["networkIP"]
    print(f"  mcp http://{ip}:{cfg.mcp.port}/mcp script={'yes' if 'startup-script' in metadata(i) else 'no'} "
          f"status={status(c, cfg) or 'none'} (local {sha()})")


def down(c: rest.Client, cfg: Config) -> None:
    i = rest.get(c, vm_url(cfg))
    if not i or "startup-script" not in metadata(i):
        print("  mcp: absent")
        return
    items = {k: v for k, v in metadata(i).items() if k not in ("startup-script", "enable-guest-attributes")}
    set_metadata(c, cfg, i, items)
    # The server only lives in /run and a transient unit: a reboot without the script removes it.
    rest.wait_compute(c, rest.send(c, "POST", f"{vm_url(cfg)}/reset"))
