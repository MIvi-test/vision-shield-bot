"""Durable retry scheduling, visible media failure, private decision comments."""

import sqlalchemy as sa
from alembic import op

revision = "0011_review_recovery"
down_revision = "0010_decision_notifications"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("audit_events", sa.Column("internal_comment", sa.String(1000)))
    op.add_column(
        "submissions",
        sa.Column(
            "fetch_attempts", sa.BigInteger(), nullable=False, server_default="0"
        ),
    )
    op.add_column("submissions", sa.Column("next_fetch_at", sa.DateTime(timezone=True)))
    op.add_column("decision_notifications", sa.Column("reason_code", sa.String(64)))
    op.add_column(
        "decision_notifications",
        sa.Column("next_attempt_at", sa.DateTime(timezone=True)),
    )
    op.add_column(
        "publication_operations",
        sa.Column(
            "preparation_attempts", sa.BigInteger(), nullable=False, server_default="0"
        ),
    )
    op.add_column(
        "publication_operations",
        sa.Column("next_attempt_at", sa.DateTime(timezone=True)),
    )
    op.drop_constraint("ck_submission_status", "submissions", type_="check")
    op.create_check_constraint(
        "ck_submission_status",
        "submissions",
        "status IN ('awaiting_consent', 'validating', 'moderating', 'review_required', 'approved', 'rejected', 'processing_failed')",
    )


def downgrade():
    connection = op.get_bind()
    if connection.scalar(
        sa.text("SELECT count(*) FROM submissions WHERE status = 'processing_failed'")
    ):
        raise RuntimeError("Resolve processing_failed submissions before downgrade")
    op.drop_constraint("ck_submission_status", "submissions", type_="check")
    op.create_check_constraint(
        "ck_submission_status",
        "submissions",
        "status IN ('awaiting_consent', 'validating', 'moderating', 'review_required', 'approved', 'rejected')",
    )
    for table, columns in [
        ("publication_operations", ["next_attempt_at", "preparation_attempts"]),
        ("decision_notifications", ["next_attempt_at", "reason_code"]),
        ("submissions", ["next_fetch_at", "fetch_attempts"]),
        ("audit_events", ["internal_comment"]),
    ]:
        for column in columns:
            op.drop_column(table, column)
