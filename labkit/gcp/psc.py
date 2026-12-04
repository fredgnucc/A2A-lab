"""Layer `psc`: Google APIs on a private IP of the VPC (Private Service Connect endpoint) and
private DNS zones that point the API host names at it.

Azure equivalents: private endpoint + privatelink private DNS zone linked to the VNet. Differences:
one PSC endpoint serves a whole API bundle (all-apis), not one resource; the private zone carries
the real host name (aiplatform.googleapis.com), there is no privatelink CNAME in between.
  ip       POST compute/v1/projects/{id}/global/addresses        purpose PRIVATE_SERVICE_CONNECT
  endpoint POST compute/v1/projects/{id}/global/forwardingRules  target all-apis -> compute Operation
           (also creates a Service Directory namespace and a p.googleapis.com private zone)
  zone     POST dns.googleapis.com/dns/v1/projects/{id}/managedZones          visibility private
  record   POST dns.googleapis.com/dns/v1/projects/{id}/managedZones/{z}/rrsets   A -> endpoint ip
Without this layer the VM reaches the same APIs on Google's public IPs (Private Google Access).
"""

from __future__ import annotations

from labkit.gcp import rest
from labkit.gcp.config import Config, name, project_id, psc_name
from labkit.gcp.network import base

DNS = "https://dns.googleapis.com/dns/v1"


def ip_name(cfg: Config) -> str:
    return name(cfg, f"{cfg.psc.name}-ip")


def zone_name(cfg: Config, host: str) -> str:
    """aiplatform.googleapis.com -> a2amc-aiplatform"""
    return name(cfg, host.removesuffix(".googleapis.com").replace(".", "-"))


def zones(cfg: Config) -> str:
    return f"{DNS}/projects/{project_id(cfg)}/managedZones"


def network_url(cfg: Config) -> str:
    # Cloud DNS documents networkUrl on the legacy host; it is what it stores and returns.
    return f"https://www.googleapis.com/compute/v1/projects/{project_id(cfg)}/global/networks/{name(cfg, cfg.network.name)}"


def probe(c: rest.Client, cfg: Config) -> str | None:
    if not cfg.psc:
        return "no psc in gcp.yaml"
    missing = [] if rest.get(c, f"{base(cfg)}/global/forwardingRules/{psc_name(cfg)}") else [psc_name(cfg)]
    for h in cfg.psc.hosts:
        z = zone_name(cfg, h)
        if not rest.get(c, f"{zones(cfg)}/{z}/rrsets/{h}./A", ok=(403, 404)):
            missing.append(f"{h} A record")
    return f"missing: {', '.join(missing)}" if missing else None


def up(c: rest.Client, cfg: Config) -> None:
    psc, b = cfg.psc, base(cfg)
    vpc = f"projects/{project_id(cfg)}/global/networks/{name(cfg, cfg.network.name)}"
    if a := rest.get(c, f"{b}/global/addresses/{ip_name(cfg)}"):
        print(f"  exists address {a['name']} {a['address']}")
    else:
        rest.wait_compute(c, rest.send(c, "POST", f"{b}/global/addresses", {
            "name": ip_name(cfg), "address": psc.ip, "addressType": "INTERNAL",
            "purpose": "PRIVATE_SERVICE_CONNECT", "network": vpc}))
    if f := rest.get(c, f"{b}/global/forwardingRules/{psc_name(cfg)}"):
        print(f"  exists endpoint {f['name']} -> {f['target']} {f.get('pscConnectionStatus', '')}")
    else:
        # An endpoint can't be updated: changing target or region means delete + create.
        rest.wait_compute(c, rest.send(c, "POST", f"{b}/global/forwardingRules", {
            "name": psc_name(cfg), "IPAddress": f"projects/{project_id(cfg)}/global/addresses/{ip_name(cfg)}",
            "network": vpc, "target": psc.target,
            "serviceDirectoryRegistrations": [{"serviceDirectoryRegion": psc.region}]}))
    for h in psc.hosts:
        z = zone_name(cfg, h)
        if rest.get(c, f"{zones(cfg)}/{z}"):
            print(f"  exists zone {z} ({h})")
        else:
            # A private zone shadows the public one for this VPC: names it doesn't hold answer NXDOMAIN,
            # hence one zone per host instead of googleapis.com.
            rest.send(c, "POST", zones(cfg), {
                "name": z, "dnsName": f"{h}.", "description": f"{h} -> PSC endpoint {psc_name(cfg)}",
                "visibility": "private", "labels": cfg.project.labels,
                "privateVisibilityConfig": {"networks": [{"networkUrl": network_url(cfg)}]}})
        rr = rest.get(c, f"{zones(cfg)}/{z}/rrsets/{h}./A")
        if rr and rr.get("rrdatas") == [psc.ip]:
            print(f"  exists record {h} A {psc.ip}")
        elif rr:
            rest.send(c, "PATCH", f"{zones(cfg)}/{z}/rrsets/{h}./A", {"ttl": 300, "rrdatas": [psc.ip]})
        else:
            rest.send(c, "POST", f"{zones(cfg)}/{z}/rrsets",
                      {"name": f"{h}.", "type": "A", "ttl": 300, "rrdatas": [psc.ip]})
    show(c, cfg)


def show(c: rest.Client, cfg: Config) -> None:
    if not cfg.psc:
        return
    f = rest.get(c, f"{base(cfg)}/global/forwardingRules/{psc_name(cfg)}", ok=(403, 404))
    if f:
        sd = f.get("serviceDirectoryRegistrations", [{}])[0]
        print(f"  endpoint {f['name']} {f['IPAddress']} -> {f['target']} status={f.get('pscConnectionStatus')} "
              f"sd={sd.get('serviceDirectoryRegion')}/{sd.get('namespace')}")
    else:
        print(f"  endpoint {psc_name(cfg)}: not found")
    for z in (rest.get(c, zones(cfg), ok=(403,)) or {}).get("managedZones", []):
        nets = [n["networkUrl"].rsplit("/", 1)[-1] for n in z.get("privateVisibilityConfig", {}).get("networks", [])]
        print(f"  zone {z['name']} {z['dnsName']} {z.get('visibility')} vpc={','.join(nets)}")


def down(c: rest.Client, cfg: Config) -> None:
    """Zones (their records first: a zone with more than SOA/NS can't be deleted), then the endpoint
    (Google removes its Service Directory namespace and p.googleapis.com zone), then the address."""
    b = base(cfg)
    for h in cfg.psc.hosts:
        z = zone_name(cfg, h)
        if not rest.get(c, f"{zones(cfg)}/{z}", ok=(403, 404)):
            print(f"  zone {z}: absent")
            continue
        rest.call(c, "DELETE", f"{zones(cfg)}/{z}/rrsets/{h}./A", ok=(404,))
        rest.call(c, "DELETE", f"{zones(cfg)}/{z}")
    if rest.get(c, f"{b}/global/forwardingRules/{psc_name(cfg)}"):
        rest.wait_compute(c, rest.send(c, "DELETE", f"{b}/global/forwardingRules/{psc_name(cfg)}"))
    else:
        print(f"  endpoint {psc_name(cfg)}: absent")
    if rest.get(c, f"{b}/global/addresses/{ip_name(cfg)}"):
        rest.wait_compute(c, rest.send(c, "DELETE", f"{b}/global/addresses/{ip_name(cfg)}"))
    else:
        print(f"  address {ip_name(cfg)}: absent")
