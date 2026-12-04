# Getting access to Google Cloud

What to do once, before `python lab.py` can talk to Google Cloud. Steps 1-3 happen in the browser,
4-6 on your machine, 7-8 create the project. Every step checks itself before the next one.

Azure readers: a Google account is the identity (like an Entra user), an **organization** is the
optional top of the hierarchy (close to a tenant), a **billing account** pays (close to a billing
profile), and a **project** holds the resources (close to a subscription + resource group in one).

## 1. A Google account

Any Google account works: Gmail, Google Workspace or Cloud Identity. A Microsoft (Entra) account
does not. Sign in at https://console.cloud.google.com and accept the terms.

## 2. A billing account (console only)

Start the **Free Trial** (USD 300 credit for 90 days, a card is needed, nothing is charged unless you
upgrade). This creates the billing account. There is no API to create one: this step stays manual.

Don't create a project in the console: `lab.py` does it in step 7. The console may already have
made a "My First Project"; it is not used by the lab.

## 3. Organization or not

| Your account | What you get | What the lab needs |
|---|---|---|
| Gmail, no organization | projects with no parent; you are Owner of what you create | `parent: ""` |
| Gmail or Workspace with an organization | projects go under `organizations/<n>` | `parent: organizations/<n>`, and the role `roles/resourcemanager.projectCreator` on it (the creator of the organization has it) |

An organization can carry **org policies** (like Azure Policy), for example allowed regions
(`constraints/gcp.resourceLocations`) or no service-account keys. The lab never uses keys.

## 4. Google Cloud CLI, for the login only

```powershell
winget install Google.CloudSDK        # or the installer: https://cloud.google.com/sdk/docs/install
```

Open a new terminal afterwards (PATH). `gcloud` is used for one thing here: the login. Every resource
is created by `lab.py` with raw REST.

## 5. Application Default Credentials (ADC): the login for code

```powershell
pip install -r requirements.txt
gcloud auth application-default login
```

To get Firefox instead of the default browser, set `$env:BROWSER` for that terminal first:
`$env:BROWSER = "$env:LOCALAPPDATA\Microsoft\WindowsApps\firefox.exe"` (Store install; adapt the path).
If no browser opens, copy the printed URL into one.

What happens on the wire (OAuth 2.0 authorization code with PKCE):

1. gcloud listens on `http://localhost:<port>/` and opens
   `https://accounts.google.com/o/oauth2/auth?client_id=<gcloud's public client>&scope=openid
   userinfo.email cloud-platform ...&code_challenge=...`.
2. You sign in and allow. Google redirects the browser to `http://localhost:<port>/?state=...&code=...`.
3. gcloud exchanges the code: `POST https://oauth2.googleapis.com/token` and stores the **refresh
   token** in `%APPDATA%\gcloud\application_default_credentials.json` (Linux/macOS:
   `~/.config/gcloud/`). Treat that file like a password.

Then, on every run, `google-auth` reads the file and posts the refresh token to
`https://oauth2.googleapis.com/token` for an **access token** (`ya29....`, valid 1 hour), sent as
`Authorization: Bearer ...`. One scope, `https://www.googleapis.com/auth/cloud-platform`, covers
every Google Cloud API: there is no per-API audience like `https://management.azure.com/.default`.

Two logins, don't mix them up:

| Command | Used by | Check |
|---|---|---|
| `gcloud auth application-default login` | code (`lab.py`, any client library) | `gcloud auth application-default print-access-token` |
| `gcloud auth login` | the `gcloud` commands themselves | `gcloud auth list` |

The lab needs only the first one; `gcloud auth list` can say "No credentialed accounts" and that is
fine. `--no-browser` is for a machine without a browser (it asks you to run a command elsewhere and
paste its output back); on a desktop, don't use it.

Check:

```powershell
gcloud auth application-default print-access-token   # prints ya29.... : don't paste it anywhere
```

Until the project exists, google-auth warns that there is no **quota project**. Expected; step 8.

## 6. gcp.local.yaml: the private values

```powershell
Copy-Item gcp.local.example.yaml gcp.local.yaml
```

Fill in `billingAccount` and `parent`. To find them, the same raw calls `lab.py` makes (with
`$t = gcloud auth application-default print-access-token`):

```powershell
$h = @{Authorization = "Bearer $t"}
Invoke-RestMethod -Headers $h https://cloudbilling.googleapis.com/v1/billingAccounts          # name, open
Invoke-RestMethod -Headers $h https://cloudresourcemanager.googleapis.com/v3/organizations:search  # name
```

`gcp.local.yaml` is git-ignored; billing ids are masked in the console and the logs.

## 7. Create the project

```powershell
python lab.py status                  # target line: account, parent, billing, derived project id
python lab.py up project --dry-run    # the two writes, with their bodies
python lab.py up project
```

The calls:

| Step | Request | Notes |
|---|---|---|
| exists? | `GET cloudresourcemanager.googleapis.com/v3/projects/{id}` | **403, not 404**, when the id doesn't exist: Google doesn't tell who owns which id |
| create | `POST cloudresourcemanager.googleapis.com/v3/projects` `{projectId, displayName, labels, parent}` | returns an Operation; 409 = id taken somewhere in Google Cloud: change `nameSeed` |
| wait | `GET cloudresourcemanager.googleapis.com/v3/operations/{op}` until `done` | usually a few seconds |
| billing | `PUT cloudbilling.googleapis.com/v1/projects/{id}/billingInfo` `{billingAccountName}` | needs Owner on the project and on the billing account |

The project id is `<namePrefix>-<hash of parent, prefix, seed>` (6-30 characters, globally unique,
immutable). The project has no region. References:
[projects.create](https://cloud.google.com/resource-manager/reference/rest/v3/projects/create),
[Project](https://cloud.google.com/resource-manager/reference/rest/v3/projects),
[projects.updateBillingInfo](https://cloud.google.com/billing/docs/reference/rest/v1/projects/updateBillingInfo).

## 8. After the project exists

`up project` prints the project number. Then:

```powershell
# 1. pin it in gcp.local.yaml: projectNumber: "<number>"  (the wrong-project guard)
# 2. record the lab project as the ADC quota project (for client libraries)
gcloud auth application-default set-quota-project <project id>
python lab.py status                  # ok project deployed, -- apis
```

The quota project is written into the ADC file. Client libraries (the Google SDKs, ADK) send it as
the header `x-goog-user-project`, so API quota is counted against the lab project. On a fresh
project that header has a trap: the project has **no API enabled**, not even Service Usage, so a
call carrying the header answers `403 Service Usage API has not been used in project ...`.
`lab.py` therefore never sends it. Its calls are billed to the resource in the URL, and the
management calls count against the gcloud OAuth client's own project.

## 9. Enable the APIs, then call Gemini

```powershell
python lab.py up apis --dry-run       # POST serviceusage.../services:batchEnable {serviceIds: [...]}
python lab.py up apis                 # Operation, ~5 s; aiplatform = Gemini
python lab.py ask "hello"             # generateContent on the global endpoint, tokens printed
```

Gemini needs no deployment: once `aiplatform.googleapis.com` is enabled, any project member with
`aiplatform.endpoints.predict` (Owner here) can call it, billed per token.

**Free Trial trap.** Gemini on Google Cloud needs a **Paid** billing account. The $300 Free Trial
credit does not cover Gemini for accounts that signed up on or after 2026-11-16
([Free Trial](https://docs.cloud.google.com/free/docs/free-cloud-features)). On a Free Trial account,
the first calls right after `up apis` may return 200, then every call returns
`403 PERMISSION_DENIED: Access requires an eligible paid billing account in a supported region`.
Fix: console > Billing > **Upgrade** (or the "Activate full account" banner). You keep the credit
for other services, and Gemini tokens are charged to your payment method.

## Undo

```powershell
python lab.py down --yes              # DELETE v3/projects/{id} -> DELETE_REQUESTED
```

Everything in the project stops at once; Google purges it after 30 days. Until then the id stays
reserved, and the project can be restored (console: IAM & Admin > Manage resources > Pending deletion).
To revoke the local login: `gcloud auth application-default revoke`.
