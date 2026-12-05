"""Persist parser retry deadlines and terminal failures."""

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"


def upgrade():
    op.add_column(
        "news",
        sa.Column("parse_attempts", sa.Integer, nullable=False, server_default="0"),
    )
    op.add_column("news", sa.Column("parse_after", sa.DateTime(timezone=True)))
    op.add_column("news", sa.Column("parse_error", sa.Text))


def downgrade():
    op.execute("UPDATE news SET status='accepted' WHERE status='parse_failed'")
    op.drop_column("news", "parse_error")
    op.drop_column("news", "parse_after")
    op.drop_column("news", "parse_attempts")
