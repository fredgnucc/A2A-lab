# A2A-Multicloud

A hands-on lab for **agent to agent on Google Cloud, over private paths**: the Google Cloud side of
[foundry-sre-agent-lab-a2a](https://github.com/fredgnucc/foundry-sre-agent-lab-a2a), where an Azure SRE
Agent calls a private Foundry agent as an MCP tool. It covers:

1. **A private Google Cloud foundation.** A project, a custom VPC in Zurich, and a VM with no external IP,
   reached through IAP only, that calls Gemini as its own service account.
2. **Private paths on the VM.** Google APIs on a private IP of the VPC (Private Service Connect + private
   DNS), and a tiny MCP server on the VM that tells each caller its source IP.
3. **A hosted agent that calls into the VPC.** An ADK agent on Agent Runtime with a PSC interface in the
   VPC: it calls the VM's MCP server on a private IP, and Google's managed MCP servers (Compute, Logging)
   over Google's network.

## Where this is going

This repo is one building block of a larger goal: **agents that take over a multicloud network setup**.
They read it, check it against what it should be, and explain or fix what is wrong. The blocks are
being built one at a time, each one usable on its own:

| Block | Repo | What it brings |
|---|---|---|
| The network | [multicloud-connectivity-lab](https://github.com/fredgnucc/multicloud-connectivity-lab) | Azure ExpressRoute and Google Cloud Partner Interconnect joined through a Megaport Cloud Router, with live route and BGP views |
| Agents on Azure | [foundry-sre-agent-lab-a2a](https://github.com/fredgnucc/foundry-sre-agent-lab-a2a) | an Azure SRE Agent calling a private Foundry agent as an MCP tool, every AI call through an APIM AI gateway |
| Agents on Google Cloud | this repo | an ADK agent on Agent Runtime calling MCP servers inside a VPC over private paths, plus a comparison of agent frameworks |

The next step is an agent team that works on the network itself. A lead agent hands each cloud to a
specialist: Azure ExpressRoute, the Megaport router, and the Google Cloud Router. Each specialist reads
routes and BGP state through read-only tools. A code check, not the LLM, verifies the end-to-end path
before a writer reports it. It starts read-only and is built offline on recorded outputs of the
connectivity lab. Changes come later, behind a human approval.

Plain Python with raw Google REST: no Terraform, no SDK classes, `gcloud` only for the login. `gcp.yaml`
is the single source of truth; resource names derive from its `namePrefix` (`a2amc` below).

| Part | What it shows | When |
|---|---|---|
| **Part 1: foundation** | project, APIs, Gemini call, VPC, firewall, VM through IAP | start here |
| **Part 2: private paths** | PSC endpoint for Google APIs on `10.255.0.2`, private DNS, MCP server on the VM | after Part 1 |
| **Part 3: the agent** | network attachment, ADK agent on Agent Runtime with a PSC interface, MCP calls from the agent | after Part 2 |

## Portals

| Portal | URL | What you see there |
|---|---|---|
| Google Cloud console | https://console.cloud.google.com | **Compute Engine → VM instances**: `a2amc-jump`; **VPC network**: `a2amc-vpc`, its subnets and firewall rules `a2amc-iap-ssh`, `a2amc-agent-mcp`; **Network services → Private Service Connect**: endpoint `a2amcapis` and network attachment `a2amc-agent` (its connected endpoints); **Cloud DNS**: the private zones |
| Agent Platform (ex Vertex AI) | https://console.cloud.google.com/vertex-ai/agents/agent-engines | the agent `a2amc-architect` (Agent Runtime, ex Agent Engine) in `europe-west6` |
| Logs Explorer | https://console.cloud.google.com/logs | `compute.googleapis.com/firewall`: every connection allowed by `a2amc-iap-ssh` and `a2amc-agent-mcp`, with its source IP |
| Billing | https://console.cloud.google.com/billing | **Reports**, filtered on the project or on label `lab: a2a-multicloud` |

## Before you start

You need:
- a Google account and an open billing account (console only, see [docs/gcp/access.md](docs/gcp/access.md));
- the Google Cloud CLI, for the login only;
- Python 3 (tested with 3.13).

Billing account and organization are not in git. Put them in `gcp.local.yaml` (git-ignored); env vars
`GCP_BILLING_ACCOUNT`, `GCP_PARENT`, `GCP_PROJECT_ID` and `GCP_PROJECT_NUMBER` override it:

```powershell
python -m venv .venv; .venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item gcp.local.example.yaml gcp.local.yaml   # then fill in billingAccount and parent
gcloud auth application-default login             # Google token for lab.py (Application Default Credentials)
python lab.py status                              # prints the target, one line per layer, the next command
```

[docs/gcp/access.md](docs/gcp/access.md) walks through each value and the login, step by step.

Every command first checks the target: the account, the parent, the billing account and the project.
Once `projectNumber` is set in `gcp.local.yaml`, a project id that resolves to another number stops the run
before any change.

How to run the steps below:
- One command per step; check the result before going to the next.
- Every step is idempotent: if it fails, fix the cause and run the same command again.
- `--dry-run` on any `up` prints the requests and bodies without changing anything. Do it first.
- `-v` adds the JSON sent and received for each write, `-vv` the reads and polls too.
- `python lab.py status` tells you at any time what is deployed and which command comes next. Every `up`,
  `down` and `status` ends with a green `next:` line, the exact command to paste.
- `up` refuses a step whose prerequisites are missing (`waits for ...` in `status`). There is no `up all`.

**Steps 5 and 6 bill by the hour** (the VM, the PSC endpoint), the agent while it answers, Gemini per token.
A day of testing is cents. The prices are in [docs/reference/cost.md](docs/reference/cost.md). Clean up the
same day: see [Clean up](#clean-up).

Times are from our runs in Zurich (`europe-west6`).

## Part 1: Google Cloud foundation (start here)

**1. Project** (free): the project under its parent, linked to the billing account. A project has no
region: each resource picks its own.

```powershell
python lab.py up project --dry-run
python lab.py up project
```

Check: the run prints the project number; put it in `gcp.local.yaml` as `projectNumber` (the wrong-project
guard). `status` shows `ok project deployed`.

**2. APIs** (free): enables the services in `gcp.yaml` `apis:` (Azure: register resource providers). A
project created through the API starts with none enabled.

```powershell
python lab.py up apis --dry-run
python lab.py up apis
```

Check: `status` shows `ok apis deployed`.

**3. Call Gemini** (tokens only): one `generateContent` call, straight to the model API. Gemini is
Google-managed: nothing to deploy.

```powershell
python lab.py ask "hello" --dry-run
python lab.py ask "hello"
```

Check: an answer and the token counts from `usageMetadata`.

**4. Network** (free): VPC `a2amc-vpc`, subnet `a2amc-zrh` `10.50.0.0/24` (Private Google Access on),
subnet `a2amc-agent` `10.50.1.0/28` for the agent's interface, firewall rules `a2amc-iap-ssh` (TCP 22 from
the IAP range) and `a2amc-agent-mcp` (TCP 8080 from the agent subnet), both logged. It deletes the
auto `default` VPC, which opens SSH and RDP to the internet.

```powershell
python lab.py up network --dry-run
python lab.py up network
```

Check: `status` shows `ok network deployed`; console: **VPC network** lists `a2amc-vpc` only.

**5. VM** (**billed hourly from here**): service account `a2amc-jump` with `roles/aiplatform.user`, and
the e2-micro Debian VM `a2amc-jump` in `europe-west6-a`: no external IP, OS Login, Shielded VM.

```powershell
python lab.py up vm --dry-run
python lab.py up vm
python lab.py ssh --command "hostname"   # SSH through IAP, no public IP
```

Check: `status` shows `ok vm deployed`; `ssh` prints `a2amc-jump`. Logs Explorer shows the connection
allowed by `a2amc-iap-ssh` from `35.235.240.0/20`.

## Part 2: private paths on the VM

**6. Google APIs on a private IP** (**billed hourly**): Private Service Connect endpoint `a2amcapis` on
`10.255.0.2` for all Google APIs, and one private DNS zone per host in `psc.hosts`
(`aiplatform.googleapis.com`, `europe-west6-aiplatform.googleapis.com`). Azure equivalent: private
endpoint plus `privatelink` zone, but one endpoint serves the whole Google API bundle.

```powershell
python lab.py up psc --dry-run
python lab.py up psc
python lab.py ssh --command "getent ahostsv4 aiplatform.googleapis.com"
```

Check: the VM resolves `aiplatform.googleapis.com` to `10.255.0.2`. Other API names stay public on purpose.

**7. MCP server on the VM** (free): a tiny MCP server (`whoami`, `dns_lookup`) on port 8080, shipped as
the VM's startup script, then a reboot. No SSH needed (Azure: Custom Script Extension).

```powershell
python lab.py up mcp --dry-run
python lab.py up mcp
```

Check: the run reads back the guest attribute `a2amc/mcp` = `ok <sha>`; `status` shows `ok mcp deployed`.

## Part 3: the agent

**8. Network attachment** (free): network attachment `a2amc-agent` on subnet `a2amc-agent`, and a custom
role (3 permissions) for the Agent Platform service agent, which plugs the agent's PSC interface into it
(Azure: VNet injection).

```powershell
python lab.py up attachment --dry-run
python lab.py up attachment
```

Check: `status` shows `ok attachment deployed`; console: Private Service Connect → Network attachments
→ `a2amc-agent`, no connected endpoint yet.

**9. Agent** (~5 min the first time, ~2 min for an update; **billed while it answers**): the ADK agent
`a2amc-architect` on Agent Runtime in Zurich, its service account `a2amc-architect` with `agent.roles`, and
a PSC interface through `a2amc-agent`. Re-running after a change to the source or settings redeploys it
(PATCH).

```powershell
python lab.py up agent --dry-run
python lab.py up agent
```

Check: `status` shows `ok agent deployed`; `show` lists the attachment's `endpoints` in `10.50.1.0/28`.

**10. Ask the agent** (Gemini tokens + Agent Runtime while it runs): the agent calls the VM's MCP server
through its PSC interface, and Google's managed MCP servers over Google's network.

```powershell
python lab.py agent "Call whoami, then get_instance_basic_info for a2amc-jump."
python lab.py agent "..." -vv   # every ADK event as received
```

Check: each `CALL` and `RESP` line; `whoami` returns a `caller_ip` in `10.50.1.0/28`, the same IPs as the
attachment's endpoints. Logs Explorer shows the same IPs allowed by `a2amc-agent-mcp` to `10.50.0.2:8080`.

## Agent frameworks side by side (local)

The same small team built three times, with ADK, LangGraph and CrewAI, to compare how each one
coordinates agents. A supervisor hands the work to two specialists. `ip_planner` has three tools:
CIDR overlap, a free range, and usable IPs per cloud. `writer` writes the answer. Every version uses the
same task, tools, model (Gemini on Vertex AI) and meter. It runs on your machine and needs only Part 1,
steps 1 to 3.

```powershell
.venv\Scripts\python agents\gcp\compare\run.py adk         # or langgraph, crewai
```

Our runs, 3 per framework, all correct:

| Framework | How it coordinates | LLM calls | Tokens in | Time |
|---|---|---|---|---|
| ADK | specialists as tools (`AgentTool`), shared state | 6–7 | ~2.8k | ~21 s |
| LangGraph | explicit graph, the supervisor routes with structured output | 6–7 | ~2.5k | ~12 s |
| CrewAI | hierarchical crew, a manager LLM delegates | 7 | ~5.2k | 18–41 s |

What broke on the way, and the fix:
- The specialist that wrote the answer lost the facts at the handoff. Pass them in shared state, not in
  the prompt.
- One bad tool argument raised an exception and stopped the whole team. Tools now return errors as data.
- The framework handles the mechanics, and here an LLM routes on purpose. Any decision you can write as an
  `if` is cheaper and more reliable in code.

## Clean up

Stop the bills first, delete the free parts last. `down` requires `--yes`; add `--dry-run` to see the deletes first.

One layer at a time, newest first:

```powershell
python lab.py down agent --yes        # the engine and its service account (stops Agent Runtime)
python lab.py down attachment --yes   # waits ~1 min for the agent's interfaces to leave, then deletes it
python lab.py down mcp --yes          # removes the startup script and reboots the VM
python lab.py down vm --yes           # the VM and its service account (stops the VM bill)
python lab.py down psc --yes          # the endpoint and the private zones (stops the PSC bill)
python lab.py down network --yes      # firewall rules, subnets, VPC
```

Everything at once, then the check:

```powershell
python lab.py down --yes              # every layer; the project and its APIs stay (free)
python lab.py status                  # every layer missing, next: up network --dry-run
```

`python lab.py down project --yes` deletes the project itself. It is purged after 30 days; until then the
id stays reserved and `python lab.py up project` restores it.

## Reference

- [docs/gcp/access.md](docs/gcp/access.md): Google account, billing, the ADC login, `gcp.local.yaml`, the
  first project
- [docs/reference/how-it-works.md](docs/reference/how-it-works.md): layers, what each one calls, IAP SSH,
  PSC, the MCP server, the agent's two network paths, the JSON on the wire, files
- [docs/reference/cost.md](docs/reference/cost.md): prices and when each bill starts and stops

## Gotchas

- Calling a Google-managed MCP server needs `roles/mcp.toolUser` on top of the service's own role
  (`compute.viewer`, `logging.viewer`). Without it every call fails with "Server returned an error
  response"; Owner has it implicitly, so it works for you and not for the agent.
- Gemini answers on `global` only in this project (`europe-west6` returns 404).
- The agent's PSC interfaces leave the attachment about a minute after the engine is deleted; the
  attachment can't be deleted before. `down attachment` waits.
- Agent Runtime plugs in two interfaces even with `maxInstances: 1`.
- A deleted project keeps its id for 30 days. After an undelete, Cloud Billing answers 403 to the re-link
  for about 3 minutes; `up project` retries.
- Owner can't mint a token for a service account (`iam.serviceAccounts.getAccessToken` isn't in Owner).
- A private `googleapis.com` zone would shadow every API name it doesn't hold: `psc.hosts` lists names
  one by one.
- The VM has no internet (no Cloud NAT): no `apt install`. The MCP server is standard library only.

## Known issues

- `getIamPolicy` can hit the Resource Manager read quota (429) during a full `down`; read requests are
  retried, so the run carries on after a pause.
- Agent Runtime prices are not in the Cloud Billing catalog API: [cost.md](docs/reference/cost.md) uses
  the pricing page.
