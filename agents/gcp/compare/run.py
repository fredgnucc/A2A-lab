"""Run one version of the team on the shared task, then print the meter.

    .\\.venv\\Scripts\\python agents\\gcp\\compare\\run.py adk|langgraph|crewai

Runs on your laptop: Gemini on Vertex AI with your ADC login (gcloud auth application-default login).
Expected answer: overlap yes, 10.42.0.0/20, 4092 usable IPs on GCP.
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from labkit.gcp.config import load, project_id  # noqa: E402

os.environ.setdefault("GOOGLE_GENAI_USE_VERTEXAI", "true")
# Same project as the lab: gcp.local.yaml (git-ignored) or GCP_PROJECT_ID, else the derived name.
os.environ.setdefault("GOOGLE_CLOUD_PROJECT", project_id(load(ROOT / "gcp.yaml")))

from common import TASK, meter  # noqa: E402  (after the env vars on purpose)

FRAMEWORKS = ("adk", "langgraph", "crewai")

if __name__ == "__main__":
    framework = sys.argv[1] if len(sys.argv) > 1 else ""
    if framework not in FRAMEWORKS:
        sys.exit(f"usage: run.py {{{'|'.join(FRAMEWORKS)}}}")
    # Import only the chosen framework: each one is slow to load and has its own side effects.
    if framework == "adk":
        from adk_team import run
    elif framework == "langgraph":
        from langgraph_team import run
    else:
        from crewai_team import run
    print(f"task:\n{TASK}\n\ntrace:")
    answer = asyncio.run(run(TASK))
    print(f"\nanswer:\n{answer}")
    meter.report(framework)
