"""Register quarantine assets and transactional media outbox."""

import sqlalchemy as sa
from alembic import op

revision = "0007_media_outbox"
down_revision = "0006_media_results"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "media_assets",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "campaign_id", sa.Uuid(), sa.ForeignKey("campaigns.id"), nullable=False
        ),
        sa.Column(
            "submission_id",
            sa.Uuid(),
            sa.ForeignKey("submissions.id"),
            nullable=False,
            unique=True,
        ),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("quarantine_key", sa.String(256), nullable=False),
        sa.UniqueConstraint("campaign_id", "sha256", name="uq_media_campaign_sha"),
    )
    op.create_table(
        "media_outbox",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("event_id", sa.Uuid(), unique=True, nullable=False),
        sa.Column(
            "operation_id",
            sa.Uuid(),
            sa.ForeignKey("media_operations.id"),
            unique=True,
            nullable=False,
        ),
        sa.Column("event", sa.JSON(), nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True)),
    )


def downgrade() -> None:
    op.drop_table("media_outbox")
    op.drop_table("media_assets")
