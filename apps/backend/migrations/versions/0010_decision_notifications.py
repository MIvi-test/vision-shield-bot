"""Persist one decision notification per submission."""

import sqlalchemy as sa
from alembic import op

revision = "0010_decision_notifications"
down_revision = "0009_publication_message"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "decision_notifications",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "submission_id",
            sa.Uuid(),
            sa.ForeignKey("submissions.id"),
            unique=True,
            nullable=False,
        ),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "state IN ('pending', 'sending', 'sent', 'unknown')",
            name="ck_decision_notification_state",
        ),
    )


def downgrade() -> None:
    op.drop_table("decision_notifications")
