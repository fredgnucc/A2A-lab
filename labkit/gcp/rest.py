"""Google Cloud REST, Go style: one struct (Client) and plain functions that take it.

google-auth is used for one thing only: turning the ADC refresh token into an access token.
Every call is printed as METHOD url -> status, so the output reads like the wire.
Long-running operations (google.longrunning.Operation) are waited on in one place: wait_op().
"""

from __future__ import annotations

import json
import re
import threading
import time
from dataclasses import dataclass, field

import requests

SCOPE = "https://www.googleapis.com/auth/cloud-platform"
RETRY_STATUS = {429, 500, 502, 503, 504}
RETRIES = 6
_BILLING = re.compile(r"billingAccounts/[0-9A-Fa-f]{6}-[0-9A-Fa-f]{6}-([0-9A-Fa-f]{6})")


class GcpError(Exception):
    pass


@dataclass
class Client:
    dry_run: bool = False
    credential: object = None
    lock: threading.Lock = field(default_factory=threading.Lock)
    journal: str | None = None    # JSONL file: one line per change (POST/PUT/PATCH/DELETE)
    run: str = ""                 # run id written on every journal line
    verbose: int = 0              # 1: request + response JSON of writes, 2: also reads and operation polls


def mask(s: str) -> str:
    """Billing account ids stay out of the console and the logs: keep the last block only."""
    return _BILLING.sub(r"billingAccounts/XXXXXX-XXXXXX-\1", s)


def token(c: Client) -> str:
    """Access token from Application Default Credentials (gcloud auth application-default login).
    google-auth refreshes it shortly before the 1-hour expiry."""
    import google.auth
    import google.auth.exceptions
    import google.auth.transport.requests

    with c.lock:
        try:
            if c.credential is None:
                c.credential, _ = google.auth.default(scopes=[SCOPE])
            if not c.credential.valid:
                c.credential.refresh(google.auth.transport.requests.Request())
        except google.auth.exceptions.GoogleAuthError as e:
            raise GcpError(f"no Google token ({type(e).__name__}): run gcloud auth application-default login "
                           "(see docs/gcp/access.md)") from e
        return c.credential.token


def whoami(c: Client) -> dict:
    """email / scope / expires_in of the current token. The token goes in the POST body, never in a URL."""
    r = requests.post("https://oauth2.googleapis.com/tokeninfo", data={"access_token": token(c)}, timeout=30)
    print(f"  POST oauth2.googleapis.com/tokeninfo -> {r.status_code}")
    if r.status_code >= 400:
        raise GcpError(f"tokeninfo -> {r.status_code}: {r.text[:300]}")
    return r.json()


def record(c: Client, method: str, url: str, status: int) -> None:
    if not c.journal or c.dry_run or method == "GET":
        return
    result = ("absent" if method == "DELETE" and status == 404 else "failed" if status >= 400
              else "deleted" if method == "DELETE" else "updated" if method in ("PUT", "PATCH") else "done")
    line = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "run": c.run, "plane": "gcp", "method": method,
            "target": mask(_short(url)), "status": status, "result": result}
    with c.lock, open(c.journal, "a", encoding="utf-8") as f:
        f.write(json.dumps(line) + "\n")


def _short(url: str) -> str:
    return url.removeprefix("https://")


def _error(r: requests.Response) -> str:
    try:
        e = r.json()["error"]
        return f"{e.get('status', '')} {e.get('message', '')}".strip()
    except (ValueError, KeyError, TypeError):
        return r.text[:1500]


def call(c: Client, method: str, url: str, body: dict | None = None, ok: tuple[int, ...] = (),
         quiet: bool = False, change: bool = True, read: bool = False) -> requests.Response | None:
    """One HTTP request. Returns None in dry-run for writes; raises GcpError on >= 400 unless in ok.
    change=False keeps data-plane POSTs (a model call) out of the change journal.
    read=True: a POST that only reads (getIamPolicy): runs in dry-run, never journaled."""
    if c.dry_run and method != "GET" and not read:
        print(f"  [dry-run] {method} {mask(_short(url))}")
        if body is not None:
            _dump(body)
        return None
    r = _send(c, method, url, body, retry_post=read)
    if change and not read:
        record(c, method, url, r.status_code)
    shown = c.verbose >= (2 if method == "GET" or read else 1)
    if not quiet or shown:
        print(f"  {method} {mask(_short(url))} -> {r.status_code}")
    if shown:
        if body is not None:
            _dump(body, ">")
        if r.content:
            try:
                _dump(r.json(), "<")
            except ValueError:
                _dump(r.text[:1500], "<")
    if r.status_code in ok:
        return r
    if r.status_code >= 400:
        raise GcpError(f"{method} {mask(_short(url))} -> {r.status_code} {mask(_error(r))}")
    return r


def _dump(obj, arrow: str = "") -> None:
    """Indented JSON under the call line; > is the request body, < the response."""
    text = obj if isinstance(obj, str) else json.dumps(obj, indent=2)
    print(f"    {arrow} " if arrow else "    ", end="")
    print(mask(text).replace("\n", "\n      " if arrow else "\n    "))


def _send(c: Client, method: str, url: str, body: dict | None, retry_post: bool = False) -> requests.Response:
    """GET, PUT, PATCH and DELETE are retried on 429/5xx and dropped connections; POST is not
    (a create may have gone through), unless it only reads (getIamPolicy)."""
    for attempt in range(RETRIES):
        last = attempt == RETRIES - 1 or (method == "POST" and not retry_post)
        try:
            r = requests.request(method, url, json=body, timeout=120,
                                 headers={"Authorization": f"Bearer {token(c)}"})
        except (requests.ConnectionError, requests.Timeout):
            if last:
                raise
            time.sleep(2 ** attempt)
            continue
        if r.status_code not in RETRY_STATUS or last:
            return r
        print(f"  {method} {r.status_code}, retrying")
        time.sleep(int(r.headers.get("Retry-After", min(2 ** (attempt + 2), 60))))
    raise AssertionError("unreachable")


def get(c: Client, url: str, ok: tuple[int, ...] = (404,)) -> dict | None:
    """The JSON body, or None when the status is in ok (404 by default)."""
    r = call(c, "GET", url, ok=ok, quiet=True)
    return None if r.status_code in ok else (r.json() if r.content else {})


def send(c: Client, method: str, url: str, body: dict | None = None) -> dict:
    r = call(c, method, url, body)
    return {} if r is None or not r.content else r.json()


def wait_op(c: Client, base: str, op: dict, timeout: int = 600) -> dict:
    """Poll GET {base}/{op.name} until done; return op.response, raise on op.error."""
    start = time.time()
    while not op.get("done"):
        if time.time() - start > timeout:
            raise GcpError(f"{op['name']} not done after {timeout}s")
        time.sleep(3)
        op = get(c, f"{base}/{op['name']}", ok=())
    print(f"  {op['name']} done in {time.time() - start:.0f}s")
    if "error" in op:
        e = op["error"]
        raise GcpError(f"{op['name']} failed: {e.get('code')} {mask(e.get('message', ''))}")
    return op.get("response", {})


def wait_compute(c: Client, op: dict | None, timeout: int = 600) -> None:
    """Compute Engine has its own Operation (status PENDING|RUNNING|DONE, selfLink, error.errors[]),
    not google.longrunning. Poll its selfLink until DONE."""
    if not op:   # dry-run
        return
    start = time.time()
    while op.get("status") != "DONE":
        if time.time() - start > timeout:
            raise GcpError(f"{op['name']} not done after {timeout}s")
        time.sleep(2)
        op = get(c, op["selfLink"], ok=())
    print(f"  {op['operationType']} {op['targetLink'].rsplit('/', 1)[-1]} done in {time.time() - start:.0f}s")
    if "error" in op:
        errs = "; ".join(f"{e.get('code')} {e.get('message')}" for e in op["error"].get("errors", []))
        raise GcpError(f"{op['operationType']} {op['targetLink'].rsplit('/', 1)[-1]} failed: {errs}")
