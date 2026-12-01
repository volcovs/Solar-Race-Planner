"""Database connection and session management.

Reads SRP_DATABASE_URL from the environment (never hardcoded secrets).
Works both hosted (Northflank Postgres) and locally (Docker PostGIS container).
"""

import logging
import os
from collections.abc import Generator

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, declarative_base, sessionmaker

logger = logging.getLogger(__name__)

_LOCAL_DEV_DB_URL = "postgresql+psycopg://srp:srp@localhost:5432/srp"


def _is_production_env() -> bool:
    env = os.environ.get("SRP_ENV", "").strip().lower()
    if env in {"production", "prod"}:
        return True
    if env in {"development", "dev", "local", "test"}:
        return False
    # Managed container platforms (e.g. Northflank) inject PORT without SRP_ENV.
    return bool(os.environ.get("PORT"))


def get_database_url() -> str:
    """Return the database URL from SRP_DATABASE_URL, failing fast in production if unset."""
    url = os.environ.get("SRP_DATABASE_URL", "").strip()
    if not url:
        if _is_production_env():
            raise RuntimeError("SRP_DATABASE_URL environment variable must be set in production.")
        logger.warning("SRP_DATABASE_URL is not set; using local development database URL.")
        return _LOCAL_DEV_DB_URL
    if url.startswith("postgresql://"):
        url = url.replace("postgresql://", "postgresql+psycopg://", 1)
    return url


def create_db_engine(db_url: str | None = None):
    url = db_url or get_database_url()
    return create_engine(url, pool_pre_ping=True)


engine = create_db_engine()
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


def get_db() -> Generator[Session, None, None]:
    """FastAPI dependency for getting database session."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def ensure_postgis_extension(target_engine=None) -> str:
    """Ensure PostGIS is installed on the database and return its version string."""
    eng = target_engine or engine
    try:
        with eng.connect() as conn:
            conn.execute(text("CREATE EXTENSION IF NOT EXISTS postgis;"))
            conn.commit()
            version = conn.execute(text("SELECT PostGIS_Version();")).scalar()
            if not version:
                raise RuntimeError("PostGIS extension enabled, but PostGIS_Version() returned empty.")
            return str(version)
    except Exception:
        logger.exception("Failed to verify or enable PostGIS extension.")
        raise
