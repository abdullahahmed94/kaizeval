"""calibration runs keep their judgments, so an interrupted run can continue

Revision ID: 0003
Revises: 0002
"""
import sqlalchemy as sa
from alembic import op

revision = '0003'
down_revision = '0002'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('calibration_runs', sa.Column('judgments', sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column('calibration_runs', 'judgments')
