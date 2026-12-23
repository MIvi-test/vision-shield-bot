"""Allow the initial real MAX request without a marker."""

from alembic import op

revision = "0005_nullable_cursor"
down_revision = "0004_panel"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column("max_polling_cursors", "marker", nullable=True)


def downgrade() -> None:
    # Refuse downgrade while a real source has not received its first marker.
    op.alter_column("max_polling_cursors", "marker", nullable=False)
