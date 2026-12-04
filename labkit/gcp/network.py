"""Layer `network`: one custom-mode VPC, its subnets and its firewall rules.

Azure equivalents: VNet -> VPC network, but GLOBAL (subnets are regional); NSG -> firewall rules,
which belong to the VPC and pick VMs by network tag. Implied rules: deny all ingress, allow all
egress, stateful. A new custom VPC has no subnets and no allow rule: nothing reaches a VM.
  vpc      POST compute/v1/projects/{id}/global/networks                    -> compute Operation
  subnet   POST compute/v1/projects/{id}/regions/{region}/subnetworks
  rule     POST compute/v1/projects/{id}/global/firewalls  (PATCH when the yaml changed)
Enabling the Compute API also creates a `default` auto-mode VPC with SSH/RDP open to 0.0.0.0/0
(unless the org enforces compute.skipDefaultNetworkCreation). removeDefault: true deletes it.
"""

from __future__ import annotations

from labkit.gcp import rest
from labkit.gcp.config import Config, Rule, allowed, name, project_id

COMPUTE = "https://compute.googleapis.com/compute/v1"


def link(self_link: str) -> str:
    """selfLinks come back on the legacy host www.googleapis.com; same API, one host in the logs."""
    return self_link.replace("https://www.googleapis.com/compute/v1", COMPUTE)


def base(cfg: Config) -> str:
    return f"{COMPUTE}/projects/{project_id(cfg)}"


def rule_body(cfg: Config, r: Rule, vpc: str) -> dict:
    return {"name": name(cfg, r.name), "network": f"{base(cfg)}/global/networks/{vpc}", "direction": "INGRESS",
            "priority": 1000, "sourceRanges": r.sources, "allowed": [allowed(a) for a in r.allow],
            "targetTags": r.targetTags, "logConfig": {"enable": r.log}}


def _drift(have: dict, want: dict) -> bool:
    return (sorted(have.get("sourceRanges", [])) != sorted(want["sourceRanges"])
            or have.get("allowed") != want["allowed"]
            or sorted(have.get("targetTags", [])) != sorted(want["targetTags"])
            or have.get("logConfig", {}).get("enable", False) != want["logConfig"]["enable"])


def probe(c: rest.Client, cfg: Config) -> str | None:
    net = cfg.network
    if not net:
        return "no network in gcp.yaml"
    b = base(cfg)
    missing = [] if rest.get(c, f"{b}/global/networks/{name(cfg, net.name)}") else [name(cfg, net.name)]
    missing += [name(cfg, s.name) for s in net.subnets
                if not rest.get(c, f"{b}/regions/{s.region}/subnetworks/{name(cfg, s.name)}")]
    missing += [name(cfg, r.name) for r in net.firewall if not rest.get(c, f"{b}/global/firewalls/{name(cfg, r.name)}")]
    if net.removeDefault and rest.get(c, f"{b}/global/networks/default"):
        missing.append("default network still there")
    return f"missing: {', '.join(missing)}" if missing else None


def up(c: rest.Client, cfg: Config) -> None:
    net, b = cfg.network, base(cfg)
    vpc = name(cfg, net.name)
    if rest.get(c, f"{b}/global/networks/{vpc}"):
        print(f"  exists vpc {vpc}")
    else:
        # REGIONAL: Cloud Routers only advertise subnets of their own region (GLOBAL is for hybrid).
        rest.wait_compute(c, rest.send(c, "POST", f"{b}/global/networks", {
            "name": vpc, "autoCreateSubnetworks": False, "routingConfig": {"routingMode": "REGIONAL"}}))
    for s in net.subnets:
        sn = name(cfg, s.name)
        if rest.get(c, f"{b}/regions/{s.region}/subnetworks/{sn}"):
            print(f"  exists subnet {sn} ({s.region})")
            continue
        # privateIpGoogleAccess: VMs without an external IP can still reach *.googleapis.com.
        rest.wait_compute(c, rest.send(c, "POST", f"{b}/regions/{s.region}/subnetworks", {
            "name": sn, "network": f"{b}/global/networks/{vpc}", "ipCidrRange": s.cidr,
            "privateIpGoogleAccess": s.privateGoogleAccess, "stackType": "IPV4_ONLY"}))
    for r in net.firewall:
        want, url = rule_body(cfg, r, vpc), f"{b}/global/firewalls/{name(cfg, r.name)}"
        have = rest.get(c, url)
        if not have:
            rest.wait_compute(c, rest.send(c, "POST", f"{b}/global/firewalls", want))
        elif _drift(have, want):
            rest.wait_compute(c, rest.send(c, "PATCH", url, want))
        else:
            print(f"  exists rule {want['name']}")
    if net.removeDefault:
        delete_vpc(c, cfg, "default")


def delete_vpc(c: rest.Client, cfg: Config, vpc: str) -> None:
    """A VPC can only be deleted once nothing references it: firewall rules, then subnets, then
    the VPC (its subnet routes and default internet route go with it)."""
    b = base(cfg)
    if not rest.get(c, f"{b}/global/networks/{vpc}"):
        print(f"  vpc {vpc}: absent")
        return
    for fw in (rest.get(c, f"{b}/global/firewalls", ok=()) or {}).get("items", []):
        if fw["network"].endswith(f"/networks/{vpc}"):
            rest.wait_compute(c, rest.send(c, "DELETE", link(fw["selfLink"])))
    net = rest.get(c, f"{b}/global/networks/{vpc}", ok=())
    if not net.get("autoCreateSubnetworks"):   # auto-mode subnets go away with the network itself
        for s in net.get("subnetworks", []):
            rest.wait_compute(c, rest.send(c, "DELETE", link(s)))
    rest.wait_compute(c, rest.send(c, "DELETE", f"{b}/global/networks/{vpc}"))


def show(c: rest.Client, cfg: Config) -> None:
    b = base(cfg)
    for n in (rest.get(c, f"{b}/global/networks", ok=(403,)) or {}).get("items", []):
        print(f"  vpc {n['name']} mode={'auto' if n.get('autoCreateSubnetworks') else 'custom'} "
              f"routing={n.get('routingConfig', {}).get('routingMode')} subnets={len(n.get('subnetworks', []))}")
    for region in sorted({s.region for s in cfg.network.subnets} if cfg.network else set()):
        for s in (rest.get(c, f"{b}/regions/{region}/subnetworks", ok=(403,)) or {}).get("items", []):
            print(f"  subnet {s['name']} {s['ipCidrRange']} {region} gw={s.get('gatewayAddress')} "
                  f"privateGoogleAccess={s.get('privateIpGoogleAccess')}")
    for fw in (rest.get(c, f"{b}/global/firewalls", ok=(403,)) or {}).get("items", []):
        rules = ",".join(f"{a['IPProtocol']}:{'/'.join(a.get('ports', ['*']))}" for a in fw.get("allowed", []))
        print(f"  rule {fw['name']} vpc={fw['network'].rsplit('/', 1)[-1]} {fw['direction']} allow {rules} "
              f"from {','.join(fw.get('sourceRanges', []))} to tags={fw.get('targetTags', 'all')} "
              f"log={fw.get('logConfig', {}).get('enable', False)}")


def down(c: rest.Client, cfg: Config) -> None:
    delete_vpc(c, cfg, name(cfg, cfg.network.name))
