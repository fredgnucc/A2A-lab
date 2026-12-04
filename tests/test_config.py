"""Offline: config loading, validation and derived names. No network, no credentials."""

from pathlib import Path

import pytest

from labkit.gcp import rest
from labkit.gcp.config import load, project_id

BILLING = "billingAccounts/0A1B2C-3D4E5F-6A7B8C"


def write(tmp: Path, local: str, seed: int = 1) -> Path:
    (tmp / "gcp.yaml").write_text(f"namePrefix: a2amc\nnameSeed: {seed}\nproject:\n  displayName: A2A lab\n")
    (tmp / "gcp.local.yaml").write_text(local)
    return tmp / "gcp.yaml"


@pytest.fixture(autouse=True)
def no_env(monkeypatch):
    for v in ("GCP_BILLING_ACCOUNT", "GCP_PARENT", "GCP_PROJECT_ID", "GCP_PROJECT_NUMBER"):
        monkeypatch.delenv(v, raising=False)


def test_project_id_is_stable_valid_and_follows_the_seed(tmp_path):
    local = f"billingAccount: {BILLING}\nparent: organizations/123\n"
    a = project_id(load(write(tmp_path, local)))
    assert a == project_id(load(write(tmp_path, local)))
    assert a.startswith("a2amc-") and len(a) <= 30
    assert a != project_id(load(write(tmp_path, local, seed=2)))


def test_pinned_project_id_wins(tmp_path):
    cfg = load(write(tmp_path, f"billingAccount: {BILLING}\nprojectId: my-own-project\n"))
    assert project_id(cfg) == "my-own-project"


@pytest.mark.parametrize("local, error", [
    ("parent: organizations/1\n", "billingAccount missing"),
    ("billingAccount: 0A1B2C-3D4E5F-6A7B8C\n", "billingAccount must look like"),
    (f"billingAccount: {BILLING}\nparent: 123\n", "parent must be"),
    (f"billingAccount: {BILLING}\nprojectId: 1bad\n", "is invalid"),
    (f"billingAccount: {BILLING}\nprojectNumber: abc\n", "projectNumber must be digits"),
])
def test_check_rejects_bad_local_values(tmp_path, local, error):
    with pytest.raises(ValueError, match=error):
        load(write(tmp_path, local))


def test_check_rejects_api_without_service_domain(tmp_path):
    path = write(tmp_path, f"billingAccount: {BILLING}\n")
    path.write_text(path.read_text() + "apis:\n  - aiplatform\n")
    with pytest.raises(ValueError, match="service names"):
        load(path)


def test_gemini_host_per_location():
    from labkit.gcp.gemini import host
    assert host("global") == "https://aiplatform.googleapis.com"
    assert host("eu") == "https://aiplatform.eu.rep.googleapis.com"
    assert host("europe-west3") == "https://europe-west3-aiplatform.googleapis.com"


def test_mask_hides_billing_account():
    assert rest.mask(f'{{"billingAccountName": "{BILLING}"}}') == \
        '{"billingAccountName": "billingAccounts/XXXXXX-XXXXXX-6A7B8C"}'


NET = """network:
  name: vpc
  subnets: [{{name: zrh, region: europe-west6, cidr: 10.50.0.0/24}}]
  firewall: [{{name: iap-ssh, sources: [35.235.240.0/20], allow: [{allow}]}}]
vms: [{{name: jump, zone: {zone}, subnet: {subnet}}}]
"""


@pytest.mark.parametrize("allow, zone, subnet, error", [
    ('"tcp:22"', "europe-west6-a", "nope", "not a network.subnets name"),
    ('"tcp:22"', "europe-west3-a", "zrh", "not in subnet zrh's region"),
    ('"ssh"', "europe-west6-a", "zrh", "allow entries look like"),
])
def test_check_rejects_bad_network(tmp_path, allow, zone, subnet, error):
    path = write(tmp_path, f"billingAccount: {BILLING}\n")
    path.write_text(path.read_text() + NET.format(allow=allow, zone=zone, subnet=subnet))
    with pytest.raises(ValueError, match=error):
        load(path)


@pytest.mark.parametrize("psc, error", [
    ("{name: apis, ip: 10.50.0.9, region: europe-west6}", "inside subnet zrh"),
    ("{name: my-apis, ip: 10.255.0.2, region: europe-west6}", "lowercase letters and digits"),
    ("{name: apis, ip: 10.255.0.2, region: europe-west6, hosts: [example.com]}", "Google API names"),
])
def test_check_rejects_bad_psc(tmp_path, psc, error):
    path = write(tmp_path, f"billingAccount: {BILLING}\n")
    path.write_text(path.read_text() + NET.format(allow='"tcp:22"', zone="europe-west6-a", subnet="zrh")
                    + f"psc: {psc}\n")
    with pytest.raises(ValueError, match=error):
        load(path)


@pytest.mark.parametrize("allow, ok", [('"tcp:22"', False), ('"tcp:8000-8090"', True), ('"all"', True)])
def test_check_mcp_needs_a_rule_opening_its_port(tmp_path, allow, ok):
    path = write(tmp_path, f"billingAccount: {BILLING}\n")
    path.write_text(path.read_text() + NET.format(allow=allow, zone="europe-west6-a", subnet="zrh") + "mcp: {vm: jump}\n")
    if ok:
        assert load(path).mcp.port == 8080
    else:
        with pytest.raises(ValueError, match="allows tcp:8080"):
            load(path)


def test_repo_gcp_yaml_is_valid(monkeypatch):
    monkeypatch.setenv("GCP_BILLING_ACCOUNT", BILLING)
    cfg = load(Path(__file__).parents[1] / "gcp.yaml")
    assert all(v.subnet in [s.name for s in cfg.network.subnets] for v in cfg.vms)


@pytest.mark.parametrize("extra, error", [
    ("vm: {name: jump, zone: europe-west6-a, subnet: zrh}\n", "`vm:` is now `vms:`"),
    ("vms: [{name: jump, zone: europe-west6-a, subnet: zrh}, {name: jump, zone: europe-west6-b, subnet: zrh}]\n",
     "must be unique"),
    ("vms: [{name: jump, zone: europe-west6-a, subnet: zrh}]\nmcp: {}\n", "mcp.vm is missing"),
    ("vms: [{name: jump, zone: europe-west6-a, subnet: zrh}]\nmcp: {vm: other}\n", "no vm named 'other'"),
])
def test_check_vms_list_and_references(tmp_path, extra, error):
    path = write(tmp_path, f"billingAccount: {BILLING}\n")
    path.write_text(path.read_text() + NET.split("vms:")[0].format(allow='"tcp:22"') + extra)
    with pytest.raises(ValueError, match=error):
        load(path)


@pytest.mark.parametrize("agent, error", [
    ("{name: architect, region: europe-west6, subnet: nope}", "not a network.subnets name"),
    ("{name: architect, region: europe-west3, subnet: zrh}", "network attachment must be in the agent's region"),
    ("{name: jump, region: europe-west6, subnet: zrh}", "differ from every vms name"),
    ("{name: architect, region: europe-west6, subnet: zrh, cpu: 3}", "agent.cpu is 1, 2, 4, 6 or 8"),
    ("{name: architect, region: europe-west6, subnet: zrh, memory: 8Gi}", "needs agent.cpu >= 2"),
    ("{name: architect, region: europe-west6, subnet: zrh, maxInstances: 0}", "maxInstances 1-100"),
    ("{name: architect, region: europe-west6, subnet: zrh, googleMcp: {compute: []}}", "non-empty"),
])
def test_check_rejects_bad_agent(tmp_path, agent, error):
    path = write(tmp_path, f"billingAccount: {BILLING}\n")
    path.write_text(path.read_text() + NET.format(allow='"tcp:22"', zone="europe-west6-a", subnet="zrh")
                    + f"agent: {agent}\n")
    with pytest.raises(ValueError, match=error):
        load(path)
