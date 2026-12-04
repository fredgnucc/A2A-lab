"""Layer `agent`: the ADK agent agents/gcp/architect on Agent Runtime (ex Agent Engine), with a PSC interface.

Azure equivalent: a Foundry hosted agent (container built and run by the platform, VNet-injected).
No container to build here: the source travels inline as a base64 tar.gz, Agent Runtime installs
requirements.txt and runs agent.app (an AdkApp) as the service account <prefix>-<name>.
  sa       POST iam.googleapis.com/v1/projects/{id}/serviceAccounts  + project roles (agent.roles)
  create   POST {region}-aiplatform.googleapis.com/v1beta1/projects/{id}/locations/{region}/reasoningEngines
           {displayName, labels, spec{agentFramework, serviceAccount, classMethods, sourceCodeSpec, deploymentSpec}}
           -> long-running operation (build + first start, ~5-15 min)
  update   PATCH .../reasoningEngines/{n}?updateMask=...  when the source, the env or the sizing changed
           (label a2amc-src = hash of all of it). The PSC interface itself can't be changed: delete first.
  query    POST {region}-aiplatform.googleapis.com/v1/{engine}:streamQuery?alt=sse
           {class_method: async_stream_query, input{user_id, message}}  -> server-sent ADK events
Settings reach the agent as env vars A2AMC_* (GOOGLE_CLOUD_* are reserved: the runtime sets them).
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import tarfile
from pathlib import Path

import requests

from labkit.gcp import attachment, iam, rest
from labkit.gcp.config import Config, find_vm, name, project_id
from labkit.gcp.vm import vm_url

SRC = Path(__file__).resolve().parents[2] / "agents" / "gcp" / "architect"
FILES = ["agent.py", "requirements.txt"]
IAM = "https://iam.googleapis.com/v1"
PYTHON = "3.13"
LABEL = "a2amc-src"
# The one method the lab calls. The SDK derives this list from AdkApp.register_operations();
# the runtime only routes :streamQuery / :query to the methods declared here.
CLASS_METHODS = [{
    "name": "async_stream_query", "api_mode": "async_stream",
    "description": "Streams ADK events for one message.",
    "parameters": {"type": "object", "required": ["message", "user_id"], "properties": {
        "message": {"anyOf": [{"type": "string"}, {"type": "object", "additionalProperties": True}]},
        "user_id": {"type": "string"},
        "session_id": {"type": "string", "nullable": True},
        "session_events": {"type": "array", "nullable": True},
        "run_config": {"type": "object", "nullable": True}}},
}]
MASK = ",".join(["labels", "spec.service_account", "spec.class_methods", "spec.source_code_spec",
                 "spec.deployment_spec.env", "spec.deployment_spec.min_instances",
                 "spec.deployment_spec.max_instances", "spec.deployment_spec.resource_limits"])


def host(cfg: Config, version: str = "v1beta1") -> str:
    return f"https://{cfg.agent.region}-aiplatform.googleapis.com/{version}"


def parent(cfg: Config) -> str:
    return f"projects/{project_id(cfg)}/locations/{cfg.agent.region}"


def sa_email(cfg: Config) -> str:
    return f"{name(cfg, cfg.agent.name)}@{project_id(cfg)}.iam.gserviceaccount.com"


def archive() -> bytes:
    """Files at the archive root (the runtime imports agent from the working dir). Fixed mtime/owner:
    the same source gives the same bytes, so the hash only moves when a file does."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz", format=tarfile.PAX_FORMAT) as tar:
        for f in FILES:
            data = (SRC / f).read_bytes()
            info = tarfile.TarInfo(f)
            info.size, info.mode, info.mtime = len(data), 0o644, 0
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def vm_mcp(c: rest.Client, cfg: Config) -> str:
    """http://<VM private IP>:<port>/mcp, read live: the agent dials it through its PSC interface."""
    i = rest.get(c, vm_url(cfg, find_vm(cfg, cfg.mcp.vm)))
    if not i:
        raise rest.GcpError(f"vm {cfg.mcp.vm} not found -> python lab.py up vm")
    return f"http://{i['networkInterfaces'][0]['networkIP']}:{cfg.mcp.port}/mcp"


def context(cfg: Config, mcp_url: str) -> str:
    """Lab facts for the instruction, from gcp.yaml (no project number, no billing)."""
    lines = [f"- project {project_id(cfg)}, VPC {name(cfg, cfg.network.name)}"]
    lines += [f"- subnet {name(cfg, s.name)} {s.cidr} in {s.region}" for s in cfg.network.subnets]
    lines += [f"- vm {name(cfg, v.name)} in {v.zone}, subnet {name(cfg, v.subnet)}" for v in cfg.vms]
    lines.append(f"- MCP server on vm {name(cfg, cfg.mcp.vm)}: {mcp_url}")
    if cfg.psc:
        lines.append(f"- Private Service Connect endpoint for Google APIs: {cfg.psc.ip}")
    lines.append(f"- your PSC interface takes an IP in subnet {name(cfg, cfg.agent.subnet)} "
                 f"(network attachment {attachment.att_name(cfg)})")
    return "\n".join(lines)


def env(cfg: Config, mcp_url: str) -> dict[str, str]:
    a = cfg.agent
    return {"A2AMC_MODEL": a.model.name, "A2AMC_MODEL_LOCATION": a.model.location, "A2AMC_VM_MCP": mcp_url,
            "A2AMC_GOOGLE_MCP": json.dumps(a.googleMcp, separators=(",", ":")), "A2AMC_CONTEXT": context(cfg, mcp_url)}


def body(cfg: Config, mcp_url: str) -> dict:
    a, tgz = cfg.agent, archive()
    spec = {
        "agentFramework": "google-adk",
        "serviceAccount": sa_email(cfg),
        "classMethods": CLASS_METHODS,
        "sourceCodeSpec": {
            "inlineSource": {"sourceArchive": base64.b64encode(tgz).decode()},
            "pythonSpec": {"version": PYTHON, "entrypointModule": "agent", "entrypointObject": "app",
                           "requirementsFile": "requirements.txt"}},
        "deploymentSpec": {
            "env": [{"name": k, "value": v} for k, v in env(cfg, mcp_url).items()],
            "pscInterfaceConfig": {"networkAttachment":
                                   f"projects/{project_id(cfg)}/regions/{a.region}/networkAttachments/{attachment.att_name(cfg)}"},
            "minInstances": a.minInstances, "maxInstances": a.maxInstances,
            "resourceLimits": {"cpu": a.cpu, "memory": a.memory}},
    }
    # Hash the inputs, not the gzip: what matters is what the agent runs with.
    digest = hashlib.sha256(json.dumps({"files": {f: (SRC / f).read_text() for f in FILES},
                                        "spec": {**spec, "sourceCodeSpec": None}}, sort_keys=True).encode())
    return {"displayName": name(cfg, a.name), "description": "A2A-Multicloud architect (ADK)",
            "labels": {**cfg.project.labels, LABEL: digest.hexdigest()[:12]}, "spec": spec}


def find(c: rest.Client, cfg: Config) -> dict | None:
    r = rest.get(c, f"{host(cfg)}/{parent(cfg)}/reasoningEngines?filter=display_name=%22{name(cfg, cfg.agent.name)}%22")
    found = (r or {}).get("reasoningEngines", [])
    return found[0] if found else None


def probe(c: rest.Client, cfg: Config) -> str | None:
    if not cfg.agent:
        return "no agent in gcp.yaml"
    e = find(c, cfg)
    if not e:
        return "not found"
    if e.get("labels", {}).get(LABEL) != body(cfg, vm_mcp(c, cfg))["labels"][LABEL]:
        return "source or settings changed"
    missing = iam.missing(iam.policy(c, cfg), f"serviceAccount:{sa_email(cfg)}", cfg.agent.roles)
    return f"roles missing: {', '.join(missing)}" if missing else None


def ensure_sa(c: rest.Client, cfg: Config) -> None:
    pid, email = project_id(cfg), sa_email(cfg)
    if rest.get(c, f"{IAM}/projects/{pid}/serviceAccounts/{email}"):
        print(f"  exists service account {email}")
    else:
        rest.send(c, "POST", f"{IAM}/projects/{pid}/serviceAccounts", {
            "accountId": name(cfg, cfg.agent.name), "serviceAccount": {"displayName": f"Agent {name(cfg, cfg.agent.name)}"}})
    iam.grant(c, cfg, f"serviceAccount:{email}", cfg.agent.roles)


def up(c: rest.Client, cfg: Config) -> None:
    ensure_sa(c, cfg)
    want, e = body(cfg, vm_mcp(c, cfg)), find(c, cfg)
    if e and e.get("labels", {}).get(LABEL) == want["labels"][LABEL]:
        print(f"  exists agent {e['name']} ({LABEL} {want['labels'][LABEL]})")
    else:
        if e:
            print(f"  agent changed ({LABEL} {e.get('labels', {}).get(LABEL)} -> {want['labels'][LABEL]}): updating")
            spec = dict(want["spec"])
            spec["deploymentSpec"] = {k: v for k, v in spec["deploymentSpec"].items() if k != "pscInterfaceConfig"}
            op = rest.send(c, "PATCH", f"{host(cfg)}/{e['name']}?updateMask={MASK}", {**want, "spec": spec})
        else:
            op = rest.send(c, "POST", f"{host(cfg)}/{parent(cfg)}/reasoningEngines", want)
        if not op:   # dry-run
            return
        print("  waiting for Agent Runtime: install requirements, build, start (5-15 min)")
        rest.wait_op(c, host(cfg), op, timeout=1800)
    show(c, cfg)


def show(c: rest.Client, cfg: Config) -> None:
    if not cfg.agent or not (e := find(c, cfg)):
        return
    d = e.get("spec", {}).get("deploymentSpec", {})
    print(f"  agent {e['name']} sa={e.get('spec', {}).get('serviceAccount')} "
          f"{LABEL}={e.get('labels', {}).get(LABEL)} updated={e.get('updateTime')} "
          f"attachment={d.get('pscInterfaceConfig', {}).get('networkAttachment', 'none').rsplit('/', 1)[-1]}")


def down(c: rest.Client, cfg: Config) -> None:
    if not cfg.agent:
        return
    if e := find(c, cfg):
        # force: also deletes the sessions and memories stored under the engine.
        op = rest.send(c, "DELETE", f"{host(cfg)}/{e['name']}?force=true")
        if op.get("name"):
            rest.wait_op(c, host(cfg), op, timeout=900)
    else:
        print(f"  agent {name(cfg, cfg.agent.name)}: absent")
    iam.revoke(c, cfg, f"serviceAccount:{sa_email(cfg)}")
    rest.call(c, "DELETE", f"{IAM}/projects/{project_id(cfg)}/serviceAccounts/{sa_email(cfg)}", ok=(404,))


def ask(c: rest.Client, cfg: Config, message: str, user: str = "lab") -> None:
    """One question, streamed: every tool call, tool answer and text part as the agent produces them."""
    e = find(c, cfg)
    if not e:
        raise rest.GcpError("no agent -> python lab.py up agent")
    url = f"{host(cfg, 'v1')}/{e['name']}:streamQuery?alt=sse"
    req = {"class_method": "async_stream_query", "input": {"user_id": user, "message": message}}
    if c.verbose:
        rest._dump(req, ">")
    with requests.post(url, json=req, stream=True, timeout=600,
                       headers={"Authorization": f"Bearer {rest.token(c)}"}) as r:
        print(f"  POST {url.removeprefix('https://')} -> {r.status_code}")
        if r.status_code >= 400:
            raise rest.GcpError(f"streamQuery -> {r.status_code} {r.text[:1500]}")
        for line in r.iter_lines(decode_unicode=True):
            line = (line or "").removeprefix("data:").strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                print(f"  ? {line[:300]}")
                continue
            if c.verbose >= 2:
                rest._dump(ev, "<")
            if "code" in ev and "message" in ev and "content" not in ev:
                raise rest.GcpError(f"agent error {ev['code']}: {ev['message']}")
            for p in (ev.get("content") or {}).get("parts", []):
                if fc := p.get("function_call"):
                    print(f"  CALL {fc.get('name')} {json.dumps(fc.get('args', {}))}")
                elif fr := p.get("function_response"):
                    print(f"  RESP {fr.get('name')} {json.dumps(fr.get('response', {}))[:600]}")
                elif p.get("text"):
                    print(f"  TEXT {p['text']}")
