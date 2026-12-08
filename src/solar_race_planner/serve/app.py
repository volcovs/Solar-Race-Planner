"""API entry point with OpenAPI metadata and modular routers."""

import os

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from solar_race_planner import __version__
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
