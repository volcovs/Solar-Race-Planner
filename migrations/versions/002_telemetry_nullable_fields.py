"""Make optional telemetry reading columns nullable

Revision ID: 002
Revises: 001
Create Date: 2026-12-03
"""

import sqlalchemy as sa
from alembic import op

revision = "002"
down_revision = "001"
branch_labels = None
depends_on = None

_NULLABLE_FLOAT_COLUMNS = ("km", "latitude", "longitude", "speed_kmh", "motor_power_w")


def upgrade() -> None:
    with op.batch_alter_table("telemetry_readings") as batch_op:
        for col in _NULLABLE_FLOAT_COLUMNS:
            batch_op.alter_column(col, existing_type=sa.Float(), nullable=True)


def downgrade() -> None:
    with op.batch_alter_table("telemetry_readings") as batch_op:
        for col in _NULLABLE_FLOAT_COLUMNS:
            batch_op.alter_column(col, existing_type=sa.Float(), nullable=False)
