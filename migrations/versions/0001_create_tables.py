"""create the tables"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "batches",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("error", postgresql.JSONB()),
        sa.Column("total", sa.Integer(), nullable=False),
        sa.Column("file_name", sa.Text()),
        sa.Column("file_hash", sa.Text(), nullable=False),
        sa.Column("idempotency_key", sa.Text(), unique=True),
        sa.Column("recreated", sa.Boolean(), nullable=False),
        sa.Column("client", sa.Text()),
        sa.Column("late_checks_left", sa.Integer(), nullable=False),
        sa.Column("check_again_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("deadline_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        *_work_columns(),
    )
    op.create_index("ix_batches_status", "batches", ["status"])
    op.create_index("ix_batches_check_again_at", "batches", ["check_again_at"])
    op.create_index("ix_batches_created_at", "batches", ["created_at"])

    op.create_table(
        "batch_rows",
        sa.Column("batch_id", sa.Uuid(), sa.ForeignKey("batches.id"), primary_key=True),
        sa.Column("number", sa.Integer(), primary_key=True),
        sa.Column("line", sa.Integer(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("address", sa.Text(), nullable=False),
        sa.Column("phone", sa.Text()),
        sa.Column("match_key", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("hospital_id", sa.BigInteger()),
        sa.Column("sent_at", sa.DateTime(timezone=True)),
        sa.Column("attempted", sa.Boolean(), nullable=False),
        sa.Column("error", postgresql.JSONB()),
        *_work_columns(),
    )
    op.create_index("ix_batch_rows_match_key", "batch_rows", ["match_key"])
    op.create_index("ix_batch_rows_sent_at", "batch_rows", ["sent_at"])

    op.create_table(
        "pace",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("per_minute", sa.Integer(), nullable=False),
        sa.Column("lowest", sa.Integer(), nullable=False),
        sa.Column("paused_until", sa.DateTime(timezone=True)),
        sa.Column("full_since", sa.DateTime(timezone=True)),
    )
    op.create_table(
        "upload_counts",
        sa.Column("client", sa.Text(), primary_key=True),
        sa.Column("minute", sa.DateTime(timezone=True), primary_key=True),
        sa.Column("count", sa.Integer(), nullable=False),
    )


def _work_columns() -> list[sa.Column]:
    """Batches and rows both have these, so that any worker can take them over."""
    return [
        sa.Column("tries", sa.Integer(), nullable=False),
        sa.Column("claim_token", sa.Uuid()),
        sa.Column("claim_expires_at", sa.DateTime(timezone=True)),
        sa.Column("next_try_at", sa.DateTime(timezone=True)),
    ]


def downgrade() -> None:
    for table in ("upload_counts", "pace", "batch_rows", "batches"):
        op.drop_table(table)
