"""Layer `attachment`: the network attachment the agent's PSC interface plugs into (subnet agent.subnet).

Azure equivalent: the subnet delegation a Foundry hosted agent is injected into, except here the
agent runs in Google's tenant project and only its network interface lands in our VPC.
Agent Runtime (Google side) attaches that interface as the Agent Platform service agent
service-<number>@gcp-sa-aiplatform.iam.gserviceaccount.com: it needs 3 permissions on the attachment.
  agent    POST serviceusage.googleapis.com/v1beta1/projects/{n}/services/aiplatform.googleapis.com:generateServiceIdentity
           (creates the service agent now; otherwise it only exists after the first Agent Platform call
           and setIamPolicy answers 400 for an unknown member)
  role     POST iam.googleapis.com/v1/projects/{id}/roles {roleId, role{includedPermissions}}  (least privilege,
           instead of roles/compute.networkAdmin; a deleted custom role keeps its id 7+ days: undelete it)
  bind     project IAM: service agent -> that role
  attach   POST compute/v1/projects/{id}/regions/{region}/networkAttachments  -> compute Operation
           connectionPreference ACCEPT_AUTOMATIC: any project allowed by IAM may connect
connectionEndpoints[] lists each connected interface and its IP in the subnet once the agent is up.
"""

from __future__ import annotations

import re
import time

from labkit.gcp import iam, project, rest
from labkit.gcp.config import Config, name, project_id
from labkit.gcp.network import base

IAM = "https://iam.googleapis.com/v1"
SU = "https://serviceusage.googleapis.com/v1beta1"
PERMISSIONS = ["compute.networkAttachments.get", "compute.networkAttachments.update", "compute.regionOperations.get"]


def number(c: rest.Client, cfg: Config) -> str:
    if cfg.projectNumber:
        return cfg.projectNumber
    p = project.read(c, cfg)
    if not p or "name" not in p:
        raise rest.GcpError("project not found -> python lab.py up project")
    return p["name"].split("/", 1)[1]


def service_agent(c: rest.Client, cfg: Config) -> str:
    return f"serviceAccount:service-{number(c, cfg)}@gcp-sa-aiplatform.iam.gserviceaccount.com"


def role_id(cfg: Config) -> str:
    return re.sub(r"[^A-Za-z0-9_.]", "_", cfg.namePrefix) + "PscAttach"   # no hyphen allowed in a role id


def role_name(cfg: Config) -> str:
    return f"projects/{project_id(cfg)}/roles/{role_id(cfg)}"


def att_name(cfg: Config) -> str:
    return name(cfg, cfg.agent.subnet)


def att_url(cfg: Config) -> str:
    return f"{base(cfg)}/regions/{cfg.agent.region}/networkAttachments/{att_name(cfg)}"


def probe(c: rest.Client, cfg: Config) -> str | None:
    if not cfg.agent:
        return "no agent in gcp.yaml"
    r = rest.get(c, f"{IAM}/{role_name(cfg)}")
    if not r or r.get("deleted"):
        return f"custom role {role_id(cfg)} missing"
    if sorted(r.get("includedPermissions", [])) != sorted(PERMISSIONS):
        return f"custom role {role_id(cfg)} out of date"
    if iam.missing(iam.policy(c, cfg), service_agent(c, cfg), [role_name(cfg)]):
        return "service agent not bound to the role"
    return None if rest.get(c, att_url(cfg)) else f"network attachment {att_name(cfg)} missing"


def ensure_role(c: rest.Client, cfg: Config) -> None:
    url = f"{IAM}/{role_name(cfg)}"
    r = rest.get(c, url)
    if r and r.get("deleted"):
        r = rest.send(c, "POST", f"{url}:undelete", {"etag": r["etag"]})
    if not r:
        rest.send(c, "POST", f"{IAM}/projects/{project_id(cfg)}/roles", {"roleId": role_id(cfg), "role": {
            "title": f"{cfg.namePrefix} PSC interface attach",
            "description": "Agent Runtime service agent: plug the agent's PSC interface into the network attachment",
            "includedPermissions": PERMISSIONS, "stage": "GA"}})
    elif sorted(r.get("includedPermissions", [])) != sorted(PERMISSIONS):
        rest.send(c, "PATCH", f"{url}?updateMask=includedPermissions",
                  {"includedPermissions": PERMISSIONS, "etag": r["etag"]})
    else:
        print(f"  exists custom role {role_id(cfg)}")


def up(c: rest.Client, cfg: Config) -> None:
    op = rest.send(c, "POST", f"{SU}/projects/{number(c, cfg)}/services/aiplatform.googleapis.com:generateServiceIdentity")
    if op.get("name"):
        rest.wait_op(c, SU, op)
    ensure_role(c, cfg)
    iam.grant(c, cfg, service_agent(c, cfg), [role_name(cfg)])
    if a := rest.get(c, att_url(cfg)):
        print(f"  exists network attachment {a['name']}")
    else:
        subnet = f"regions/{cfg.agent.region}/subnetworks/{name(cfg, cfg.agent.subnet)}"
        rest.wait_compute(c, rest.send(c, "POST", f"{base(cfg)}/regions/{cfg.agent.region}/networkAttachments", {
            "name": att_name(cfg), "connectionPreference": "ACCEPT_AUTOMATIC", "subnetworks": [subnet],
            "description": "Agent Runtime PSC interface"}))
    show(c, cfg)


def show(c: rest.Client, cfg: Config) -> None:
    if not cfg.agent or not (a := rest.get(c, att_url(cfg))):
        return
    ends = [f"{e.get('ipAddress', '?')} {e.get('status', '')} project {e.get('projectIdOrNum', '?')}"
            for e in a.get("connectionEndpoints", [])]
    print(f"  attachment {a['name']} subnet={a['subnetworks'][0].rsplit('/', 1)[-1]} "
          f"{a.get('connectionPreference')} endpoints={ends or 'none (no agent connected)'}")


def down(c: rest.Client, cfg: Config) -> None:
    if not cfg.agent:
        return
    if a := rest.get(c, att_url(cfg)):
        # Deleting the agent returns in seconds; Google releases its interfaces afterwards.
        start = time.time()
        while a and a.get("connectionEndpoints") and not c.dry_run:
            if time.time() - start > 900:
                raise rest.GcpError(f"{att_name(cfg)} still has a connected interface after 900s: "
                                    "is the agent still there? python lab.py down agent --yes")
            print(f"  {len(a['connectionEndpoints'])} interface(s) still connected, waiting ({time.time() - start:.0f}s)")
            time.sleep(20)
            a = rest.get(c, att_url(cfg))
        rest.wait_compute(c, rest.send(c, "DELETE", att_url(cfg)))
    else:
        print(f"  attachment {att_name(cfg)}: absent")
    iam.revoke(c, cfg, service_agent(c, cfg), [role_name(cfg)])
    rest.call(c, "DELETE", f"{IAM}/{role_name(cfg)}", ok=(400, 404))   # 400: already deleted
