"""API entry point. Run: uvicorn solar_race_planner.serve.app:app --reload"""

import logging
import os
from dataclasses import asdict
from functools import lru_cache

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from solar_race_planner import __version__
from solar_race_planner.assistant.assistant import ask, live_configured, offline
from solar_race_planner.assistant.limits import RateLimiter
from solar_race_planner.assistant.tools import SamplePlanSource
from solar_race_planner.model.car import CarConfig

# Our own log lines (e.g. each assistant tool call) at INFO, next to uvicorn's.
package_log = logging.getLogger("solar_race_planner")
if not package_log.handlers:
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    package_log.addHandler(handler)
    package_log.setLevel(logging.INFO)

app = FastAPI(title="Solar Race Planner API", version=__version__)
# Comma-separated; spaces and trailing slashes are ignored (browsers send the origin without them).
cors_origins = [
    o.strip().rstrip("/") for o in os.environ.get("SRP_CORS_ORIGINS", "http://localhost:5173").split(",")
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=[o for o in cors_origins if o],
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type"],
)


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "version": __version__}


class AssistantQuestion(BaseModel):
    question: str = Field(min_length=1, max_length=500)


@lru_cache(maxsize=1)
def plan_source() -> SamplePlanSource:
    """The sample plan until /plan and /scenarios exist (BE-04, BE-05)."""
    return SamplePlanSource(CarConfig.from_yaml())


# Each live question is a Gemini call (limited on the free tier): cap them, and answer from the
# canned templates beyond the cap.
limiter = RateLimiter(
    per_minute=int(os.environ.get("SRP_ASSISTANT_PER_MINUTE", "10")),
    per_day=int(os.environ.get("SRP_ASSISTANT_PER_DAY", "300")),
)


@app.post("/assistant")
def assistant(body: AssistantQuestion, request: Request) -> dict:
    """Answer a question about the plan in plain language; see docs/data-contracts.md."""
    if live_configured():
        refused = limiter.check(request.client.host if request.client else "unknown")
        if refused:
            return asdict(offline(body.question, plan_source(), refused))
    return asdict(ask(body.question, plan_source()))
