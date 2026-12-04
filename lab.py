"""A2A-Multicloud lab CLI (Google Cloud side). Raw REST, no Terraform, no gcloud for resources.

Before the first run: docs/gcp/access.md (Google account, billing, ADC login, gcp.local.yaml).
  python lab.py status                # target line, one line per layer, the next command
  python lab.py up project --dry-run  # print each write and its body, change nothing
  python lab.py up network -v         # also print the JSON sent and received (-vv: reads and polls too)
  python lab.py up project            # project under its parent, linked to the billing account
  python lab.py up apis               # enable the APIs listed in gcp.yaml (aiplatform, compute, iam)
  python lab.py ask "hello"           # one Gemini call, direct to the model API, tokens printed
  python lab.py up network            # VPC, subnet, firewall rule (SSH from IAP only)
  python lab.py up vm                 # service account (+ roles) + e2-micro VM, no external IP
  python lab.py up psc                # Google APIs on a private IP + private DNS (aiplatform -> 10.255.0.2)
  python lab.py up mcp                # tiny MCP server on the VM (startup script, reboot, status read back)
  python lab.py up attachment         # network attachment for the agent's PSC interface (+ service agent role)
  python lab.py up agent              # ADK agent on Agent Runtime, Zurich (5-15 min the first time)
  python lab.py agent "call whoami"   # ask the agent; prints each tool call, tool answer and text
  python lab.py ssh [--vm jump] [--command "..."]  # SSH through IAP (gcloud compute ssh --tunnel-through-iap)
  python lab.py show                  # read back what exists
  python lab.py down vm --yes         # delete layers, newest first (agent, attachment, mcp, vm, psc, network)
  python lab.py down --yes            # delete every layer, keep the project (and its APIs: free)
  python lab.py down project --yes    # delete the project itself (30-day soft delete; `up project` restores)
One layer per `up` (no `up all`): check each one, then paste the green `next:` line.
Every run: console in logs/<time>-<command>.log, every change in logs/changes.jsonl.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import time
from pathlib import Path

import requests

from labkit.gcp import agent, apis, attachment, gemini, mcp, network, project, psc, rest, vm
from labkit.gcp.config import Config, load, project_id

LAYERS = {"project": project.up, "apis": apis.up, "network": network.up, "vm": vm.up, "psc": psc.up,
          "mcp": mcp.up, "attachment": attachment.up, "agent": agent.up}
NEEDS: dict[str, list[str]] = {"apis": ["project"], "ask": ["apis"], "network": ["apis"], "vm": ["network"],
                               "psc": ["network"], "mcp": ["vm"], "attachment": ["network"],
                               "agent": ["attachment", "mcp"]}
PROBES = {"project": project.probe, "apis": apis.probe, "network": network.probe, "vm": vm.probe, "psc": psc.probe,
          "mcp": mcp.probe, "attachment": attachment.probe, "agent": agent.probe}
_ANSI = re.compile(r"\x1b\[[0-9;]*m")
# Console only (the logs stay plain): green = in place, yellow = not there yet, red = failed.
_PAINT = [(re.compile(r"^(  ok)\b|\b(exists|deployed|RUNNING|roles ok|done in \d+s)\b"), "32"),
          (re.compile(r"^(  --)|\b(missing|waits for|not found|absent|TERMINATED|STOPPED)\b|(\[dry-run\])"), "33"),
          (re.compile(r"^(ERROR)\b"), "31")]


def paint(s: str) -> str:
    if "\x1b" in s:
        return s
    for rx, code in _PAINT:
        s = rx.sub(lambda m: f"\x1b[{code}m{m.group(0)}\x1b[0m", s)
    return s
DOWNS = {"agent": agent.down, "attachment": attachment.down, "mcp": mcp.down, "vm": vm.down, "psc": psc.down,
         "network": network.down}   # deletion order; project: `down project --yes`


def layer_table() -> str:
    rows = [f"  {name:<12} {'needs ' + ', '.join(NEEDS[name]) if name in NEEDS else ''}" for name in LAYERS]
    return "layers, in deployment order:\n" + "\n".join(rows) + "\n\nwhere am I / what's next: python lab.py status"


def target(c: rest.Client, cfg: Config) -> None:
    """Who is calling and where the lab goes, before anything else."""
    me = rest.whoami(c)
    print(f"target: account {me.get('email', '?')} | parent {cfg.parent or 'none'} | "
          f"billing {rest.mask(cfg.billingAccount)} | project {project_id(cfg)}")


def walk(c: rest.Client, cfg: Config, show: bool = False) -> str | None:
    """Probe every layer in order; return the first one to deploy (None: all deployed)."""
    done, nxt = {}, None
    for layer in LAYERS:
        waits = [d for d in NEEDS.get(layer, []) if not done.get(d)]
        # Probing before the prerequisite is there only gives 403s (API disabled) or 404s.
        bad = f"waits for {', '.join(waits)}" if waits else PROBES[layer](c, cfg)
        done[layer] = bad is None
        if show:
            print(f"  {'ok' if done[layer] else '--':<4} {layer:<12} {'deployed' if bad is None else bad}")
        if not done[layer] and nxt is None and all(done.get(d) for d in NEEDS.get(layer, [])):
            nxt = layer
    return nxt


def green(s: str) -> str:
    return f"\033[32m{s}\033[0m" if sys.stdout.isatty() else s


def next_hint(c: rest.Client, cfg: Config, cmd: str = "", layer: str = "") -> None:
    """The one command to paste next, in green. After a dry run: the same layer for real."""
    if cmd == "up" and c.dry_run:
        line = f"python lab.py up {layer}"
    else:
        nxt = walk(c, cfg)
        line = f"python lab.py up {nxt} --dry-run" if nxt else "every layer is deployed: python lab.py show"
    print("next: " + green(line))


def status(c: rest.Client, cfg: Config) -> None:
    print("lab status")
    nxt = walk(c, cfg, show=True)
    print("next: " + green(f"python lab.py up {nxt} --dry-run" if nxt else "every layer is deployed: python lab.py show"))


def check_needs(c: rest.Client, cfg: Config, layers: list[str]) -> None:
    missing = [f"  {layer} needs {dep} ({bad}) -> python lab.py up {dep}"
               for layer in layers for dep in NEEDS.get(layer, [])
               if dep not in layers and (bad := PROBES[dep](c, cfg))]
    if missing:
        raise rest.GcpError("prerequisites missing, nothing was changed:\n" + "\n".join(missing))


class _Tee:
    """Console output also goes to the run log (without colour codes)."""
    def __init__(self, stream, log):
        self.stream, self.log = stream, log

    def write(self, s):
        self.stream.write(paint(s) if self.stream.isatty() else s)
        self.log.write(_ANSI.sub("", s))
        self.log.flush()
        return len(s)

    def flush(self):
        self.stream.flush()

    def __getattr__(self, name):
        return getattr(self.stream, name)


def start_logs(c: rest.Client, args: argparse.Namespace) -> Path:
    logs = Path(__file__).with_name("logs")
    logs.mkdir(exist_ok=True)
    layers = getattr(args, "layers", None) or ([args.layer] if getattr(args, "layer", None) else [])
    c.run = time.strftime("%Y%m%d-%H%M%S") + "-" + "-".join([args.cmd, *layers])
    c.run += "-dry-run" if c.dry_run else ""
    c.journal = str(logs / "changes.jsonl")
    log = open(logs / f"{c.run}.log", "a", encoding="utf-8")
    log.write(f"# {time.strftime('%Y-%m-%d %H:%M:%S %z')}  python lab.py {' '.join(sys.argv[1:])}\n")
    sys.stdout, sys.stderr = _Tee(sys.stdout, log), _Tee(sys.stderr, log)
    return logs / f"{c.run}.log"


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=str(Path(__file__).with_name("gcp.yaml")))
    sub = ap.add_subparsers(dest="cmd", required=True)
    v = argparse.ArgumentParser(add_help=False)
    v.add_argument("-v", "--verbose", action="count", default=0,
                   help="-v: request and response JSON of each write, -vv: also reads and operation polls")
    p_up = sub.add_parser("up", parents=[v], epilog=layer_table(), formatter_class=argparse.RawDescriptionHelpFormatter)
    p_up.add_argument("layer", nargs="?", help="one layer per run")
    p_up.add_argument("--dry-run", action="store_true")
    sub.add_parser("status", parents=[v])
    sub.add_parser("show", parents=[v])
    p_ask = sub.add_parser("ask", parents=[v])
    p_ask.add_argument("prompt")
    p_ask.add_argument("--dry-run", action="store_true")
    p_agent = sub.add_parser("agent", parents=[v], help="ask the deployed agent (-v: request, -vv: every event)")
    p_agent.add_argument("prompt")
    p_ssh = sub.add_parser("ssh", parents=[v])
    p_ssh.add_argument("--command")
    p_ssh.add_argument("--vm", help="a vms name in gcp.yaml (default: the only one)")
    p_down = sub.add_parser("down", parents=[v])
    p_down.add_argument("layers", nargs="*", metavar="layer",
                        help=f"any of {', '.join(DOWNS)} (none = all of them, the project stays); or project alone")
    p_down.add_argument("--yes", action="store_true", required=True)
    p_down.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    if args.cmd == "down" and (bad := [x for x in args.layers if x not in [*DOWNS, "project"]]):
        print(f"lab.py down: unknown layer {', '.join(bad)} (one of {', '.join(DOWNS)}, project)", file=sys.stderr)
        return 2
    if args.cmd == "down" and "project" in args.layers and len(args.layers) > 1:
        print("lab.py down: project goes alone (it deletes everything in it): python lab.py down project --yes",
              file=sys.stderr)
        return 2
    if args.cmd == "up" and args.layer not in LAYERS:
        p_up.print_usage(sys.stderr)
        print(f"lab.py up: {'unknown layer ' + args.layer if args.layer else 'which layer?'}\n\n{layer_table()}",
              file=sys.stderr)
        return 2
    try:
        cfg = load(args.config)
    except (KeyError, ValueError) as e:
        print(f"CONFIG {e}", file=sys.stderr)
        return 2
    if sys.platform == "win32":
        os.system("")   # turns on ANSI colours in the classic Windows console (no-op in Windows Terminal)
    c = rest.Client(dry_run=getattr(args, "dry_run", False), verbose=args.verbose)
    log = start_logs(c, args)
    try:
        target(c, cfg)
        if args.cmd == "up":
            check_needs(c, cfg, [args.layer])
            print(f"== {args.layer}")
            LAYERS[args.layer](c, cfg)
            next_hint(c, cfg, "up", args.layer)
        elif args.cmd == "status":
            status(c, cfg)
        elif args.cmd == "show":
            project.show(c, cfg)
            apis.show(c, cfg)
            if cfg.network:
                network.show(c, cfg)
            vm.show(c, cfg)
            psc.show(c, cfg)
            mcp.show(c, cfg)
            attachment.show(c, cfg)
            agent.show(c, cfg)
        elif args.cmd == "ask":
            check_needs(c, cfg, ["ask"])
            gemini.ask(c, cfg, args.prompt)
        elif args.cmd == "agent":
            agent.ask(c, cfg, args.prompt)
        elif args.cmd == "ssh":
            # Only a running VM is needed here, not the whole vm layer (roles are for API calls).
            v = vm.pick(cfg, args.vm)
            if (st := (rest.get(c, vm.vm_url(cfg, v)) or {}).get("status")) != "RUNNING":
                raise rest.GcpError(f"vm {v.name} {st or 'not found'} -> python lab.py up vm")
            return vm.ssh(c, cfg, v, args.command)
        elif args.cmd == "down" and args.layers == ["project"]:
            project.down(c, cfg)
        elif args.cmd == "down":
            for layer in [x for x in DOWNS if x in (args.layers or DOWNS)]:   # DOWNS is in deletion order
                print(f"== down {layer}")
                DOWNS[layer](c, cfg)
            if not c.dry_run:
                next_hint(c, cfg)
        return 0
    except (rest.GcpError, requests.RequestException) as e:
        print(f"ERROR {e}", file=sys.stderr)
        return 1
    finally:
        print(f"log: {log.relative_to(Path(__file__).parent)} | changes: logs/changes.jsonl")


if __name__ == "__main__":
    sys.exit(main())
