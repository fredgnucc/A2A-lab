"""Layer `vm`: per entry of gcp.yaml `vms`, a service account and a small VM with no external IP, reached through IAP.

Azure equivalent: a VM with no public IP behind Azure Bastion, except IAP is not a resource:
`gcloud compute ssh --tunnel-through-iap` opens a WebSocket (HTTPS 443) to tunnel.cloudproxy.app
with your Google token, IAP checks IAM (roles/iap.tunnelResourceAccessor, Owner has it) and
connects from 35.235.240.0/20 to the VM's port 22: the firewall rule must allow that range.
  sa       POST iam.googleapis.com/v1/projects/{id}/serviceAccounts
  vm       POST compute/v1/projects/{id}/zones/{zone}/instances               -> compute Operation
  tags     POST .../instances/{vm}/setTags {items, fingerprint}  (when vm.tags changed)
OS Login (metadata enable-oslogin=TRUE): SSH keys are tied to your Google identity through the
OS Login API, not copied into VM metadata; IAM decides who can log in and who gets sudo.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from labkit.gcp import iam, rest
from labkit.gcp.config import Config, Vm, find_vm, name, project_id
from labkit.gcp.network import base

IAM = "https://iam.googleapis.com/v1"
SCOPE = "https://www.googleapis.com/auth/cloud-platform"


def sa_email(cfg: Config, v: Vm) -> str:
    return f"{name(cfg, v.name)}@{project_id(cfg)}.iam.gserviceaccount.com"


def vm_url(cfg: Config, v: Vm) -> str:
    return f"{base(cfg)}/zones/{v.zone}/instances/{name(cfg, v.name)}"


def vm_body(cfg: Config, v: Vm) -> dict:
    subnet = next(s for s in cfg.network.subnets if s.name == v.subnet)
    return {
        "name": name(cfg, v.name),
        "machineType": f"zones/{v.zone}/machineTypes/{v.machineType}",
        "tags": {"items": v.tags},
        "labels": cfg.project.labels,
        "disks": [{"boot": True, "autoDelete": True, "initializeParams": {
            "sourceImage": v.image, "diskSizeGb": str(v.diskGb),
            "diskType": f"zones/{v.zone}/diskTypes/pd-balanced"}}],
        # No accessConfigs = no external IP: nothing on the internet can reach the VM.
        "networkInterfaces": [{"subnetwork": f"regions/{subnet.region}/subnetworks/{name(cfg, subnet.name)}",
                               "stackType": "IPV4_ONLY"}],
        # A dedicated service account, not the Compute default one: it gets roles only when a layer needs them.
        # The cloud-platform scope is the legacy OAuth ceiling; IAM roles are the real limit.
        "serviceAccounts": [{"email": sa_email(cfg, v), "scopes": [SCOPE]}],
        "metadata": {"items": [{"key": "enable-oslogin", "value": "TRUE"}]},
        "shieldedInstanceConfig": {"enableSecureBoot": True, "enableVtpm": True, "enableIntegrityMonitoring": True},
    }


def missing_roles(cfg: Config, v: Vm, pol: dict) -> list[str]:
    return iam.missing(pol, f"serviceAccount:{sa_email(cfg, v)}", v.roles)


def set_tags(c: rest.Client, cfg: Config, v: Vm, i: dict) -> None:
    """Network tags pick which firewall rules apply to the VM. Changing them is its own call; the
    fingerprint is optimistic locking (a stale one gets 412 instead of overwriting someone else's change)."""
    tags = i.get("tags", {})
    if sorted(tags.get("items", [])) == sorted(v.tags):
        return
    rest.wait_compute(c, rest.send(c, "POST", vm_url(cfg, v) + "/setTags",
                                   {"items": v.tags, "fingerprint": tags.get("fingerprint")}))


def probe_one(c: rest.Client, cfg: Config, v: Vm, pol: dict) -> str | None:
    i = rest.get(c, vm_url(cfg, v))
    if not i:
        return "not found"
    if i["status"] != "RUNNING":
        return i["status"]
    if sorted(i.get("tags", {}).get("items", [])) != sorted(v.tags):
        return f"tags {i.get('tags', {}).get('items', [])}, gcp.yaml wants {v.tags}"
    missing = missing_roles(cfg, v, pol)
    return f"roles missing: {', '.join(missing)}" if missing else None


def probe(c: rest.Client, cfg: Config) -> str | None:
    if not cfg.vms:
        return "no vms in gcp.yaml"
    pol = iam.policy(c, cfg)
    bad = [f"{name(cfg, v.name)} {b}" for v in cfg.vms if (b := probe_one(c, cfg, v, pol))]
    return "; ".join(bad) or None


def ensure_sa(c: rest.Client, cfg: Config, v: Vm) -> None:
    pid, email = project_id(cfg), sa_email(cfg, v)
    if rest.get(c, f"{IAM}/projects/{pid}/serviceAccounts/{email}"):
        print(f"  exists service account {email}")
        return
    rest.send(c, "POST", f"{IAM}/projects/{pid}/serviceAccounts", {
        "accountId": name(cfg, v.name), "serviceAccount": {"displayName": f"VM {name(cfg, v.name)}"}})


def up_one(c: rest.Client, cfg: Config, v: Vm) -> None:
    ensure_sa(c, cfg, v)
    i = rest.get(c, vm_url(cfg, v))
    if i:
        print(f"  exists vm {i['name']} {i['status']}")
        if i["status"] == "TERMINATED":
            rest.wait_compute(c, rest.send(c, "POST", vm_url(cfg, v) + "/start"))
        set_tags(c, cfg, v, i)
    else:
        url = f"{base(cfg)}/zones/{v.zone}/instances"
        for attempt in range(10):
            r = rest.call(c, "POST", url, vm_body(cfg, v), ok=(400, 404))
            if r is None or r.status_code < 400:
                break
            # A service account created seconds ago is not visible to Compute everywhere yet.
            if not any(k in r.text.lower() for k in ("service account", "serviceaccount")) or attempt == 9:
                raise rest.GcpError(f"POST {url} -> {r.status_code} {r.text[:800]}")
            print("  service account not visible to Compute yet, retrying in 10s")
            time.sleep(10)
        rest.wait_compute(c, None if r is None else r.json())
    iam.grant(c, cfg, f"serviceAccount:{sa_email(cfg, v)}", v.roles)
    show_one(c, cfg, v)


def up(c: rest.Client, cfg: Config) -> None:
    for v in cfg.vms:
        up_one(c, cfg, v)


def show_one(c: rest.Client, cfg: Config, v: Vm) -> None:
    i = rest.get(c, vm_url(cfg, v))
    if not i:
        print(f"  vm {name(cfg, v.name)}: not found")
        return
    nic = i["networkInterfaces"][0]
    external = [a.get("natIP") for a in nic.get("accessConfigs", [])]
    print(f"  vm {i['name']} {i['status']} {i['machineType'].rsplit('/', 1)[-1]} zone={v.zone} "
          f"ip={nic['networkIP']} external={external or 'none'} tags={i.get('tags', {}).get('items', [])} "
          f"sa={i.get('serviceAccounts', [{}])[0].get('email')}")


def show(c: rest.Client, cfg: Config) -> None:
    for v in cfg.vms:
        show_one(c, cfg, v)


def down_one(c: rest.Client, cfg: Config, v: Vm) -> None:
    if rest.get(c, vm_url(cfg, v)):
        rest.wait_compute(c, rest.send(c, "DELETE", vm_url(cfg, v)))   # the boot disk goes too (autoDelete)
    else:
        print(f"  vm {name(cfg, v.name)}: absent")
    iam.revoke(c, cfg, f"serviceAccount:{sa_email(cfg, v)}")
    rest.call(c, "DELETE", f"{IAM}/projects/{project_id(cfg)}/serviceAccounts/{sa_email(cfg, v)}", ok=(404,))


def down(c: rest.Client, cfg: Config) -> None:
    for v in cfg.vms:
        down_one(c, cfg, v)


def pick(cfg: Config, short: str | None) -> Vm:
    """--vm <name>, or the only VM."""
    if short:
        try:
            return find_vm(cfg, short)
        except ValueError as e:
            raise rest.GcpError(str(e)) from None
    if len(cfg.vms) != 1:
        raise rest.GcpError(f"which vm? python lab.py ssh --vm <{'|'.join(v.name for v in cfg.vms) or 'none in gcp.yaml'}>")
    return cfg.vms[0]


def gcloud() -> str:
    found = shutil.which("gcloud")
    default = Path(os.environ.get("LOCALAPPDATA", "")) / "Google/Cloud SDK/google-cloud-sdk/bin/gcloud.cmd"
    if found or default.exists():
        return found or str(default)
    raise rest.GcpError("gcloud not found: install the Google Cloud CLI (docs/gcp/access.md)")


def ssh(c: rest.Client, cfg: Config, v: Vm, command: str | None) -> int:
    """The one place gcloud is used for more than login: it implements the IAP WebSocket tunnel
    and the OS Login key upload. It gets the lab's ADC token (--access-token-file, a temp file
    deleted afterwards), so no separate `gcloud auth login` is needed."""
    args = [gcloud(), "compute", "ssh", name(cfg, v.name), f"--project={project_id(cfg)}",
            f"--zone={v.zone}", "--tunnel-through-iap",
            *([f"--command={command}", "--quiet"] if command else [])]   # --quiet: no prompts (key, host)
    print("  " + " ".join(args[1:]))
    fd, path = tempfile.mkstemp(prefix="adc-", suffix=".token")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(rest.token(c))
        # OS Login registers the SSH key under users/<account>; with a bare token gcloud has no account.
        return subprocess.call([*args, f"--access-token-file={path}", f"--account={rest.whoami(c)['email']}"])
    finally:
        os.remove(path)
