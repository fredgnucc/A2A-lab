"""Layer `apis`: enable the services listed in gcp.yaml on the project.

Azure equivalent: registering resource providers, but per project and per API. Until a service
is enabled, every call to it for this project answers 403 SERVICE_DISABLED.
  state    GET  serviceusage.googleapis.com/v1/projects/{id}/services/{name}   -> state ENABLED|DISABLED
  enable   POST serviceusage.googleapis.com/v1/projects/{id}/services:batchEnable -> Operation, polled
Disabling is never done here: `down` deletes the whole project.
"""

from __future__ import annotations

from labkit.gcp import rest
from labkit.gcp.config import Config, project_id

SU = "https://serviceusage.googleapis.com/v1"


def states(c: rest.Client, cfg: Config) -> dict[str, str]:
    # rest.py sends no x-goog-user-project header on purpose: with it, this GET itself needs Service
    # Usage enabled on the project and answers 403 on a fresh one.
    pid = project_id(cfg)
    return {a: (rest.get(c, f"{SU}/projects/{pid}/services/{a}", ok=(403,)) or {}).get("state", "UNKNOWN")
            for a in cfg.apis}


def probe(c: rest.Client, cfg: Config) -> str | None:
    off = [a.removesuffix(".googleapis.com") for a, s in states(c, cfg).items() if s != "ENABLED"]
    return f"disabled: {', '.join(off)}" if off else None


def up(c: rest.Client, cfg: Config) -> None:
    pid = project_id(cfg)
    st = states(c, cfg)
    for a, s in st.items():
        print(f"  {s:<9} {a}")
    off = [a for a, s in st.items() if s != "ENABLED"]
    if not off:
        print("  all enabled")
        return
    op = rest.send(c, "POST", f"{SU}/projects/{pid}/services:batchEnable", {"serviceIds": off})
    if op:
        rest.wait_op(c, SU, op)
        # Enabled is not instantly usable everywhere: the first calls can still 403 for a minute or two.
        for a, s in states(c, cfg).items():
            print(f"  {s:<9} {a}")


def show(c: rest.Client, cfg: Config) -> None:
    for a, s in states(c, cfg).items():
        print(f"  api {a}: {s}")
