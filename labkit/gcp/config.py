"""gcp.yaml -> plain structs; every resource name derived from it."""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

PROJECT_ID = re.compile(r"^[a-z][a-z0-9-]{4,28}[a-z0-9]$")   # 6-30 chars, starts with a letter, no trailing hyphen
PARENT = re.compile(r"^(organizations|folders)/\d+$")
BILLING = re.compile(r"^billingAccounts/[0-9A-F]{6}-[0-9A-F]{6}-[0-9A-F]{6}$")
API = re.compile(r"^[a-z0-9-]+\.googleapis\.com$")
RESOURCE = re.compile(r"^[a-z]([-a-z0-9]{0,61}[a-z0-9])?$")   # Compute Engine resource names (RFC 1035)


@dataclass
class Project:
    displayName: str
    labels: dict = field(default_factory=dict)


@dataclass
class Model:
    location: str = "global"
    name: str = "gemini-3.5-flash-lite"


@dataclass
class Subnet:
    name: str
    region: str
    cidr: str
    privateGoogleAccess: bool = True


@dataclass
class Rule:
    name: str
    sources: list[str]
    allow: list[str]                    # "tcp:22", "tcp:80-81", "icmp"
    targetTags: list[str] = field(default_factory=list)
    log: bool = False


@dataclass
class Network:
    name: str
    subnets: list[Subnet] = field(default_factory=list)
    firewall: list[Rule] = field(default_factory=list)
    removeDefault: bool = False


@dataclass
class Vm:
    name: str
    zone: str
    subnet: str                         # a network.subnets name
    machineType: str = "e2-micro"
    image: str = "projects/debian-cloud/global/images/family/debian-13"
    diskGb: int = 10
    tags: list[str] = field(default_factory=list)
    roles: list[str] = field(default_factory=list)   # project roles for the VM's service account


@dataclass
class Psc:
    name: str                           # endpoint name: <namePrefix><name>, letters and digits only
    ip: str                             # outside every subnet of the VPC
    region: str                         # Service Directory region (where the p.googleapis.com names live)
    hosts: list[str] = field(default_factory=list)   # one private DNS zone each, A record -> ip
    target: str = "all-apis"            # or vpc-sc


@dataclass
class Mcp:
    vm: str                             # a vms name: the server runs there
    port: int = 8080                    # a network.firewall rule must allow tcp:<port> to one of its tags


@dataclass
class Agent:
    name: str                           # <prefix>-<name>: the agent's display name and its service account
    region: str                         # Agent Runtime region (where the agent runs)
    subnet: str                         # a network.subnets name: the network attachment <prefix>-<subnet> uses it
    model: Model = field(default_factory=Model)
    cpu: str = "1"                      # 1, 2, 4, 6 or 8
    memory: str = "2Gi"                 # >4Gi needs 2 cpu, >8Gi 4, >16Gi 6, >24Gi 8; max 32Gi
    minInstances: int = 0               # 0: scale to zero when idle
    maxInstances: int = 1               # 1-100 with a PSC interface
    roles: list[str] = field(default_factory=list)            # project roles for the agent's service account
    googleMcp: dict[str, list[str]] = field(default_factory=dict)   # service -> allowed tools


@dataclass
class Config:
    namePrefix: str
    nameSeed: str
    project: Project
    billingAccount: str       # from gcp.local.yaml: billingAccounts/XXXXXX-XXXXXX-XXXXXX
    parent: str = ""          # from gcp.local.yaml: organizations/N or folders/N; empty = no parent
    projectId: str = ""       # from gcp.local.yaml: pin an id instead of the derived one
    projectNumber: str = ""   # from gcp.local.yaml once known: the wrong-project guard
    apis: list[str] = field(default_factory=list)
    model: Model = field(default_factory=Model)
    network: Network | None = None
    vms: list[Vm] = field(default_factory=list)
    psc: Psc | None = None
    mcp: Mcp | None = None
    agent: Agent | None = None
    root: Path = Path(".")


def _local(path: Path) -> dict:
    """Private values: GCP_* env vars, else gcp.local.yaml next to gcp.yaml (git-ignored)."""
    local = path.with_name("gcp.local.yaml")
    raw = (yaml.safe_load(local.read_text(encoding="utf-8")) or {}) if local.exists() else {}
    env = {"billingAccount": "GCP_BILLING_ACCOUNT", "parent": "GCP_PARENT",
           "projectId": "GCP_PROJECT_ID", "projectNumber": "GCP_PROJECT_NUMBER"}
    out = {k: str(os.environ.get(v) or raw.get(k) or "") for k, v in env.items()}
    if not out["billingAccount"]:
        raise ValueError(f"billingAccount missing: copy gcp.local.example.yaml to {local.name} and fill it in, "
                         "or set GCP_BILLING_ACCOUNT (see docs/gcp/access.md)")
    return out


def _network(raw: dict | None) -> Network | None:
    if not raw:
        return None
    return Network(name=raw["name"], removeDefault=bool(raw.get("removeDefault", False)),
                   subnets=[Subnet(**s) for s in raw.get("subnets") or []],
                   firewall=[Rule(**r) for r in raw.get("firewall") or []])


def _agent(raw: dict | None) -> Agent | None:
    if not raw:
        return None
    return Agent(**{**raw, "cpu": str(raw.get("cpu", "1")), "model": Model(**(raw.get("model") or {}))})


def load(path: str | Path) -> Config:
    path = Path(path).resolve()
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if "vm" in raw:
        raise ValueError("gcp.yaml: `vm:` is now `vms:`, a list (put `- ` before name: and indent the rest)")
    if "mcp" in raw and not (raw["mcp"] or {}).get("vm"):
        raise ValueError("gcp.yaml: mcp.vm is missing: the name of the vms entry the server runs on")
    cfg = Config(namePrefix=raw["namePrefix"], nameSeed=str(raw["nameSeed"]),
                 project=Project(**raw["project"]), apis=list(raw.get("apis") or []),
                 model=Model(**(raw.get("model") or {})), network=_network(raw.get("network")),
                 vms=[Vm(**v) for v in raw.get("vms") or []],
                 psc=Psc(**raw["psc"]) if raw.get("psc") else None,
                 mcp=Mcp(**(raw["mcp"] or {})) if "mcp" in raw else None, agent=_agent(raw.get("agent")),
                 root=path.parent, **_local(path))
    check(cfg)
    return cfg


def find_vm(cfg: Config, short: str) -> Vm:
    vm = next((v for v in cfg.vms if v.name == short), None)
    if not vm:
        raise ValueError(f"gcp.yaml: no vm named {short!r} in vms ({', '.join(v.name for v in cfg.vms) or 'none'})")
    return vm


def name(cfg: Config, short: str) -> str:
    """Resource name in the project: <namePrefix>-<short> (a2amc-vpc, a2amc-zrh, a2amc-jump)."""
    return f"{cfg.namePrefix.lower()}-{short}"


def psc_name(cfg: Config) -> str:
    """PSC endpoints for Google APIs: 1-20 lowercase letters and digits, no hyphen (a2amcapis)."""
    return f"{cfg.namePrefix.lower()}{cfg.psc.name}"


def allowed(spec: str) -> dict:
    """"tcp:22" -> {"IPProtocol": "tcp", "ports": ["22"]}; "icmp" -> {"IPProtocol": "icmp"}."""
    proto, _, ports = spec.partition(":")
    return {"IPProtocol": proto, **({"ports": ports.split(",")} if ports else {})}


def _check_network(cfg: Config) -> None:
    net = cfg.network
    names = [net.name, *(s.name for s in net.subnets), *(r.name for r in net.firewall)] if net else []
    names = [name(cfg, n) for n in names + [v.name for v in cfg.vms]]
    bad = [n for n in names if not RESOURCE.match(n)]
    if bad:
        raise ValueError(f"gcp.yaml: names must be lowercase letters, digits and hyphens, max 63, got {bad}")
    if net:
        for s in net.subnets:
            try:
                ipaddress.ip_network(s.cidr)
            except ValueError as e:
                raise ValueError(f"gcp.yaml: subnet {s.name}: {e}") from None
        for r in net.firewall:
            protos = [allowed(a)["IPProtocol"] for a in r.allow]
            if not r.allow or any(p not in ("tcp", "udp", "icmp", "all") for p in protos):
                raise ValueError(f"gcp.yaml: firewall {r.name}: allow entries look like tcp:22, udp:53 or icmp")
            for src in r.sources:
                try:
                    ipaddress.ip_network(src)
                except ValueError as e:
                    raise ValueError(f"gcp.yaml: firewall {r.name}: {e}") from None
    if dup := {v.name for v in cfg.vms if [w.name for w in cfg.vms].count(v.name) > 1}:
        raise ValueError(f"gcp.yaml: vms names must be unique, {sorted(dup)} repeated")
    for vm in cfg.vms:
        subnet = next((s for s in net.subnets if s.name == vm.subnet), None) if net else None
        if not subnet:
            raise ValueError(f"gcp.yaml: vm {vm.name}: subnet {vm.subnet!r} is not a network.subnets name")
        if vm.zone.rsplit("-", 1)[0] != subnet.region:
            raise ValueError(f"gcp.yaml: vm {vm.name}: zone {vm.zone} is not in subnet {subnet.name}'s "
                             f"region {subnet.region}")
        if len(name(cfg, vm.name)) > 30:
            raise ValueError(f"gcp.yaml: vm {vm.name}: name too long (service account id <prefix>-<name> is max 30)")
        if bad := [r for r in vm.roles if not r.startswith("roles/")]:
            raise ValueError(f"gcp.yaml: vm {vm.name}: roles look like roles/aiplatform.user, got {bad}")


def _check_psc(cfg: Config) -> None:
    psc = cfg.psc
    if not cfg.network:
        raise ValueError("gcp.yaml: psc needs a network section")
    if not re.match(r"^[a-z][a-z0-9]{0,19}$", psc_name(cfg)):
        raise ValueError(f"gcp.yaml: psc endpoint {psc_name(cfg)!r} must be 1-20 lowercase letters and digits")
    if psc.target not in ("all-apis", "vpc-sc"):
        raise ValueError("gcp.yaml: psc.target is all-apis or vpc-sc")
    try:
        ip = ipaddress.ip_address(psc.ip)
    except ValueError as e:
        raise ValueError(f"gcp.yaml: psc.ip: {e}") from None
    if inside := [s.name for s in cfg.network.subnets if ip in ipaddress.ip_network(s.cidr)]:
        raise ValueError(f"gcp.yaml: psc.ip {ip} is inside subnet {inside[0]}: pick an address outside every subnet")
    if bad := [h for h in psc.hosts if not h.endswith(".googleapis.com")]:
        raise ValueError(f"gcp.yaml: psc.hosts are Google API names like aiplatform.googleapis.com, got {bad}")


def _check_mcp(cfg: Config) -> None:
    """The server listens on the VM: some firewall rule must let tcp:<port> in to a tag the VM carries."""
    vm, port = find_vm(cfg, cfg.mcp.vm), cfg.mcp.port

    def opens(r: Rule) -> bool:
        if r.targetTags and not set(r.targetTags) & set(vm.tags):
            return False
        for a in map(allowed, r.allow):
            if a["IPProtocol"] == "all" or (a["IPProtocol"] == "tcp" and "ports" not in a):
                return True
            for p in a.get("ports", []) if a["IPProtocol"] == "tcp" else []:
                lo, _, hi = p.partition("-")
                if int(lo) <= port <= int(hi or lo):
                    return True
        return False
    if not any(opens(r) for r in cfg.network.firewall):
        raise ValueError(f"gcp.yaml: no network.firewall rule allows tcp:{port} to a tag of vm {vm.name} "
                         f"{vm.tags}: add the rule's targetTags to that vm's tags")


def _check_agent(cfg: Config) -> None:
    a = cfg.agent
    subnet = next((s for s in cfg.network.subnets if s.name == a.subnet), None) if cfg.network else None
    if not subnet:
        raise ValueError(f"gcp.yaml: agent.subnet {a.subnet!r} is not a network.subnets name")
    if subnet.region != a.region:
        raise ValueError(f"gcp.yaml: agent.region {a.region} differs from subnet {subnet.name}'s region "
                         f"{subnet.region}: the network attachment must be in the agent's region")
    if not ipaddress.ip_network(subnet.cidr).is_private:
        raise ValueError(f"gcp.yaml: subnet {subnet.name} {subnet.cidr}: a PSC interface needs an RFC 1918 range")
    if a.name in [v.name for v in cfg.vms] or not 6 <= len(name(cfg, a.name)) <= 30:
        raise ValueError(f"gcp.yaml: agent.name {a.name!r}: its service account {name(cfg, a.name)} must be "
                         "6-30 characters and differ from every vms name")
    if a.cpu not in ("1", "2", "4", "6", "8"):
        raise ValueError(f"gcp.yaml: agent.cpu is 1, 2, 4, 6 or 8, got {a.cpu}")
    m = re.match(r"^(\d+)Gi$", a.memory)
    if not m or not 1 <= int(m[1]) <= 32:
        raise ValueError(f"gcp.yaml: agent.memory looks like 2Gi (1 to 32), got {a.memory}")
    need = next(c for gb, c in ((24, 8), (16, 6), (8, 4), (4, 2), (0, 1)) if int(m[1]) > gb)
    if int(a.cpu) < need:
        raise ValueError(f"gcp.yaml: agent.memory {a.memory} needs agent.cpu >= {need}")
    if not 0 <= a.minInstances <= 10 or not max(1, a.minInstances) <= a.maxInstances <= 100:
        raise ValueError("gcp.yaml: agent.minInstances is 0-10, maxInstances 1-100 and >= minInstances")
    if bad := [r for r in a.roles if not r.startswith("roles/")]:
        raise ValueError(f"gcp.yaml: agent.roles look like roles/aiplatform.user, got {bad}")
    if bad := [s for s, tools in a.googleMcp.items() if not re.match(r"^[a-z]+$", s) or not tools]:
        raise ValueError(f"gcp.yaml: agent.googleMcp maps a service name (compute, logging) to a non-empty "
                         f"list of tools, got {bad}")


def check(cfg: Config) -> None:
    """Fail on malformed values before any API call is made."""
    if not BILLING.match(cfg.billingAccount):
        raise ValueError("gcp.local.yaml: billingAccount must look like billingAccounts/XXXXXX-XXXXXX-XXXXXX")
    if cfg.parent and not PARENT.match(cfg.parent):
        raise ValueError(f"gcp.local.yaml: parent must be organizations/<number> or folders/<number>, "
                         f"got {cfg.parent!r}")
    if cfg.projectNumber and not cfg.projectNumber.isdigit():
        raise ValueError("gcp.local.yaml: projectNumber must be digits")
    if not 4 <= len(cfg.project.displayName) <= 30:
        raise ValueError("gcp.yaml: project.displayName must be 4 to 30 characters")
    bad = [a for a in cfg.apis if not API.match(a)]
    if bad:
        raise ValueError(f"gcp.yaml: apis must be service names like aiplatform.googleapis.com, got {bad}")
    if len(cfg.apis) > 20:
        raise ValueError("gcp.yaml: at most 20 apis (services:batchEnable limit)")
    _check_network(cfg)
    if cfg.psc:
        _check_psc(cfg)
    if cfg.mcp:
        _check_mcp(cfg)
    if cfg.agent:
        _check_agent(cfg)
    pid = project_id(cfg)
    if not PROJECT_ID.match(pid):
        raise ValueError(f"project id {pid!r} is invalid: 6-30 lowercase letters, digits or hyphens, "
                         "starting with a letter (shorten namePrefix or fix projectId)")


def suffix(cfg: Config) -> str:
    """Hash of parent/prefix/seed (like uniqueString() in Bicep): re-runs derive the same id
    without storing state. Change nameSeed for a fresh id; a deleted id stays reserved ~30 days."""
    seed = f"{cfg.parent}|{cfg.namePrefix}|{cfg.nameSeed}"
    return base64.b32encode(hashlib.sha256(seed.encode()).digest()).decode().lower()[:8]


def project_id(cfg: Config) -> str:
    return cfg.projectId or f"{cfg.namePrefix.lower()}-{suffix(cfg)}"
