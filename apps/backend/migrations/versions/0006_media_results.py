"""Persist media operations and deduplicate worker results."""

import sqlalchemy as sa
from alembic import op

revision = "0006_media_results"
down_revision = "0005_nullable_cursor"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "media_operations",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "submission_id", sa.Uuid(), sa.ForeignKey("submissions.id"), nullable=False
        ),
        sa.Column("asset_id", sa.Uuid(), nullable=False),
        sa.Column("request_event_id", sa.Uuid(), unique=True, nullable=False),
        sa.Column("profile_version", sa.String(64), nullable=False),
        sa.Column("target_key", sa.String(256), nullable=False),
        sa.Column("state", sa.String(32), nullable=False),
        sa.Column("sanitized_sha256", sa.String(64)),
        sa.Column("sanitized_size", sa.BigInteger()),
    )
    op.create_table(
        "processed_events",
        sa.Column("consumer", sa.String(64), primary_key=True),
        sa.Column("event_id", sa.Uuid(), primary_key=True),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("processed_events")
    op.drop_table("media_operations")
