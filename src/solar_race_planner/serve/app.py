"""API entry point with OpenAPI metadata and modular routers."""

import logging
import os
from dataclasses import asdict

from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from solar_race_planner import __version__
from solar_race_planner.assistant.assistant import ask, live_configured, offline
from solar_race_planner.assistant.limits import RateLimiter
from solar_race_planner.serve.plan_source import StoredPlanSource
from solar_race_planner.serve.routers import (
    jobs,
    layers,
    live,
    plan,
    plan_export,
    route,
    strategy,
    telemetry,
    weather,
)
from solar_race_planner.storage.db import get_db

# Our own log lines (e.g. each assistant tool call) at INFO, next to uvicorn's.
package_log = logging.getLogger("solar_race_planner")
if not package_log.handlers:
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    package_log.addHandler(handler)
    package_log.setLevel(logging.INFO)

# OpenAPI documentation tags metadata
tags_metadata = [
    {
        "name": "Health",
        "description": "Service health and deployment readiness checks.",
    },
    {
        "name": "Route",
        "description": "Darwin to Adelaide 3027 km race corridor geometry and segment attributes.",
    },
    {
        "name": "Weather",
        "description": "Solar irradiance, wind and temperature forecasts along the route.",
    },
    {
        "name": "Plans",
        "description": "Speed optimization profiles, battery SoC predictions and re-planning.",
    },
    {
        "name": "Web app",
        "description": "Route GeoJSON, latest plan and forecast along it: cached, in the web app's shapes.",
    },
    {
        "name": "Jobs",
        "description": "Background optimisation jobs, stored in the database and polled for their result.",
    },
    {
        "name": "Telemetry",
        "description": "Live vehicle telemetry ingestion and latest-state retrieval.",
    },
]

app = FastAPI(
    title="Solar Race Planner API",
    version=__version__,
    description=(
        "Race strategy API for solar vehicles crossing Australia (Bridgestone World Solar Challenge). "
        "Serves route geometry, weather forecasts, DP speed plans, and live telemetry integration."
    ),
    openapi_tags=tags_metadata,
    docs_url="/docs",
    redoc_url="/redoc",
)

# CORS configuration
cors_origins = [
    o.strip().rstrip("/") for o in os.environ.get("SRP_CORS_ORIGINS", "http://localhost:5173").split(",")
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=[o for o in cors_origins if o],
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type", "Authorization", "X-Telemetry-Token"],
)


@app.get("/health", tags=["Health"], summary="Health check")
def health() -> dict:
    """Return health status and API version."""
    return {"status": "ok", "version": __version__}


# Mount API v1 routers
app.include_router(route.router, prefix="/api/v1")
app.include_router(weather.router, prefix="/api/v1")
app.include_router(plan.router, prefix="/api/v1")
app.include_router(plan_export.router, prefix="/api/v1")
app.include_router(telemetry.router, prefix="/api/v1")

# The web app's endpoints are served at the root, where it calls them (frontend/src/lib/api.ts)
# and where `status_url` points: route, plan and forecast reads, map layers, jobs, re-plan and scenarios.
app.include_router(live.router)
app.include_router(layers.router)
app.include_router(strategy.router)
app.include_router(jobs.router)


class AssistantQuestion(BaseModel):
    question: str = Field(min_length=1, max_length=500)
    plan_id: str | None = Field(
        default=None, description="Answer about this plan (GET /plans); the current one if omitted"
    )


# Each live question is a Gemini call (limited on the free tier): cap them, and answer from the
# canned templates beyond the cap.
limiter = RateLimiter(
    per_minute=int(os.environ.get("SRP_ASSISTANT_PER_MINUTE", "10")),
    per_day=int(os.environ.get("SRP_ASSISTANT_PER_DAY", "300")),
)


@app.post("/assistant")
def assistant(body: AssistantQuestion, request: Request, db: Session = Depends(get_db)) -> dict:
    """Answer a question about the plan in plain language; see docs/data-contracts.md."""
    if live_configured():
        refused = limiter.check(request.client.host if request.client else "unknown")
        if refused:
            return asdict(offline(body.question, StoredPlanSource(db, body.plan_id), refused))
    return asdict(ask(body.question, StoredPlanSource(db, body.plan_id)))
