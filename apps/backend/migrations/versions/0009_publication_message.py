"""Record MAX message ID for confirmed publication."""

import sqlalchemy as sa
from alembic import op

revision = "0009_publication_message"
down_revision = "0008_publication_operation"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("publication_operations", sa.Column("message_id", sa.String(256)))


def downgrade() -> None:
    op.drop_column("publication_operations", "message_id")
