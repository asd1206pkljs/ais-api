"""distributed training: training_servers, job_events, scheduler columns on jobs

Revision ID: b8d4e2f1a9c3
Revises: a7c3e1d9f204
Create Date: 2026-10-21 00:00:00.000000

Design doc 03 §3. Existing rows: jobs get kind='train', priority 0, attempt 1,
max_attempts 3 (server defaults); nothing is moved. `exp_servers` (exp-web's
SSH registry) is untouched.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = 'b8d4e2f1a9c3'
down_revision: Union[str, Sequence[str], None] = 'a7c3e1d9f204'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_UUID = postgresql.UUID(as_uuid=True)
_JSONB = postgresql.JSONB

_JOB_COLUMNS = (
    sa.Column('kind', sa.String(16), nullable=False, server_default=sa.text("'train'")),
    sa.Column('priority', sa.Integer(), nullable=False, server_default=sa.text('0')),
    sa.Column('train_steps', sa.Integer(), nullable=True),
    sa.Column('required_gpu', sa.Integer(), nullable=False, server_default=sa.text('0')),
    sa.Column('assigned_server_id', _UUID, nullable=True),
    sa.Column('pinned_server_id', _UUID, nullable=True),
    sa.Column('attempt', sa.Integer(), nullable=False, server_default=sa.text('1')),
    sa.Column('max_attempts', sa.Integer(), nullable=False, server_default=sa.text('3')),
    sa.Column('cancel_requested', sa.Boolean(), nullable=False, server_default=sa.text('false')),
    sa.Column('progress', _JSONB, nullable=True),
    sa.Column('error_message', sa.Text(), nullable=True),
    sa.Column('assigned_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('started_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('finished_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('result_uploaded_at', sa.DateTime(timezone=True), nullable=True),
)


def upgrade() -> None:
    op.create_table(
        'training_servers',
        sa.Column('server_id', _UUID, primary_key=True),
        sa.Column('name', sa.String(255), nullable=False, unique=True),
        sa.Column('status', sa.String(16), nullable=False, server_default=sa.text("'active'")),
        sa.Column('api_key_hash', sa.String(64), nullable=False),
        sa.Column('gpu_count', sa.Integer(), nullable=False, server_default=sa.text('0')),
        sa.Column('gpu_memory_gb', sa.Integer(), nullable=False, server_default=sa.text('0')),
        sa.Column('cpu_count', sa.Integer(), nullable=False, server_default=sa.text('0')),
        sa.Column('memory_gb', sa.Integer(), nullable=False, server_default=sa.text('0')),
        sa.Column('max_concurrent_jobs', sa.Integer(), nullable=False, server_default=sa.text('1')),
        sa.Column('labels', _JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column('last_heartbeat_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('last_resources', _JSONB, nullable=True),
        sa.Column('agent_version', sa.String(64), nullable=True),
        sa.Column('last_assigned_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
    )

    for column in _JOB_COLUMNS:
        op.add_column('jobs', column)
    op.create_foreign_key('fk_jobs_assigned_server', 'jobs', 'training_servers',
                          ['assigned_server_id'], ['server_id'], ondelete='SET NULL')
    op.create_foreign_key('fk_jobs_pinned_server', 'jobs', 'training_servers',
                          ['pinned_server_id'], ['server_id'], ondelete='SET NULL')
    op.create_index('ix_jobs_assigned_server_id', 'jobs', ['assigned_server_id'])
    op.create_index('ix_jobs_job_status', 'jobs', ['job_status'])

    op.create_table(
        'job_events',
        sa.Column('event_id', sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column('job_id', sa.Integer(), sa.ForeignKey('jobs.job_id', ondelete='CASCADE'), nullable=False),
        sa.Column('event', sa.String(32), nullable=False),
        sa.Column('actor_type', sa.String(16), nullable=False),
        sa.Column('actor_id', sa.String(64), nullable=True),
        sa.Column('details', _JSONB, nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
    )
    op.create_index('ix_job_events_job_id', 'job_events', ['job_id'])
    op.create_index('ix_job_events_job_created', 'job_events', ['job_id', 'created_at'])


def downgrade() -> None:
    op.drop_index('ix_job_events_job_created', table_name='job_events')
    op.drop_index('ix_job_events_job_id', table_name='job_events')
    op.drop_table('job_events')

    op.drop_index('ix_jobs_job_status', table_name='jobs')
    op.drop_index('ix_jobs_assigned_server_id', table_name='jobs')
    op.drop_constraint('fk_jobs_pinned_server', 'jobs', type_='foreignkey')
    op.drop_constraint('fk_jobs_assigned_server', 'jobs', type_='foreignkey')
    for column in reversed(_JOB_COLUMNS):
        op.drop_column('jobs', column.name)

    op.drop_table('training_servers')
