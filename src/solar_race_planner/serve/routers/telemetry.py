"""Live telemetry ingestion and latest-state endpoints."""

import hmac
import os

from fastapi import APIRouter, Depends, Header, HTTPException, status
from sqlalchemy.orm import Session

from solar_race_planner.serve.schemas.provenance import ProvenanceMetadata
from solar_race_planner.serve.schemas.telemetry import (
    TelemetryIn,
    TelemetryReadingOut,
    TelemetryResponse,
)
from solar_race_planner.storage import access
from solar_race_planner.storage.db import get_db

router = APIRouter(prefix="/telemetry", tags=["Telemetry"])


def _extract_token(authorization: str | None, x_telemetry_token: str | None) -> str | None:
    if x_telemetry_token is not None:
        stripped = x_telemetry_token.strip()
        return stripped or None
    if authorization is not None:
        parts = authorization.strip().split(None, 1)
        if len(parts) == 2 and parts[0].lower() == "bearer":
            token = parts[1].strip()
            return token or None
    return None


def require_telemetry_token(
    authorization: str | None = Header(default=None),
    x_telemetry_token: str | None = Header(default=None, alias="X-Telemetry-Token"),
) -> None:
    """Verify the caller supplied a valid telemetry token from the environment."""
    provided = _extract_token(authorization, x_telemetry_token)
    if provided is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing telemetry authentication token.",
        )

    expected = (os.environ.get("TELEMETRY_TOKEN") or os.environ.get("SRP_TELEMETRY_TOKEN") or "").strip()
    if not expected or not hmac.compare_digest(provided, expected):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid telemetry authentication token.",
        )


@router.post(
    "",
    response_model=TelemetryResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_telemetry_token)],
    summary="Ingest live vehicle telemetry",
    description="Validates and stores a live telemetry reading (requires Bearer or X-Telemetry-Token).",
)
def ingest_telemetry(
    payload: TelemetryIn,
    db: Session = Depends(get_db),
) -> TelemetryResponse:
    """Validate, persist, and return a live telemetry reading."""
    saved = access.save_telemetry_reading(db, payload.to_storage_dict())
    return TelemetryResponse(
        reading=TelemetryReadingOut.model_validate(saved),
        provenance=ProvenanceMetadata(
            dataset_id="live_telemetry",
            model_name="telemetry_http_ingest",
        ),
    )


@router.get(
    "/latest",
    response_model=TelemetryResponse,
    summary="Get latest vehicle telemetry",
    description="Returns the most recent telemetry reading stored for live re-planning and nowcasting.",
)
def get_latest_telemetry(db: Session = Depends(get_db)) -> TelemetryResponse:
    """Return the latest telemetry reading from the database."""
    reading = access.get_latest_telemetry(db)
    if reading is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No telemetry readings found.")
    return TelemetryResponse(
        reading=TelemetryReadingOut.model_validate(reading),
        provenance=ProvenanceMetadata(
            dataset_id="live_telemetry",
            model_name="telemetry_store",
        ),
    )
