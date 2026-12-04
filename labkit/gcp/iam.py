"""Project IAM: one policy document per project, changed by read-modify-write with its etag.

  read   POST cloudresourcemanager.googleapis.com/v1/projects/{id}:getIamPolicy  {options.requestedPolicyVersion: 3}
  write  POST cloudresourcemanager.googleapis.com/v1/projects/{id}:setIamPolicy  {policy}  (etag inside)
A concurrent change makes setIamPolicy answer 409 instead of being silently overwritten; that is
also why callers grant one principal after another, never in parallel.
Azure equivalent: role assignments, except here every assignment of the project lives in one document.
"""

from __future__ import annotations

from labkit.gcp import rest
from labkit.gcp.config import Config, project_id

CRM = "https://cloudresourcemanager.googleapis.com/v1"


def policy(c: rest.Client, cfg: Config) -> dict:
    r = rest.call(c, "POST", f"{CRM}/projects/{project_id(cfg)}:getIamPolicy",
                  {"options": {"requestedPolicyVersion": 3}}, quiet=True, read=True)
    return r.json()


def missing(pol: dict, member: str, roles: list[str]) -> list[str]:
    have = {b["role"] for b in pol.get("bindings", []) if member in b.get("members", []) and "condition" not in b}
    return [r for r in roles if r not in have]


def grant(c: rest.Client, cfg: Config, member: str, roles: list[str]) -> None:
    """member: serviceAccount:<email>. Adds the missing roles, keeps everything else."""
    pol = policy(c, cfg)
    todo = missing(pol, member, roles)
    if not todo:
        print(f"  roles ok for {member.split(':', 1)[1]}: {', '.join(roles) or 'none'}")
        return
    for role in todo:
        b = next((b for b in pol.setdefault("bindings", []) if b["role"] == role and "condition" not in b), None)
        if b:
            b["members"].append(member)
        else:
            pol["bindings"].append({"role": role, "members": [member]})
    pol["version"] = 3
    rest.send(c, "POST", f"{CRM}/projects/{project_id(cfg)}:setIamPolicy", {"policy": pol})


def revoke(c: rest.Client, cfg: Config, member: str, roles: list[str] | None = None) -> None:
    """Remove member from the given roles (all of its roles when None). Done before deleting a
    service account: deleting it alone leaves "deleted:serviceAccount:..." in the policy."""
    pol = policy(c, cfg)
    hit = [b for b in pol.get("bindings", []) if member in b.get("members", []) and (roles is None or b["role"] in roles)]
    if not hit:
        return
    for b in hit:
        b["members"].remove(member)
    pol["bindings"] = [b for b in pol["bindings"] if b["members"]]
    pol["version"] = 3
    rest.send(c, "POST", f"{CRM}/projects/{project_id(cfg)}:setIamPolicy", {"policy": pol})
