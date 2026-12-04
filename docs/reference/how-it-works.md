# How it works

Layers, what each one calls, the network paths, and the files. The step-by-step run is in the
[README](../../README.md).

## Layers

| Layer | Creates | Command |
|---|---|---|
| `project` | the project under its parent, linked to the billing account | `python lab.py up project` |
| `apis` | enables the services in `gcp.yaml` `apis:` (Service Usage, Agent Platform for Gemini, Compute, IAM, Cloud DNS, Service Directory, Logging, Resource Manager) | `python lab.py up apis` |
| `network` | custom VPC; subnet `zrh` (Private Google Access on) and subnet `agent` /28 for the hosted agent's PSC interface; firewall: SSH from IAP only, tcp:8080 from the agent subnet to the MCP tag (both logged); deletes the auto `default` VPC | `python lab.py up network` |
| `vm` | per entry of the `vms:` list: a service account with that VM's `roles` (Gemini caller) and an e2-micro Debian VM: no external IP, OS Login, Shielded VM; keeps the network tags in sync (`setTags`) | `python lab.py up vm` |
| `psc` | Private Service Connect endpoint for Google APIs on `10.255.0.2` and one private DNS zone per host in `psc.hosts` | `python lab.py up psc` |
| `mcp` | tiny MCP server on the VM, port 8080 (`whoami`, `dns_lookup`), shipped as a startup script | `python lab.py up mcp` |
| `attachment` | network attachment `a2amc-agent` on subnet `agent`, and a custom role (3 permissions) for the Agent Platform service agent that plugs the agent's PSC interface into it | `python lab.py up attachment` |
| `agent` | ADK agent `a2amc-architect` on Agent Runtime in Zurich with a PSC interface, its service account and `agent.roles`; redeployed (PATCH) when the source or settings change | `python lab.py up agent` |

`down` deletes them newest first: `agent`, `attachment`, `mcp`, `vm`, `psc`, `network`. The project and
its APIs stay (free). `python lab.py down project --yes` deletes the project itself: everything in it stops
at once, it is purged after 30 days, and until then the id stays reserved and `python lab.py up project`
restores it (`POST .../v3/projects/{id}:undelete`). The delete also unlinks billing; right after the
undelete Cloud Billing answers 403 to the re-link for about 3 minutes, so `up project` retries it. VMs
come back TERMINATED: `status` shows them missing and `up vm` starts them again.

## SSH to the VM through IAP

```powershell
python lab.py ssh                        # interactive shell
python lab.py ssh --command "hostname"   # one command
python lab.py ssh --vm jump              # pick a VM by its gcp.yaml name (needed once vms lists more than one)
```

The VM has no external IP and the only ingress rule allows TCP 22 from `35.235.240.0/20`, the IAP
range. `gcloud compute ssh --tunnel-through-iap` opens a WebSocket over HTTPS to IAP with your
Google token; IAP checks IAM (Owner is enough) and connects to the VM's port 22 from that range.
Azure equivalent: Bastion native-client tunneling, but nothing to deploy and no hourly cost.
`lab.py` hands gcloud the lab's ADC token (`--access-token-file` plus `--account`), so no second
`gcloud auth login`. OS Login ties the SSH key to your Google identity (Linux user
`<you>_gmail_com`; Owner gets sudo). The VM reaches `*.googleapis.com` through Private Google Access
but not the internet (no Cloud NAT: no `apt install`). Each allowed connection is logged under
`compute.googleapis.com/firewall` in Logs Explorer.

## Google APIs on a private IP (layer `psc`)

Without `psc`, the VM resolves `aiplatform.googleapis.com` to a public Google IP and reaches it
through Private Google Access. With it, the VPC's resolver (the metadata server, `169.254.169.254`)
answers from private zones: `aiplatform.googleapis.com` and `europe-west6-aiplatform.googleapis.com`
resolve to the endpoint `10.255.0.2`. Other API names stay public on purpose: a private
`googleapis.com` zone would shadow every name it doesn't hold. Azure equivalent: private endpoint
plus `privatelink` zone, except one endpoint serves the whole Google API bundle. Check from the VM:

```bash
getent ahostsv4 aiplatform.googleapis.com          # 10.255.0.2
curl -s -o /dev/null -w "%{http_code}\n" http://10.255.0.2/generate_204   # 204
TOKEN=$(curl -s -H "Metadata-Flavor: Google" \
  http://169.254.169.254/computeMetadata/v1/instance/service-accounts/default/token | python3 -c \
  "import sys,json;print(json.load(sys.stdin)['access_token'])")
curl -s -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}' \
  https://aiplatform.googleapis.com/v1/projects/<project>/locations/global/publishers/google/models/gemini-3.5-flash-lite:generateContent
```

The VM calls Gemini as its own service account (`roles/aiplatform.user` from its `vms` entry), with a
token from the metadata server: no key anywhere.

## MCP server on the VM (layer `mcp`)

The agent (layer `agent`) reaches the VM through its PSC interface in subnet `agent`
(10.50.1.0/28). This server is what it calls, and what proves the path: `whoami` returns the
caller's source IP as the VM sees it. `dns_lookup` resolves a name with the VPC's resolver.
Nothing else is callable (no shell).

- `agents/gcp/vm_mcp/server.py`: MCP streamable HTTP, stateless JSON (`POST /mcp`), standard
  library only (the VM has no internet, so no `pip install`). Tested with the official MCP Python SDK client.
- Installed without SSH: `POST .../instances/a2amc-jump/setMetadata` puts it in the `startup-script`
  key (Azure: Custom Script Extension), `POST .../reset` reboots, and the script reports
  `ok <sha>` as a guest attribute that the lab reads with `GET .../getGuestAttributes?variableKey=a2amc/mcp`.
- It lives in `/run` (RAM) as a transient systemd unit with a throwaway user (`DynamicUser`):
  `down mcp` removes the metadata and reboots, and nothing is left on disk.
- No auth on the server: firewall rule `a2amc-agent-mcp` (agent subnet to tag `mcp`, logged) is the boundary.

Test from the VM (`python lab.py ssh`):

```bash
curl -s -X POST -H 'Content-Type: application/json' \
  --data '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"whoami"}}' http://10.50.0.2:8080/mcp
sudo journalctl -u a2amc-mcp -o cat    # one line per call: caller ip:port, method, tool
```

## The agent (layers `attachment` and `agent`)

`agents/gcp/architect/agent.py` is an ADK agent (Gemini via `global`) with two kinds of tools, on two network paths:

- the VM's MCP server, through its **PSC interface**: Agent Runtime runs in a Google-owned tenant project and
  plugs an interface into subnet `agent` through network attachment `a2amc-agent` (Azure: VNet injection).
  Only RFC 1918 traffic takes it.
- Google-managed MCP servers `https://compute.googleapis.com/mcp` and `https://logging.googleapis.com/mcp`,
  through Google's own network, with the agent service account's token. `agent.googleMcp` is the tool
  allowlist (the compute server also has create/delete tools). The caller needs `roles/mcp.toolUser`
  on top of the service's own role (`compute.viewer`, `logging.viewer`): without it every call fails.

`up agent` sends the source inline (base64 tar.gz of `agent.py` + `requirements.txt`) in
`POST https://europe-west6-aiplatform.googleapis.com/v1beta1/projects/{id}/locations/europe-west6/reasoningEngines`;
Agent Runtime installs the requirements and starts `agent.app` (first deploy ~5 min, update ~2 min).
Settings travel as `A2AMC_*` env vars built from `gcp.yaml` (the VM's IP is read live).

```powershell
python lab.py agent "Call whoami, then get_instance_basic_info for a2amc-jump."
python lab.py agent "..." -vv   # every ADK event as received
```

`agent` posts `{class_method: async_stream_query, input: {user_id, message}}` to
`.../v1/{engine}:streamQuery?alt=sse` and prints each `CALL` (tool call), `RESP` (tool answer) and `TEXT`.
Proof of the path: `whoami` returns a `caller_ip` in 10.50.1.0/28, the same IPs that `show` lists as the
attachment's `endpoints`, and the firewall log of `a2amc-agent-mcp` (which the agent can read itself with
`list_log_entries`). Two interfaces appear even with `maxInstances: 1`.
`down agent` deletes the engine first: the attachment can't be deleted while an interface is connected,
and Google releases the interfaces about a minute after the engine is gone (`down attachment` waits).

## Call Gemini directly

```powershell
python lab.py ask "hello"            # POST .../locations/global/publishers/google/models/<model>:generateContent
python lab.py ask "hello" --dry-run  # print the URL and body only
```

Gemini is a Google-managed model: nothing to deploy (no equivalent of an Azure OpenAI deployment).
`gcp.yaml` `model:` picks the location and the model. `global` processes requests in any region,
with no data residency guarantee. The output prints the token counts from `usageMetadata`. This
call goes straight to the model API, with no gateway in front yet.

## See the JSON on the wire

Every command prints `METHOD url -> status`. Add `-v` to also print the JSON sent (`>`) and received
(`<`) for each write, `-vv` to add the reads and the operation polls. The access token travels in a
header and is never printed; billing account ids are masked.

```powershell
python lab.py up vm -v        # instance insert body, then the Compute operation it returns
python lab.py status -vv      # every GET the probes make, with the resource as Google stores it
```

## Files

```text
lab.py                  # the CLI: status, up <layer> [--dry-run] [-v|-vv], ask, agent, ssh, show, down [layer] --yes
gcp.yaml                # GCP source of truth (committed)
gcp.local.example.yaml  # private values template; the real gcp.local.yaml is git-ignored
labkit/gcp/rest.py      # Client, token from ADC, METHOD url -> status, retries, Operation polling, journal
labkit/gcp/config.py    # gcp.yaml -> dataclasses, check(), derived project id
labkit/gcp/project.py   # layer `project`
labkit/gcp/apis.py      # layer `apis`
labkit/gcp/network.py   # layer `network`: VPC, subnets, firewall rules
labkit/gcp/iam.py       # project IAM read-modify-write (grant, revoke)
labkit/gcp/vm.py        # layer `vm` (+ project roles) and `ssh` (IAP)
labkit/gcp/psc.py       # layer `psc`: PSC endpoint for Google APIs, private DNS zones
labkit/gcp/mcp.py       # layer `mcp`: startup script, reboot, guest attribute status
labkit/gcp/attachment.py  # layer `attachment`: network attachment + service agent role
labkit/gcp/agent.py     # layer `agent` (Agent Runtime) and `agent "..."` (streamQuery)
labkit/gcp/gemini.py    # `ask`: one generateContent call
agents/gcp/vm_mcp/      # the MCP server that runs on the VM (stdlib only)
agents/gcp/architect/   # the ADK agent deployed to Agent Runtime
tests/                  # offline: python -m pytest tests
docs/gcp/               # how-tos (access.md: first login)
docs/reference/         # this file, cost.md
logs/                   # per-run console logs + changes.jsonl (git-ignored)
```
