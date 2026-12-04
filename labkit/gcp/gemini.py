"""`python lab.py ask "..."`: one Gemini call, straight to the model API (no gateway yet).

Gemini is a Google-managed (publisher) model: there is no deployment to create, unlike an Azure
Foundry/OpenAI deployment. The project only needs aiplatform.googleapis.com enabled.
  POST https://aiplatform.googleapis.com/v1/projects/{id}/locations/global/publishers/google/models/{m}:generateContent
  regional: https://{loc}-aiplatform.googleapis.com/..., multi-region eu/us: https://aiplatform.{loc}.rep.googleapis.com/...
"""

from __future__ import annotations

import json

from labkit.gcp import rest
from labkit.gcp.config import Config, project_id


def host(location: str) -> str:
    if location == "global":
        return "https://aiplatform.googleapis.com"
    if location in ("eu", "us"):
        return f"https://aiplatform.{location}.rep.googleapis.com"
    return f"https://{location}-aiplatform.googleapis.com"


def ask(c: rest.Client, cfg: Config, prompt: str) -> None:
    m = cfg.model
    url = (f"{host(m.location)}/v1/projects/{project_id(cfg)}/locations/{m.location}"
           f"/publishers/google/models/{m.name}:generateContent")
    body = {"contents": [{"role": "user", "parts": [{"text": prompt}]}]}
    print("  request body: " + json.dumps(body))
    r = rest.call(c, "POST", url, body, change=False)
    if r is None:
        return
    out = r.json()
    cand = (out.get("candidates") or [{}])[0]
    text = "".join(p.get("text", "") for p in cand.get("content", {}).get("parts", []) if not p.get("thought"))
    u = out.get("usageMetadata", {})
    print(f"  model {out.get('modelVersion', m.name)} | finish {cand.get('finishReason', '?')} | "
          f"responseId {out.get('responseId', '?')}")
    print(f"  tokens: prompt {u.get('promptTokenCount', 0)}, output {u.get('candidatesTokenCount', 0)}, "
          f"thinking {u.get('thoughtsTokenCount', 0)}, total {u.get('totalTokenCount', 0)}")
    print("\n" + (text.strip() or json.dumps(out, indent=2)[:2000]))
