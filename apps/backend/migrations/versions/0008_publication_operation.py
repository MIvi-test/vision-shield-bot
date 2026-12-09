"""Persist publication intents created by moderator decisions."""

import sqlalchemy as sa
from alembic import op

revision = "0008_publication_operation"
down_revision = "0007_media_outbox"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "publication_operations",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "submission_id",
            sa.Uuid(),
            sa.ForeignKey("submissions.id"),
            unique=True,
            nullable=False,
        ),
        sa.Column(
            "media_operation_id",
            sa.Uuid(),
            sa.ForeignKey("media_operations.id"),
            nullable=False,
        ),
        sa.Column("state", sa.String(32), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("publication_operations")
