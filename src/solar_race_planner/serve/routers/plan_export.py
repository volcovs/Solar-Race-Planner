"""Race plan export endpoints (CSV and printable PDF)."""

import re

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy.orm import Session

from solar_race_planner.serve.services.plan_export import (
    PlanNotFoundError,
    build_plan_export,
    render_plan_csv,
    render_plan_pdf,
)
from solar_race_planner.storage.db import get_db

router = APIRouter(prefix="/plan", tags=["Plans"])


def _safe_filename_id(plan_id: str) -> str:
    """Sanitize a plan identifier for safe use inside Content-Disposition filenames."""
    return re.sub(r"[^A-Za-z0-9._-]", "_", plan_id)


@router.get(
    "/{plan_id}/export.csv",
    summary="Export race plan as CSV",
    description="Exports a stored race plan (or 'latest') in local race time as RFC-4180 CSV.",
    responses={
        200: {"content": {"text/csv": {}}, "description": "CSV plan export"},
        404: {"description": "Plan not found"},
    },
)
def export_plan_csv(plan_id: str, db: Session = Depends(get_db)) -> Response:
    """Return a clean day-by-day CSV export of a race plan."""
    try:
        bundle = build_plan_export(db, plan_id)
    except PlanNotFoundError as exc:
        raise HTTPException(status_code=404, detail=f"Plan '{plan_id}' not found") from exc

    csv_content = render_plan_csv(bundle)
    safe_id = _safe_filename_id(bundle.provenance.plan_id)
    return Response(
        content=csv_content,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="plan-{safe_id}.csv"'},
    )


@router.get(
    "/{plan_id}/export.pdf",
    summary="Export race plan as printable PDF",
    description="Exports a stored race plan (or 'latest') as a chase-car printable PDF (1 page per day).",
    responses={
        200: {"content": {"application/pdf": {}}, "description": "Printable PDF plan export"},
        404: {"description": "Plan not found"},
    },
)
def export_plan_pdf(plan_id: str, db: Session = Depends(get_db)) -> Response:
    """Return a chase-car-ready printable PDF with one page per race day."""
    try:
        bundle = build_plan_export(db, plan_id)
    except PlanNotFoundError as exc:
        raise HTTPException(status_code=404, detail=f"Plan '{plan_id}' not found") from exc

    pdf_bytes = render_plan_pdf(bundle)
    safe_id = _safe_filename_id(bundle.provenance.plan_id)
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="plan-{safe_id}.pdf"'},
    )
