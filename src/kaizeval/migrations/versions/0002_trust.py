"""trust: golden sets, golden items, calibration runs

Revision ID: 0002
Revises: 0001
"""
import sqlalchemy as sa
from alembic import op

revision = '0002'
down_revision = '0001'
branch_labels = None
depends_on = None


def _scoped() -> list[sa.Column]:
    return [
        sa.Column('workspace_id', sa.String(length=32), nullable=False),
        sa.Column('id', sa.String(length=32), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    ]


def upgrade() -> None:
    op.create_table(
        'golden_sets',
        sa.Column('name', sa.String(length=200), nullable=False),
        sa.Column('description', sa.Text(), nullable=False),
        sa.Column('source', sa.String(length=300), nullable=False),
        sa.Column('items', sa.Integer(), nullable=False),
        sa.Column('human_items', sa.Integer(), nullable=False),
        sa.Column('created_by', sa.String(length=32), nullable=True),
        *_scoped(),
        sa.ForeignKeyConstraint(['workspace_id'], ['workspaces.id']),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_golden_sets_workspace_id', 'golden_sets', ['workspace_id'])
    op.create_table(
        'golden_items',
        sa.Column('golden_set_id', sa.String(length=32), nullable=False),
        sa.Column('position', sa.Integer(), nullable=False),
        sa.Column('question', sa.Text(), nullable=False),
        sa.Column('answer', sa.Text(), nullable=False),
        sa.Column('expected', sa.JSON(), nullable=False),
        sa.Column('evidence', sa.Text(), nullable=False),
        sa.Column('human_verdict', sa.String(length=10), nullable=False),
        sa.Column('human_score', sa.Float(), nullable=True),
        sa.Column('severity', sa.String(length=20), nullable=False),
        sa.Column('category', sa.String(length=80), nullable=False),
        sa.Column('language', sa.String(length=20), nullable=False),
        sa.Column('label_source', sa.String(length=10), nullable=False),
        sa.Column('labelers', sa.Integer(), nullable=False),
        sa.Column('notes', sa.Text(), nullable=False),
        *_scoped(),
        sa.ForeignKeyConstraint(['golden_set_id'], ['golden_sets.id']),
        sa.ForeignKeyConstraint(['workspace_id'], ['workspaces.id']),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_golden_items_workspace_id', 'golden_items', ['workspace_id'])
    op.create_index('ix_golden_items_golden_set_id', 'golden_items', ['golden_set_id'])
    op.create_table(
        'calibration_runs',
        sa.Column('golden_set_id', sa.String(length=32), nullable=False),
        sa.Column('status', sa.String(length=30), nullable=False),
        sa.Column('config', sa.JSON(), nullable=False),
        sa.Column('result', sa.JSON(), nullable=True),
        sa.Column('error', sa.Text(), nullable=True),
        sa.Column('synthetic', sa.Boolean(), nullable=False),
        sa.Column('job_id', sa.String(length=32), nullable=True),
        sa.Column('created_by', sa.String(length=32), nullable=True),
        sa.Column('finished_at', sa.DateTime(timezone=True), nullable=True),
        *_scoped(),
        sa.ForeignKeyConstraint(['golden_set_id'], ['golden_sets.id']),
        sa.ForeignKeyConstraint(['workspace_id'], ['workspaces.id']),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_calibration_runs_workspace_id', 'calibration_runs', ['workspace_id'])
    op.create_index('ix_calibration_runs_golden_set_id', 'calibration_runs', ['golden_set_id'])


def downgrade() -> None:
    op.drop_table('calibration_runs')
    op.drop_table('golden_items')
    op.drop_table('golden_sets')
