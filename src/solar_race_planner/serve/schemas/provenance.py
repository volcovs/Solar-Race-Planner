"""Provenance metadata schema for traceability (SCRUM-47)."""

from datetime import UTC, datetime

from pydantic import BaseModel, ConfigDict, Field


class ProvenanceMetadata(BaseModel):
    """Metadata describing how an output was produced."""

    model_config = ConfigDict(from_attributes=True)

    generated_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        description="UTC timestamp when this response or artifact was generated",
    )
    code_version: str = Field(
        default="0.1.0",
        description="Git commit SHA or package release version",
    )
    dataset_id: str | None = Field(
        default=None,
        description="Identifier of the underlying route or satellite dataset used",
    )
    model_name: str = Field(
        default="heuristic_v1",
        description="Name and version of physics model or speed optimizer algorithm",
    )
    weather_issued_at: datetime | None = Field(
        default=None,
        description="Timestamp of the weather forecast run used for optimization",
    )
    notes: str | None = Field(
        default=None,
        description="Optional human-readable notes or execution flags",
    )
