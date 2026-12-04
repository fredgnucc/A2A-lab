# Cost

List prices in Zurich (`europe-west6`) when the lab was built (December 2026), in USD. Check the
[Google Cloud pricing pages](https://cloud.google.com/pricing) before a run; the real figure is in the
console under **Billing → Reports**, filtered on the project or on label `lab: a2a-multicloud`.

| Step | Bills | Price | Starts | Stops |
|---|---|---|---|---|
| `project`, `apis` | nothing | 0 | | |
| `network` | firewall logs only (Cloud Logging volume, a few KB per run) | ~0 | | |
| `vm` | e2-micro (0.25 vCPU billed, 1 GB) + 10 GB balanced disk, per VM | ~0.011 /h + 1.30 /month | `up vm` | `down vm` |
| `psc` | PSC endpoint for Google APIs + 2 private DNS zones | ~0.01 /h + 0.20 /month per zone | `up psc` | `down psc` |
| `mcp` | nothing (runs on the VM) | 0 | | |
| `attachment` | no hourly price listed for a network attachment | | | |
| `agent` | Agent Runtime, only while a request runs (`minInstances: 0`) | ~0.085 /vCPU-h + ~0.009 /GiB-h | each `agent "..."` | at the end of the request |
| `ask`, `agent "..."` | Gemini tokens (input + output) | cents per run | each call | |

Measured: three days of building and testing, with the VM and the PSC endpoint up a few hours per day and
about ten agent questions, came to roughly 0.15 to 0.20 USD (estimate from the list prices above). Agent
Runtime is not in the Cloud Billing catalog API, so its line is an estimate from the pricing page.

`down --yes` stops every bill; the project and its enabled APIs are free.
