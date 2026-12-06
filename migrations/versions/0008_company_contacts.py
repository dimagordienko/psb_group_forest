"""Keep verified public contacts alongside client history, once per INN."""
import sqlalchemy as sa
from alembic import op

revision = "0008"
down_revision = "0007"


def upgrade():
    op.create_table(
        "company_contacts",
        sa.Column("inn", sa.Text, primary_key=True),
        sa.Column("status", sa.Text, nullable=False),
        sa.Column("email", sa.Text),
        sa.Column("source", sa.Text, nullable=False),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("retry_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade():
    op.drop_table("company_contacts")
