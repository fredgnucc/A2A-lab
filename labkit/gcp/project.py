"""Layer `project`: the project under its parent, linked to the billing account.

A project is the GCP container closest to an Azure subscription + resource group: billing, IAM
and enabled APIs attach to it. It has no location; each resource picks its own region.
  create   POST  cloudresourcemanager.googleapis.com/v3/projects            -> Operation, polled
  billing  PUT   cloudbilling.googleapis.com/v1/projects/{id}/billingInfo
  delete   DELETE cloudresourcemanager.googleapis.com/v3/projects/{id}      -> DELETE_REQUESTED, 30 days
  undelete POST  cloudresourcemanager.googleapis.com/v3/projects/{id}:undelete  (up, while pending deletion)
"""

from __future__ import annotations

import time

from labkit.gcp import rest
from labkit.gcp.config import Config, project_id

CRM = "https://cloudresourcemanager.googleapis.com/v3"
BILLING = "https://cloudbilling.googleapis.com/v1"


def read(c: rest.Client, cfg: Config) -> dict | None:
    """The project, or None. GET answers 403 (not 404) for an id that doesn't exist, so that
    nobody can probe which ids are taken; 403 here means "absent, or not yours"."""
    return rest.get(c, f"{CRM}/projects/{project_id(cfg)}", ok=(403, 404))


def guard(cfg: Config, p: dict) -> None:
    """Stop when the id resolves to a project other than ours (pinned number, or another parent)."""
    number = p["name"].removeprefix("projects/")
    if cfg.projectNumber and number != cfg.projectNumber:
        raise rest.GcpError(f"{p['projectId']} is project number {number}, but gcp.local.yaml says "
                            f"{cfg.projectNumber}: wrong project, nothing was changed")
    if cfg.parent and p.get("parent") != cfg.parent:
        raise rest.GcpError(f"{p['projectId']} has parent {p.get('parent') or 'none'}, gcp.local.yaml says "
                            f"{cfg.parent}: nothing was changed")


def billing(c: rest.Client, cfg: Config) -> dict:
    return rest.get(c, f"{BILLING}/projects/{project_id(cfg)}/billingInfo", ok=()) or {}


def probe(c: rest.Client, cfg: Config) -> str | None:
    """None when the project is ACTIVE and linked to our billing account, else what is missing."""
    p = read(c, cfg)
    if not p:
        return "not found"
    if p["state"] != "ACTIVE":
        return p["state"]
    b = billing(c, cfg)
    if b.get("billingAccountName") != cfg.billingAccount or not b.get("billingEnabled"):
        return "billing not linked"
    return None


def up(c: rest.Client, cfg: Config) -> None:
    pid = project_id(cfg)
    p, undeleted = read(c, cfg), False
    if p and p["state"] == "DELETE_REQUESTED":
        # Soft delete (30 days): undelete brings the project back ACTIVE with what was in it.
        guard(cfg, p)
        op = rest.send(c, "POST", f"{CRM}/projects/{pid}:undelete")
        if c.dry_run:
            return
        p = rest.wait_op(c, CRM, op) if op.get("name") else read(c, cfg)
        undeleted = True
        print(f"  undeleted {pid}: its content comes back too (python lab.py status shows what is up)")
    if not p:
        body = {"projectId": pid, "displayName": cfg.project.displayName, "labels": cfg.project.labels,
                **({"parent": cfg.parent} if cfg.parent else {})}
        r = rest.call(c, "POST", f"{CRM}/projects", body, ok=(409,))
        if r is None:   # dry-run: the project doesn't exist, so neither can its billing link
            rest.call(c, "PUT", f"{BILLING}/projects/{pid}/billingInfo", {"billingAccountName": cfg.billingAccount})
            return
        if r.status_code == 409:
            # Project ids are unique across all of Google Cloud, deleted ones included (30 days).
            raise rest.GcpError(f"project id {pid} is already taken (not visible to you): "
                                "change nameSeed in gcp.yaml and run again")
        p = rest.wait_op(c, CRM, r.json())
    else:
        print(f"  exists {pid}")
    guard(cfg, p)
    b = billing(c, cfg)
    if b.get("billingAccountName") == cfg.billingAccount and b.get("billingEnabled"):
        print("  billing already linked")
    else:
        link(c, cfg, wait=undeleted)
    number = p["name"].removeprefix("projects/")
    print(f"  project {pid} number {number} {p['state']}")
    if not cfg.projectNumber:
        print(f"  -> pin it in gcp.local.yaml:  projectNumber: \"{number}\"\n"
              f"  -> then: gcloud auth application-default set-quota-project {pid}")


def link(c: rest.Client, cfg: Config, wait: bool) -> None:
    """Deleting a project unlinks its billing account, so an undelete has to link it again. Right
    after the undelete Cloud Billing answers 403 for a few minutes (seen 2026-12-01: 403 at +10 s and
    +60 s, 200 at +3 min, with every permission in place): retry 403 only in that case."""
    url, body = f"{BILLING}/projects/{project_id(cfg)}/billingInfo", {"billingAccountName": cfg.billingAccount}
    start = time.time()
    while True:
        r = rest.call(c, "PUT", url, body, ok=(403,) if wait else ())
        if r is None or r.status_code != 403:
            return
        if time.time() - start > 300:
            raise rest.GcpError(f"PUT {url} -> 403 for 5 min after the undelete: run python lab.py up project again")
        print("  billing not ready for the restored project yet, retrying in 20s")
        time.sleep(20)


def show(c: rest.Client, cfg: Config) -> None:
    p = read(c, cfg)
    if not p:
        print(f"  project {project_id(cfg)}: not found")
        return
    b = billing(c, cfg)
    print(f"  project {p['projectId']} {p['name']} {p['state']} parent={p.get('parent') or '-'} "
          f"created {p.get('createTime', '?')[:19]}")
    print(f"  billing {rest.mask(b.get('billingAccountName') or '-')} enabled={b.get('billingEnabled', False)}")


def down(c: rest.Client, cfg: Config) -> None:
    """DELETE marks the project DELETE_REQUESTED: everything in it stops at once and is purged
    after 30 days; the id stays reserved until then (undelete is possible meanwhile)."""
    p = read(c, cfg)
    if not p or p["state"] == "DELETE_REQUESTED":
        print(f"  {project_id(cfg)}: {p['state'] if p else 'not found'}, nothing to delete")
        return
    guard(cfg, p)
    op = rest.send(c, "DELETE", f"{CRM}/projects/{p['projectId']}")
    if op:
        rest.wait_op(c, CRM, op)
